# Moxa Companion & Small-Model Systems Architecture (`plan.md`)

**Core Research Thesis:** A local 4B parameter model (`nemotron-3.5-bolt:e4b`) should be treated as a **stateless, low-latency natural language & reasoning kernel**, *not* the sole owner of memory, planning, routing, or tool-schema disambiguation. When deterministic systems surrounding the 4B model handle **state persistence, layered memory, topic tracking, intent routing, strict tool-schema validation, and voice turn-taking**, a 4B local assistant achieves companion-grade warmth and high tool reliability at `<1 s` latency on a 16 GB Apple Silicon MacBook Air.

---

## 1. System Architecture Overview

```text
Voice / Text Input
   │
   ▼
┌──────────────────────────────────────────────────────────────┐
│  Layer 0: Voice I/O & Turn-Taking (MoxaPage.tsx)             │
│  • Echo-aware barge-in (Browser + Whisper local ears)        │
│  • Smart turn-taking (extends pause on thinking cues/fillers)│
│  • Sentence-level streaming TTS (speaks before reply ends)   │
└──────────────────────────────┬───────────────────────────────┘
                               ▼
┌──────────────────────────────────────────────────────────────┐
│  Layer 1: Deterministic Router (moxa_brain.route_intent)     │
│  Sorts every utterance (<2 ms) into 6 clean lanes:           │
│   [1] draft_confirm  -> Tier-2 pending action approval       │
│   [2] instant/macro  -> <50 ms direct execution (0 LLM)      │
│   [3] checkin        -> 1-question morning/night state mach. │
│   [4] study          -> Exam countdown / quiz / Feynman loop │
│   [5] tool (<=5 max) -> Focused top-5 tools + schema verify  │
│   [6] chat           -> 0 tools, companion tone + 2-3 sents  │
└──────────────────────────────┬───────────────────────────────┘
                               ▼
┌──────────────────────────────────────────────────────────────┐
│  Layer 2: External State & Memory Plane (~/.moxa/)           │
│  • User State File (user_state.json): mood, tone, sleep,     │
│    stress, near exam, worried subject (~60 tokens)           │
│  • Layered Memory (SQLite): facts | events | open_loops      │
│  • Topic Stack (in-memory + SQLite): pause/resume mid-topic  │
│  • Uni Life Store (SQLite): exams, study plans, mastery      │
│  • macOS FTS5 KB (SQLite): 190+ apps/projects/bookmarks/docs │
└──────────────────────────────┬───────────────────────────────┘
                               ▼
┌──────────────────────────────────────────────────────────────┐
│  Layer 3: Strict Tool Execution & 1-Shot Repair Loop         │
│  • Hard cap: MAX_LOCAL_TOOLS = 5 (scored per utterance)      │
│  • Schema Validator: name, JSON dict, required keys, types   │
│  • 1-Shot Repair Retry on malformed/invalid 4B tool calls    │
│  • 3-Tier Safety Gate (Auto / Voice-Confirmed / Hard-Blocked)│
└──────────────────────────────────────────────────────────────┘
```

---

## 2. Token Budget Discipline for a 4B Local Model

Small models degrade sharply when overloaded with long system prompts or 15–30 tool schemas. We enforce strict per-turn budgets:

| Context Slice | Max Budget | Update Mechanism |
|---|---|---|
| Core Persona + Brevity Rule (2–3 sentences) | ~120 tokens | Static + dynamic mood tone directive |
| User State File (`~/.moxa/user_state.json`) | ~60 tokens | Deterministic read before every reply |
| Layered Memory (top facts + recent events + 1 open loop) | ~110 tokens | SQLite query (redacted, zero secrets) |
| Active Topic / Study Session Frame | ~40 tokens | Topic Stack top frame |
| Query-time macOS FTS5 RAG (`<= 3` hits) | ~100 tokens | `<1 ms` BM25 lookup |
| Local Tool Schemas (only in `tool` lane!) | **<= 5 tools** | Fine-grained sub-router + keyword scorer |

---

## 3. Detailed Design by Pillar

### Pillar 1 — Companion Engine (`src/moxa_persona/server/companion_state.py`)

1. **User State File (`~/.moxa/user_state.json`)**
   - Human-readable, atomic-write JSON (also mirrored in SQLite `workspace_state`), strictly scrubbed via `moxa_safety.redact()` and refusing `looks_secret()`.
   - Schema:
     ```json
     {
       "mood": "neutral | tired | stressed | relaxed | focused | upbeat",
       "mood_confirmed": false,
       "reply_style": "balanced | calm_short | playful | socratic",
       "sleep_note": "",
       "worried_about": "",
       "current_focus": "",
       "next_exam_summary": "",
       "updated_at": 0.0
     }
     ```
   - Automatically read before every LLM reply (`compact_user_state_prompt()`) and automatically refreshed when exams are added, check-ins finish, or mood is confirmed.

2. **Layered Memory (SQLite WAL tables inside `~/.moxa/ultron.db`)**
   - `layered_memory(id, layer, content, content_norm, subject, created_ts, updated_ts)` where `layer IN ('fact', 'event')`:
     - **Facts**: durable truths (e.g., `"Studying CSE at Metropolitan University"`, `"Prefers C++ for DSA"`).
     - **Events**: timestamped episodes (e.g., `"Had DBMS viva on Dec 24"`, `"Slept 4 hours last night"`), automatically decayed/ordered by recency.
   - `open_loops(id, prompt, topic, due_ts, status, ask_count, last_asked_ts, created_ts)`:
     - Things Moxa should naturally follow up on later (e.g., `"How did the DBMS viva go?"`, `"Did you finish the OS assignment?"`).
     - **Anti-nagging policy**: surfaces **at most 1** open loop per session, only after `due_ts`, with a minimum 4-hour cooldown after being skipped (`"not now"`), and auto-closes when resolved (`"it went well"`, `"done"`, `"close loop"`).

3. **Ask-First Mood Awareness**
   - Detects tiredness/stress/worry/excitement signals in user speech (`"slept badly"`, `"so tired"`, `"stressed"`, `"worried about"`, `"overwhelmed"`, `"feeling great"`).
   - **Ask instead of silently assuming**: when an unconfirmed mood cue arrives (and cooldown > 2 hours), Moxa asks gently once:
     - *"You sound a bit tired — am I reading that right?"*
   - The user's reply (`"yes"`, `"yeah stressed"`, `"no I'm fine, just relaxed"`) locks `mood` + `reply_style`:
     - `tired` / `stressed` → `calm_short`: **1–2 calm, warm, zero-fluff sentences**.
     - `relaxed` / `upbeat` → `playful`: **light, upbeat, friendly 2–3 sentences**.
     - `focused` → `socratic`: **crisp, structured 2–3 sentences**.

4. **Daily Check-Ins (1 Question at a Time, Escape Hatch Always On)**
   - Deterministic state machine (`_CHECKIN_SESSIONS[conv]`):
     - **Morning Check-In (`morning`)**:
       1. *"Quick morning check-in: how did you sleep and how's your energy?"*
       2. *"What's the one main thing you want to finish today?"*
       3. *"Anything on your mind or a deadline you want me to follow up on later?"*
     - **Night Review (`night`)**:
       1. *"Quick night wrap-up: how did today go overall?"*
       2. *"Anything unfinished we should carry over to tomorrow?"*
       3. *"What's your first focus for tomorrow morning?"*
   - **One question per turn**, storing each answer directly into `user_state.json`, `events`, and `open_loops`.
   - Saying **`"not now"`**, **`"later"`**, **`"skip"`**, or **`"maybe later"`** immediately exits cleanly (*"No problem, we'll skip the check-in for now."*).

5. **Uni Life Module (`src/moxa_persona/server/uni_life.py`)**
   - **Exam Countdowns** (`uni_exams` table): add/list/delete exams with natural date parsing (`"Sunday"`, `"tomorrow"`, `"in 5 days"`, `"Dec 30"`, `"2026-12-30"`), countdown calculation (`"DBMS exam is in 2 days (Sunday)"`), auto-synced to `user_state.next_exam_summary`!
   - **Study Planner** (`uni_study_plans` table): splits subjects/topics across remaining days before an exam into bite-sized daily study blocks (with priority for `"worried_about"` subjects!).
   - **Oral Quiz Mode** (`quiz` session state machine): asks **1 concise oral question at a time** on a subject/topic (generated via focused 4B prompt or curated fallback), grades the user's spoken answer in 2 sentences, tracks score/streak, and updates topic mastery!
   - **"Explain It Back to Me" / Feynman Practice** (`feynman` session state machine): *"Let me explain graphs back to you"* → Moxa listens to Bikash's explanation, highlights **1 strength + 1 missing edge case/probing question**, and saves mastery (`weak` / `improving` / `solid`) to SQLite (`uni_mastery`)!

---

### Pillar 2 — Context Shifting & Topic Stack (`companion_state.py` + `moxa_brain.py`)

- Per-conversation **Topic Stack** (max depth 5, persisted to `workspace_state` so restarts remember it):
  ```python
  TopicFrame(topic="graphs", mode="study", detail="BFS vs DFS", paused_at=ts)
  ```
- **Automatic Push & Pause**:
  - Starting study, quiz, Feynman practice, or focused coding sets/pushes the active topic.
  - When an **off-topic side command** executes via `_instant` (e.g., `"play a song"`, `"check battery"`, `"turn on dark mode"`, `"what's the weather"`):
    - The side action executes immediately (`<50 ms`).
    - The active focus topic stays paused on top of the stack.
    - Moxa appends a gentle 1-line resumption offer (throttled to at most once every 90 s unless switching away from a study/quiz session):
      - *"Done. Shall we go back to graphs?"*
- **Resuming or Dropping**:
  - `"Yes"` / `"Go back to graphs"` / `"Back to studying"` / `"Resume topic"` → resumes the top `TopicFrame` cleanly!
  - `"No"` / `"Drop it"` / `"Done studying"` → pops and clears the paused topic.

---

### Pillar 3 — Reliable Tool Calling for 4B Models (`moxa_brain.py` + `autonomy_daemon.py`)

1. **Explicit Deterministic Router (`route_intent(conv, text)`)**
   - Returns structured `RouteDecision(lane, reason, sub_domains)` BEFORE calling the 4B model:
     - `draft_confirm` → pending Tier-2 approval
     - `instant` → 0 LLM latency (simple commands, macros, compound chains)
     - `checkin` → active check-in / mood confirmation / explicit start check-in
     - `study` → active quiz / Feynman session or explicit exam/study commands
     - `tool` → LLM with **at most 5 tools**
     - `chat` → LLM with **0 tools** + companion prompt
2. **Hard Top-5 Tool Cap (`MAX_LOCAL_TOOLS = 5`)**
   - Replaces coarse 20-tool buckets (`macos` had 20 tools, `browser` had 13) with **fine-grained intent-scored tool selection**:
     - Each tool carries compact keyword weights; `_select_local_tools()` scores candidate tools against the user's message and returns **strictly the top `<= 5` tools** (plus any tools already invoked mid-loop, still capped at `6`!).
   - Guarantees the 4B model never drowns in 20+ JSON schemas.
3. **Strict Tool-Call Format Validator + 1-Shot Repair Retry (`_validate_tool_call`)**
   - Validates every tool call emitted by the model before execution:
     - Tool name exists in the exposed schema set.
     - Arguments parse as a JSON object (`dict`), not string/list/corrupt JSON.
     - Every `required` parameter is present and non-empty.
     - Scalar parameter types (`integer`, `number`, `boolean`, `string`) are validated & safely coerced (rejecting unparseable garbage).
   - If validation fails, returns a crisp machine-checkable error to the model and allows **1 automatic self-repair retry** before failing gracefully.
4. **Upgraded Study Mode Routine (`autonomy_daemon.py`)**
   - `"Start study mode"` now: enables Focus/DND, starts a native macOS `mac_timer` (`Study`, 45m default), opens Apple Notes (or VS Code if a coding folder is given), lowers volume to 25%, pushes the active study topic onto the Topic Stack, and updates `user_state.mood = "focused"`.

---

### Pillar 4 — Natural Voice Experience (`MoxaPage.tsx` + `moxa_brain.py`)

1. **Echo-Aware Barge-In (Works in BOTH Browser Ears AND Whisper Local Ears!)**
   - Previously `stepVad` exited early when `phase === 'speaking'`, disabling barge-in in Whisper mode.
   - Added echo-aware speech interruption during `speaking`: after a 600 ms onset guard, if mic RMS exceeds `max(baseThr * 2.4, speakerLevel * 1.45 + 0.035)` continuously for `240 ms`, Moxa immediately stops playback (`interrupt()`), starts recording, and listens cleanly.
2. **Smart Turn-Taking (Thinking-Pause Patience)**
   - **Browser Ears**: inspects trailing words before committing; if the speaker ends on a continuation/thinking cue (`um`, `uh`, `hmm`, `and`, `but`, `or`, `so`, `like`, `because`, `about`, `for`, `to`, `wait`, `let me think`), dynamically extends the silence wait by `+1,600 ms` (once per utterance, capped so it never hangs!).
   - **Whisper Ears**: grants `+450 ms` extra thinking grace on short `<1.1 s` opening utterances (e.g., `"Moxa... [thinking pause] ...check my battery"`), preventing mid-thought slicing.
3. **Short Spoken Replies (2–3 Sentences Default, 1–2 When Stressed/Tired)**
   - Enforced directly in Moxa's voice system prompt + mood-adaptive style directive + `max_tokens` discipline so Moxa speaks concisely and hands the turn back quickly.
4. **Sentence-Level Streaming Speech**
   - Already streams sentence-by-sentence (`[.!?…।]\s+`) while tokens arrive; enhanced to flush the first clause slightly faster on long responses and cancel queued TTS instantly on barge-in.

---

## 4. Verification & Evaluation Plan

1. **Unit & Integration Tests (`tests/server/test_companion_and_router.py`)**:
   - User state file atomic write/read, secret scrubbing, and prompt compactness.
   - Layered memory CRUD (`fact`, `event`, `open_loop`), anti-nagging cooldown, and resolution.
   - Ask-first mood detection, confirmation, and style adaptation (`calm_short` vs `playful` vs `socratic`).
   - Morning & Night check-in 1-question state machines + `"not now"` escape hatch.
   - Uni life: exam date parsing & countdowns, study planner generation, oral quiz turn progression, Feynman explain-back mastery tracking.
   - Topic stack: pause on side-command (`"play a song"` while studying `"graphs"`), return prompt (`"Shall we go back to graphs?"`), resume & drop.
   - Router lanes (`instant`, `checkin`, `study`, `tool`, `chat`), hard `<= 5` local tool cap across 10+ real prompts, strict tool-call validator + 1-shot repair retry on malformed JSON / unknown tool / missing required param.
   - Upgraded study routine verification.
2. **Frontend Build & Typecheck**: `npm --prefix frontend run build` (`tsc -b && vite build`) with zero TS errors.
3. **Lint & Full Regression Suite**: `ruff check` (0 errors) + full 11-suite `pytest` pass.
4. **Live Smoke Check on M4 Mac**: verify real `~/.moxa/user_state.json`, router latency (`<2 ms`), and `<= 5` tool counts.
