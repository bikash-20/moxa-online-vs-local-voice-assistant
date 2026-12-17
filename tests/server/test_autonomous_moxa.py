"""Comprehensive unit & integration tests for Moxa's Autonomous Agent modules:
- WhatsApp Web DOM automation, JS validation, unread counting, and Tier-2 confirmed send
- Structured personal memory, contact book, alias resolution, and Focus/DND
- Proactive background monitor (baseline seeding, dedup, DND gating) & parallel routines
- Voice Git, native document/PDF intelligence, and safe Downloads organizer
- Self-healing VS Code compile/run/auto-fix loop
- Dynamic low-latency local tool gating and instant voice routing
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time

import pytest

from moxa_persona.server import (
    assistant_tools,
    autonomy_daemon,
    memory_engine,
    moxa_brain,
    moxa_safety,
    vscode_coder,
    whatsapp_control,
    workspace_intel,
)


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "moxa_test.db"
    monkeypatch.setattr(moxa_safety, "DB_PATH", db_file)
    monkeypatch.setattr(memory_engine, "_SCHEMA_READY", False)
    moxa_brain._DRAFTS.clear()
    assistant_tools._EVENTS.clear()
    return db_file


# -- 1. WhatsApp JS validity, unread count formatting, & Tier-2 send flow -----


def test_whatsapp_js_builders_are_valid_javascript():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    snippets = [
        whatsapp_control._build_readiness_js(),
        whatsapp_control._build_scrape_updates_js(6, False),
        whatsapp_control._build_scrape_updates_js(5, True),
        whatsapp_control._build_select_visible_chat_js("Rahul Sharma"),
        whatsapp_control._build_search_contact_js("Rahul Sharma"),
        whatsapp_control._build_read_active_chat_js(6),
        whatsapp_control._build_type_draft_js("Rahul Sharma", "Hello there!"),
        whatsapp_control._build_commit_send_js("Rahul Sharma", "Hello there!"),
    ]
    for js in snippets:
        proc = subprocess.run(
            [node, "-e", f"new Function({json.dumps(js)})"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_whatsapp_updates_formatting_and_redaction():
    sample = {
        "status": "ok",
        "total_unread_messages": 5,
        "unread_chats": 2,
        "chats": [
            {
                "name": "Mom",
                "unread": 2,
                "time": "8:10 PM",
                "preview": "Your login OTP is 482913, eat dinner",
                "muted": False,
            },
            {
                "name": "CSE Group",
                "unread": 3,
                "time": "7:55 PM",
                "preview": "Lab report due tomorrow at 10 AM",
                "muted": False,
            },
        ],
    }
    spoken = whatsapp_control.format_updates_spoken(sample)
    assert "5 unread WhatsApp messages across 2 chats" in spoken
    assert "Mom sent 2 messages" in spoken
    assert "CSE Group sent 3 messages" in spoken
    assert "482913" not in spoken  # OTP redacted!
    assert moxa_safety.HIDDEN in spoken


def test_whatsapp_send_tier2_confirmation_and_wrong_chat_guard(
    isolated_db, monkeypatch
):
    memory_engine.upsert_contact("Mom", whatsapp_name="Amma", vip=True)
    monkeypatch.setattr(
        whatsapp_control, "_select_chat", lambda c, activate=True: (True, c)
    )

    def fake_wa_js(js, **kw):
        if "drafted" in js:
            return True, json.dumps(
                {"status": "drafted", "active": "Amma", "typed": "Reached safely"}
            )
        if "sent" in js:
            return True, json.dumps({"status": "sent", "active": "Amma"})
        return True, "{}"

    monkeypatch.setattr(whatsapp_control, "_run_wa_js", fake_wa_js)

    # Step 1: Request send -> opens resolved alias "Amma", types draft, asks confirm
    prompt, pending = moxa_brain.reply(
        "wa_test",
        [
            {
                "role": "user",
                "content": "Go to WhatsApp and message Mom saying Reached safely",
            }
        ],
    )
    assert pending is True
    assert "Amma" in prompt and "Reached safely" in prompt

    # Step 2: Confirm with natural phrasing -> sends!
    done, pending = moxa_brain.reply(
        "wa_test", [{"role": "user", "content": "Yes, send it."}]
    )
    assert pending is False
    assert "Sent your WhatsApp message to Amma" in done

    # Wrong-chat safety guard on execute
    monkeypatch.setattr(
        whatsapp_control,
        "_run_wa_js",
        lambda js, **kw: (
            True,
            json.dumps({"status": "wrong_chat", "active": "Random Group"}),
        ),
    )
    abort = whatsapp_control.execute(
        "whatsapp_send", {"contact": "Amma", "message": "Hi"}
    )
    assert "Cancelled for safety" in abort and "Random Group" in abort


# -- 2. Memory Engine, Contacts, DND, & 3-Tier Safety -------------------------


def test_memory_contacts_dnd_and_email_alias_resolution(isolated_db):
    rec = memory_engine.upsert_contact(
        "Rahul", whatsapp_name="Rahul Sharma", email="rahul@gmail.com", vip=True
    )
    assert rec["vip"] is True
    assert memory_engine.resolve_contact("rahul")["email"] == "rahul@gmail.com"
    assert memory_engine.resolve_contact("Rahul Sharma")["alias"] == "Rahul"

    # Secrets refused in contact notes
    with pytest.raises(ValueError):
        memory_engine.upsert_contact("Bad", notes="password: hunter2")

    # DND activation & expiration
    assert memory_engine.is_dnd_active() is False
    msg = memory_engine.set_dnd(True, minutes=30)
    assert "30 minutes" in msg
    assert memory_engine.is_dnd_active() is True
    # Simulate expiry
    memory_engine.set_state("dnd_until", str(time.time() - 5))
    assert memory_engine.is_dnd_active() is False

    # Safety tier policy
    assert moxa_safety.tool_tier("whatsapp_send_message") == moxa_safety.TIER_2_CONFIRM
    assert moxa_safety.tool_tier("git_push") == moxa_safety.TIER_2_CONFIRM
    assert moxa_safety.tool_tier("whatsapp_updates") == moxa_safety.TIER_1_AUTO


# -- 3. Proactive Daemon (baseline seed, dedup, DND) & Parallel Brief ---------


def test_proactive_daemon_baseline_dedup_and_dnd(isolated_db, monkeypatch):
    memory_engine.upsert_contact("Mom", whatsapp_name="Amma", vip=True)
    monkeypatch.setattr(moxa_brain, "gmail_configured", lambda: True)
    monkeypatch.delenv("GOOGLE_CALENDAR_ICS", raising=False)

    cls_state = {
        "updates": [
            {
                "teacher": "Prof. Ray",
                "subject": "Old Notice",
                "date": "Mon",
                "unread": True,
            }
        ]
    }
    monkeypatch.setattr(moxa_brain, "check_classroom", lambda limit=2: cls_state)
    monkeypatch.setattr(
        whatsapp_control,
        "fetch_updates",
        lambda **kw: {
            "status": "ok",
            "total_unread_messages": 1,
            "unread_chats": 1,
            "chats": [
                {"name": "Amma", "unread": 1, "preview": "Call me", "muted": False}
            ],
        },
    )

    # Tick 1: Classroom seeds baseline silently (no old spam), VIP WhatsApp alerts once
    alerts1 = autonomy_daemon.run_proactive_tick()
    assert len(alerts1) == 1
    assert "Amma" in alerts1[0]

    # Tick 2: Same state -> deduplicated (0 alerts)
    alerts2 = autonomy_daemon.run_proactive_tick()
    assert alerts2 == []

    # Tick 3: Brand-new Classroom notice arrives -> alerts once!
    cls_state["updates"] = [
        {
            "teacher": "Prof. Ray",
            "subject": "Midterm tomorrow",
            "date": "Tue",
            "unread": True,
        }
    ]
    alerts3 = autonomy_daemon.run_proactive_tick()
    assert len(alerts3) == 1
    assert "Midterm tomorrow" in alerts3[0]

    # DND active -> suppresses all proactive ticks
    memory_engine.set_dnd(True, minutes=45)
    cls_state["updates"] = [
        {"teacher": "Prof. Ray", "subject": "Another", "date": "Wed", "unread": True}
    ]
    assert autonomy_daemon.run_proactive_tick() == []


def test_parallel_morning_brief_and_study_routine(isolated_db, monkeypatch):
    monkeypatch.setattr(
        moxa_brain,
        "get_weather",
        lambda city: {
            "now": {"temp_c": 22, "sky": "clear"},
            "today": {"max_c": 26},
        },
    )
    monkeypatch.delenv("GOOGLE_CALENDAR_ICS", raising=False)
    monkeypatch.setattr(moxa_brain, "gmail_configured", lambda: False)
    monkeypatch.setattr(
        whatsapp_control,
        "fetch_updates",
        lambda **kw: {
            "status": "ok",
            "total_unread_messages": 3,
            "unread_chats": 2,
            "chats": [],
        },
    )
    brief = autonomy_daemon.run_morning_brief_parallel("Dhaka")
    assert "Dhaka" in brief and "22°C" in brief
    assert "3 unread messages across 2 chats" in brief

    # Study routine sets DND + reminder + volume + opens VS Code
    called = []
    monkeypatch.setattr(
        vscode_coder, "run", lambda n, a, s: called.append(n) or "Opened VS Code."
    )
    from moxa_persona.server import pc_control

    monkeypatch.setattr(
        pc_control, "run", lambda n, a, s: called.append(n) or "Volume 25%."
    )
    res = autonomy_daemon.run_routine("study", minutes=30)
    assert "Study mode started for 30 minutes" in res
    assert memory_engine.is_dnd_active() is True
    assert "vscode_open" in called and "media_control" in called


# -- 4. Voice Git, Document/PDF Reader, & Safe Downloads Organizer ------------


def test_voice_git_status_commit_secret_guard_and_doc_reader(
    isolated_db, tmp_path, monkeypatch
):
    repo = tmp_path / "demo_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Dev"], check=True
    )
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET_KEY=supersecret\n", encoding="utf-8")
    monkeypatch.setattr(workspace_intel, "_resolve_git_repo", lambda r="": repo)

    st = workspace_intel.git_status_summary()
    assert "demo_repo" in st and "app.py" in st

    # Tier-2 commit excludes .env automatically!
    prep = workspace_intel.run("git_commit", {"message": "Initial app"}, "git commit")
    assert isinstance(prep, dict) and "confirm" in prep
    assert ".env" not in prep["args"]["files"]
    assert "app.py" in prep["args"]["files"]

    done = workspace_intel.execute("git_commit", prep["args"])
    assert "Committed changes in demo_repo" in done

    # Document search & read (blocks secret files)
    docs_dir = tmp_path / "Documents"
    docs_dir.mkdir()
    note = docs_dir / "dbms_lab_notes.txt"
    note.write_text("Normalization reduces redundancy in SQL tables.", encoding="utf-8")
    secret = docs_dir / "my_passwords.txt"
    secret.write_text("password: topsecret", encoding="utf-8")
    monkeypatch.setattr(workspace_intel, "_safe_doc_roots", lambda: [docs_dir])

    hits = workspace_intel.search_documents(query="dbms")
    assert hits == [note.resolve()]
    assert secret.resolve() not in workspace_intel.search_documents(query="password")

    read_res = workspace_intel.run(
        "read_document", {"target": "dbms lab notes"}, "read dbms lab notes"
    )
    assert isinstance(read_res, dict) and "untrusted" in read_res
    assert "Normalization" in read_res["data"]["text"]


def test_safe_downloads_organizer_preview_and_execute(tmp_path, monkeypatch):
    dl = tmp_path / "Downloads"
    dl.mkdir()
    (dl / "slides.pdf").write_text("pdf", encoding="utf-8")
    (dl / "photo.png").write_text("png", encoding="utf-8")
    (dl / ".hidden").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(workspace_intel.Path, "home", classmethod(lambda cls: tmp_path))

    prep = workspace_intel.run(
        "organize_downloads", {"folder": "Downloads"}, "organize"
    )
    assert isinstance(prep, dict) and "confirm" in prep
    assert "2 loose files" in prep["confirm"]
    assert (dl / "slides.pdf").is_file()  # not moved before confirm!

    done = workspace_intel.execute("organize_folder", prep["args"])
    assert "Organized 2 files" in done
    assert (dl / "PDFs" / "slides.pdf").is_file()
    assert (dl / "Images" / "photo.png").is_file()
    assert (dl / ".hidden").is_file()  # hidden untouched!


# -- 5. Self-Healing Coding Loop in VS Code -----------------------------------


def test_vscode_self_healing_auto_fixes_syntax_error(tmp_path, monkeypatch):
    monkeypatch.setenv("MOXA_CODE_WORKSPACE", str(tmp_path))
    state: dict[str, str] = {}
    monkeypatch.setattr(
        vscode_coder,
        "_kv",
        lambda k, v=None: (state.__setitem__(k, v) or v)
        if v is not None
        else state.get(k),
    )
    monkeypatch.setattr(vscode_coder, "_open_in_vscode", lambda **kw: True)

    calls = {"n": 0}

    def fake_gen(topic, filename, language, existing_code="", mode="write"):
        calls["n"] += 1
        if calls["n"] == 1:
            return "def broken(:\n    print('oops')\n", "local:test"
        return "print('SELF_HEALED_OK')\n", "local:test"

    monkeypatch.setattr(vscode_coder, "_generate_code", fake_gen)

    out = vscode_coder.run(
        "vscode_write_code",
        {
            "topic": "hello demo",
            "filename": "heal_demo.py",
            "language": "python",
            "verify": True,
        },
        "write and run hello demo in python",
    )
    assert "auto-fixed 1 error" in out
    assert "SELF_HEALED_OK" in out
    assert calls["n"] == 2


# -- 6. Low-Latency Tool Gating & Instant Voice Routing -----------------------


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_subset"),
    [
        (
            "What is the recent update from WhatsApp, tell me?",
            "whatsapp_updates",
            {"_spoken": True},
        ),
        (
            "How many unread WhatsApp messages do I have?",
            "whatsapp_updates",
            {"unread_only": True, "_spoken": True},
        ),
        (
            "Read WhatsApp messages from Mom",
            "whatsapp_read_chat",
            {"contact": "Mom", "_spoken": True},
        ),
        (
            "Go to WhatsApp and write a message to Rahul Sharma saying I am on my way",
            "whatsapp_send_message",
            {"contact": "Rahul Sharma", "message": "I am on my way"},
        ),
        (
            "Message Rahul Sharma on WhatsApp I reached home",
            "whatsapp_send_message",
            {"contact": "Rahul Sharma", "message": "I reached home"},
        ),
        (
            "Start study mode for 30 minutes",
            "run_routine",
            {"routine": "study", "minutes": 30},
        ),
        ("Stop study mode", "run_routine", {"routine": "end_focus"}),
        (
            "Turn on do not disturb for 20 minutes",
            "set_focus_dnd",
            {"enabled": True, "minutes": 20},
        ),
        ("Start coding mode", "run_routine", {"routine": "coding"}),
        ("Morning routine", "run_routine", {"routine": "morning"}),
        ("Mark Mom as VIP", "save_contact", {"alias": "Mom", "vip": True}),
        ("List my contacts", "list_contacts", {"vip_only": False}),
        ("Git status", "git_status_summary", {}),
        ("What changed in git", "git_diff_summary", {}),
        (
            "Git commit Add WhatsApp module",
            "git_commit",
            {"message": "Add WhatsApp module"},
        ),
        ("Push to GitHub", "git_push", {}),
        ("Organize my Downloads", "organize_downloads", {"folder": "Downloads"}),
        (
            "Write and run binary search in python",
            "vscode_write_code",
            {"language": "python", "topic": "binary search", "verify": True},
        ),
        ("Fix this code", "vscode_fix_code", {"filename": ""}),
    ],
)
def test_instant_autonomous_voice_routing(monkeypatch, phrase, want_tool, want_subset):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("auto", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == want_tool
    for k, v in want_subset.items():
        assert got_args.get(k) == v, (phrase, k, got_args)


def test_dynamic_local_tool_gating_keeps_tool_count_tiny():
    wa_tools = {
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": "check my whatsapp updates"}]
        )
    }
    assert "whatsapp_updates" in wa_tools
    assert "git_push" not in wa_tools
    assert len(wa_tools) <= 6

    git_tools = {
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": "check git status and summarize my pdf"}]
        )
    }
    assert "git_status_summary" in git_tools
    assert "read_document" in git_tools
    assert "whatsapp_send_message" not in git_tools

    # Pure Q&A still attaches ZERO tools for sub-second TTFT!
    assert (
        moxa_brain._should_attach_local_tools(
            [{"role": "user", "content": "explain how binary search trees work"}], True
        )
        is False
    )
