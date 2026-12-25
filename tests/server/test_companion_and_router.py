"""Comprehensive tests for Moxa's 4-pillar companion & small-model architecture.

Covers:
1. Companion Engine: user_state.json, layered memory (facts/events/open_loops
   + anti-nag cooldown), ask-first mood awareness, daily check-ins (morning/night
   + 'not now' escape hatch), and Uni Life (exam countdowns, study planner,
   oral quiz, Feynman practice).
2. Context Shifting: topic stack pause/nudge ('Shall we go back to graphs?'),
   resume, drop, and mid-quiz side-command interception without mis-grading.
3. Reliable 4B Tool Calling: explicit router-first lanes, hard MAX_LOCAL_TOOLS=5
   cap across single- and multi-domain prompts, strict tool-call JSON/schema
   validator + 1-shot automatic self-repair retry, and upgraded Study Mode.
"""

from __future__ import annotations

from datetime import date

import pytest

from moxa_persona.server import (
    assistant_tools,
    autonomy_daemon,
    companion_state,
    macos_power,
    memory_engine,
    moxa_brain,
    moxa_safety,
    uni_life,
    vscode_coder,
)


@pytest.fixture
def isolated_companion(tmp_path, monkeypatch):
    """Isolate SQLite DB, user_state.json, and in-memory companion/study sessions."""
    db_file = tmp_path / "moxa_test.db"
    state_file = tmp_path / "user_state.json"
    monkeypatch.setattr(moxa_safety, "DB_PATH", db_file)
    monkeypatch.setattr(companion_state, "USER_STATE_PATH", state_file)
    monkeypatch.setattr(companion_state, "_SCHEMA_DB_PATH", None)
    monkeypatch.setattr(uni_life, "_SCHEMA_DB_PATH", None)
    companion_state._PENDING_MOOD.clear()
    companion_state._LAST_MOOD_ASK_TS.clear()
    companion_state._ACTIVE_CHECKIN.clear()
    companion_state._TOPIC_STACKS.clear()
    companion_state._LAST_NUDGE_TS.clear()
    uni_life._STUDY_SESSIONS.clear()
    moxa_brain._DRAFTS.clear()
    moxa_brain._FINAL.clear()
    yield tmp_path
    macos_power._cancel_all_timers_locked()


# -- Pillar 1: User State File, Layered Memory, Ask-First Mood, Check-Ins -----


def test_user_state_file_atomic_persistence_and_secret_scrubbing(isolated_companion):
    st = companion_state.update_user_state(
        mood="stressed",
        mood_confirmed=True,
        sleep_note="slept 4 hours",
        worried_about="DBMS normalization",
        current_focus="sk-or-v1-1234567890abcdefghijklmnopqrstuvwxyz1234567890",
    )
    assert st["mood"] == "stressed"
    assert st["reply_style"] == "calm_short"
    assert "sk-or-v1" not in st["current_focus"]

    reloaded = companion_state.load_user_state()
    assert reloaded["sleep_note"] == "slept 4 hours"
    assert reloaded["worried_about"] == "DBMS normalization"

    prompt = companion_state.compact_user_state_prompt()
    assert "mood=stressed" in prompt
    assert "DBMS normalization" in prompt
    assert "1-2 gentle sentences" in prompt


def test_layered_memory_facts_events_and_open_loops_anti_nag(isolated_companion):
    assert "Saved fact" in companion_state.add_memory(
        "fact", "Studying CSE at Metropolitan University", subject="uni"
    )
    assert "Saved event" in companion_state.add_memory(
        "event", "Had DBMS viva yesterday", subject="DBMS"
    )
    assert "won't save" in companion_state.add_memory(
        "fact", "my api_key=sk-1234567890abcdef1234567890"
    )
    assert "Added follow-up loop" in companion_state.add_open_loop(
        "How did the DBMS viva go?", topic="DBMS", due_hours=0.0
    )

    assert len(companion_state.list_memory("fact")) == 1
    assert len(companion_state.list_memory("event")) == 1

    due = companion_state.next_due_open_loop(cooldown_hours=4.0)
    assert due is not None and "viva" in due["prompt"]

    # Anti-nagging cooldown suppresses repeated surfacing after asking once
    companion_state.mark_loop_asked(due["id"])
    assert companion_state.next_due_open_loop(cooldown_hours=4.0) is None

    # Compact prompt includes facts + events cleanly
    ctx = companion_state.compact_layered_memory_prompt()
    assert "Metropolitan University" in ctx
    assert "DBMS viva" in ctx

    # Resolve loop
    assert "Closed follow-up loop" in companion_state.resolve_open_loop("viva")
    assert companion_state.list_open_loops("open") == []


def test_ask_first_mood_detection_and_confirmation(isolated_companion):
    q = companion_state.maybe_capture_mood_cue(
        "c1", "I slept badly last night and I'm worried about Operating Systems"
    )
    assert q is not None and "tired" in q.lower()
    st_mid = companion_state.load_user_state()
    assert st_mid["sleep_note"] == "slept badly"
    assert "Operating Systems" in st_mid["worried_about"]
    assert st_mid["mood_confirmed"] is False

    # User confirms -> switches to calm_short style
    ack = companion_state.handle_pending_mood_reply("c1", "yes, pretty exhausted")
    assert ack is not None and "calm" in ack.lower()
    st_after = companion_state.load_user_state()
    assert st_after["mood"] == "tired"
    assert st_after["mood_confirmed"] is True
    assert st_after["reply_style"] == "calm_short"

    # Negative answer updates mood without forcing tired/stressed
    companion_state._LAST_MOOD_ASK_TS.clear()
    q2 = companion_state.maybe_capture_mood_cue("c2", "I feel a bit stressed today")
    assert q2 is not None
    ack2 = companion_state.handle_pending_mood_reply("c2", "no I'm relaxed actually")
    assert ack2 is not None and "relaxed" in ack2.lower()
    assert companion_state.load_user_state()["reply_style"] == "playful"


def test_daily_checkin_one_question_at_a_time_and_not_now_escape(isolated_companion):
    # Morning check-in (3 turns -> persists sleep, focus, open loop)
    q1, _ = moxa_brain.reply(
        "ci1", [{"role": "user", "content": "Start morning check-in"}]
    )
    assert "sleep" in q1.lower()
    assert companion_state.has_active_checkin("ci1")

    q2, _ = moxa_brain.reply(
        "ci1", [{"role": "user", "content": "Slept 5 hours, a bit tired"}]
    )
    assert "main thing" in q2.lower()

    q3, _ = moxa_brain.reply(
        "ci1", [{"role": "user", "content": "Finish DBMS B+ trees"}]
    )
    assert "check back" in q3.lower()

    done, _ = moxa_brain.reply(
        "ci1", [{"role": "user", "content": "My DBMS viva tomorrow"}]
    )
    assert "locked in" in done.lower()
    assert not companion_state.has_active_checkin("ci1")
    st = companion_state.load_user_state()
    assert st["mood"] == "tired"
    assert "B+ trees" in st["current_focus"]
    assert len(companion_state.list_open_loops("open")) == 1

    # Night review escape hatch: "not now" exits immediately!
    nq1, _ = moxa_brain.reply("ci2", [{"role": "user", "content": "Night review"}])
    assert "night review" in nq1.lower()
    exited, _ = moxa_brain.reply("ci2", [{"role": "user", "content": "not now"}])
    assert "skip" in exited.lower()
    assert not companion_state.has_active_checkin("ci2")


# -- Pillar 1b: Uni Life (Exams, Planner, Oral Quiz, Feynman Practice) --------


def test_uni_exam_date_parsing_countdown_and_user_state_sync(isolated_companion):
    ref_day = date(2026, 12, 25)  # Friday
    assert uni_life.parse_exam_date("Sunday", today=ref_day) == date(2026, 12, 27)
    assert uni_life.parse_exam_date("tomorrow", today=ref_day) == date(2026, 12, 26)
    assert uni_life.parse_exam_date("in 5 days", today=ref_day) == date(2026, 12, 30)
    assert uni_life.parse_exam_date("Dec 30", today=ref_day) == date(2026, 12, 30)
    assert uni_life.parse_exam_date("2027-01-10", today=ref_day) == date(2027, 1, 10)

    msg = uni_life.add_exam("DBMS", "Sunday", today=ref_day)
    assert "DBMS is in 2 days" in msg
    assert "DBMS is in 2 days" in companion_state.load_user_state()["next_exam_summary"]

    listed = uni_life.list_exams(today=ref_day)
    assert "DBMS is in 2 days" in listed

    removed = uni_life.delete_exam("DBMS", today=ref_day)
    assert "Removed" in removed
    assert companion_state.load_user_state()["next_exam_summary"] == ""


def test_uni_study_planner_oral_quiz_and_feynman_practice(isolated_companion):
    companion_state.update_user_state(worried_about="B+ trees")
    plan = uni_life.build_study_plan(
        "DBMS",
        topics="normalization, SQL joins, transactions",
        days=3,
        conv="uni1",
        today=date(2026, 12, 25),
    )
    assert "3-day study plan for DBMS" in plan
    assert "B+ trees (priority)" in plan
    assert companion_state.current_topic("uni1")["topic"] == "DBMS"

    # Oral quiz flow (1 question at a time -> grading -> mastery recorded)
    q1, _ = moxa_brain.reply("qz1", [{"role": "user", "content": "Quiz me on graphs"}])
    assert "Question 1" in q1
    assert uni_life.has_active_study_session("qz1")

    q2, _ = moxa_brain.reply(
        "qz1",
        [
            {
                "role": "user",
                "content": "BFS uses a queue to find the shortest path level by level",
            }
        ],
    )
    assert "Question 2" in q2

    q3, _ = moxa_brain.reply("qz1", [{"role": "user", "content": "skip"}])
    assert "Question 3" in q3

    end_q, _ = moxa_brain.reply(
        "qz1",
        [
            {
                "role": "user",
                "content": "It must be a directed acyclic graph DAG with no cycles",
            }
        ],
    )
    assert "Quiz done" in end_q and "2 out of 3" in end_q
    assert not uni_life.has_active_study_session("qz1")
    assert "graphs" in uni_life.mastery_summary().lower()

    # Feynman "explain it back to me" flow
    f1, _ = moxa_brain.reply(
        "fey1", [{"role": "user", "content": "Let me explain B+ trees back to you"}]
    )
    assert "explain B+ trees back to me" in f1
    f2, _ = moxa_brain.reply(
        "fey1",
        [
            {
                "role": "user",
                "content": (
                    "B+ trees store data pointers in linked leaf nodes so range "
                    "queries stay fast, and internal nodes hold high fan-out keys "
                    "which cuts disk reads, for example in database indexes."
                ),
            }
        ],
    )
    assert "Strong explanation" in f2 or "edge case" in f2.lower()
    f3, _ = moxa_brain.reply(
        "fey1",
        [
            {
                "role": "user",
                "content": (
                    "Splitting a root node increases height by one while keeping "
                    "all leaf nodes balanced."
                ),
            }
        ],
    )
    assert "solid" in f3.lower()
    assert not uni_life.has_active_study_session("fey1")


# -- Pillar 2: Context Shifting & Topic Stack ---------------------------------


def test_context_shifting_topic_stack_pause_nudge_and_resume(
    isolated_companion, monkeypatch
):
    # Start studying graphs (oral quiz)
    q1, _ = moxa_brain.reply(
        "shift1", [{"role": "user", "content": "Quiz me on graphs"}]
    )
    assert "Question 1" in q1

    # Suddenly say "play a song" -> MUST NOT be graded as a quiz answer!
    ran: list[tuple[str, dict]] = []
    orig_run = moxa_brain._run_tool

    def spy_run(conv, name, args, said=""):
        ran.append((name, args))
        if name == "media_control":
            return "Toggled playback."
        return orig_run(conv, name, args, said)

    monkeypatch.setattr(moxa_brain, "_run_tool", spy_run)

    decision = moxa_brain.route_intent("shift1", "play a song")
    assert decision.lane == "instant"

    side_reply, _ = moxa_brain.reply(
        "shift1", [{"role": "user", "content": "play a song"}]
    )
    assert ("media_control", {"action": "play_pause"}) in ran
    assert "Shall we go back to graphs?" in side_reply

    # User says "yes" -> returns cleanly to graphs AND repeats the paused quiz question!
    resumed, _ = moxa_brain.reply("shift1", [{"role": "user", "content": "yes"}])
    assert "Right back to graphs" in resumed
    assert "Question 1" in resumed

    # Next side command + "no" drops BOTH the topic stack AND the quiz session cleanly!
    companion_state._LAST_NUDGE_TS.clear()
    side2, _ = moxa_brain.reply("shift1", [{"role": "user", "content": "play a song"}])
    assert "Shall we go back to graphs?" in side2
    dropped, _ = moxa_brain.reply("shift1", [{"role": "user", "content": "no"}])
    assert "closed out graphs" in dropped.lower()
    assert companion_state.current_topic("shift1") is None
    assert not uni_life.has_active_study_session("shift1")


# -- Pillar 3: Router-First, Hard <=5 Tools, Validator + 1-Shot Repair --------


def test_router_lanes_and_hard_max_five_local_tools(isolated_companion):
    assert moxa_brain.route_intent("r1", "volume up").lane == "instant"
    assert moxa_brain.route_intent("r1", "quiz me on graphs").lane == "instant"
    assert moxa_brain.route_intent("r1", "what is binary search?").lane == "chat"
    assert (
        moxa_brain.route_intent(
            "r1", "please draft an email to professor asking about the midterm"
        ).lane
        == "tool"
    )

    # Hard cap <= 5 across single-domain AND extreme multi-domain stress prompts!
    prompts = [
        "switch to dark mode and check battery",
        "create a file called demo.cpp and write dijkstra",
        "scroll down this youtube page and click the first video",
        (
            "open chrome, search AI, check battery, check gmail, check whatsapp, "
            "check git status, check exam countdown"
        ),
        (
            "extract text from my latest screenshot and check which process is "
            "using port 5173"
        ),
        "add an open loop for my viva and check my study plan for DBMS",
    ]
    for prompt in prompts:
        selected = moxa_brain._select_local_tools([{"role": "user", "content": prompt}])
        assert 1 <= len(selected) <= moxa_brain.MAX_LOCAL_TOOLS, (
            prompt,
            [t["function"]["name"] for t in selected],
        )

    # Signal-to-noise pruning: creating a file never pads dangerous delete tools
    create_prompt = "create a file called demo.cpp and write dijkstra"
    create_names = {
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": create_prompt}]
        )
    }
    assert "vscode_create_file" in create_names
    assert "vscode_delete_file" not in create_names


def test_strict_tool_call_validator_and_one_shot_repair_retry(
    isolated_companion, monkeypatch
):
    # Direct validator checks
    ok, _, err = moxa_brain._validate_tool_call("nonexistent_tool", "{}")
    assert not ok and "Invalid tool name" in err

    ok, _, err = moxa_brain._validate_tool_call("get_weather", "{bad json")
    assert not ok and "Malformed JSON" in err

    ok, _, err = moxa_brain._validate_tool_call("get_weather", "{}")
    assert not ok and "Missing required argument" in err

    ok, _, err = moxa_brain._validate_tool_call("set_brightness", '{"level": "super"}')
    assert not ok and "must be an integer" in err

    ok, args, err = moxa_brain._validate_tool_call("set_brightness", '{"level": "75"}')
    assert ok and args == {"level": 75} and err == ""

    # End-to-end 1-shot self-repair retry in reply_events!
    calls_seen: list[list[dict]] = []
    executed: list[tuple[str, dict]] = []

    def fake_chat_stream(convo, *, offline=False, use_tools=True):
        calls_seen.append(list(convo))
        if len(calls_seen) == 1:
            # Round 1: 4B model emits invalid tool call (missing required 'location')
            if False:
                yield ""
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_bad_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": "{}"},
                    }
                ],
                "_local": True,
                "_had_tools": True,
            }
        if len(calls_seen) == 2:
            # Round 2: model sees crisp validation error and self-repairs!
            assert any(
                m.get("role") == "tool"
                and "Missing required argument" in m.get("content", "")
                for m in convo
            )
            if False:
                yield ""
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_good_2",
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "Sylhet"}',
                        },
                    }
                ],
                "_local": True,
                "_had_tools": True,
            }
        yield "It is 24 degrees and clear in Sylhet."
        return {
            "role": "assistant",
            "content": "It is 24 degrees and clear in Sylhet.",
            "_local": True,
            "_had_tools": False,
        }

    monkeypatch.setattr(moxa_brain, "_chat_stream", fake_chat_stream)
    monkeypatch.setattr(moxa_brain, "_prefetch", lambda conv, said: None)
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, a, said="": (
            executed.append((name, a)) or "Sylhet: 24C clear"
        ),
    )

    out, _ = moxa_brain.reply(
        "rep1", [{"role": "user", "content": "Check the weather outside please"}]
    )
    assert "Sylhet" in out
    assert executed == [("get_weather", {"location": "Sylhet"})]
    assert len(calls_seen) == 3


def test_upgraded_study_mode_routine_timer_topic_and_state(
    isolated_companion, monkeypatch
):
    monkeypatch.setattr(vscode_coder, "run", lambda n, a, s: "Opened VS Code.")
    orig_at = assistant_tools.run
    monkeypatch.setattr(
        assistant_tools,
        "run",
        lambda n, a, s: "Volume 25%." if n == "media_control" else orig_at(n, a, s),
    )

    out = autonomy_daemon.run_routine(
        "study", minutes=25, topic="graphs", conv="study_c"
    )
    assert "Study mode started for 25 minutes on graphs" in out
    assert memory_engine.is_dnd_active() is True
    assert companion_state.load_user_state()["mood"] == "focused"
    assert companion_state.current_topic("study_c")["topic"] == "graphs"
    assert "Study: graphs" in macos_power.manage_timer("status")

    # Ending focus cleans up DND, timer, and study topic
    end_msg = autonomy_daemon.run_routine("end_focus", conv="study_c")
    assert any(w in end_msg.lower() for w in ("off", "disabled", "focus"))
    assert companion_state.current_topic("study_c") is None
