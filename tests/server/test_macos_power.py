"""Unit & integration tests for Moxa Phase 2 macOS Power & Multi-Step Autonomy."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from moxa_persona.server import (
    assistant_tools,
    macos_native,
    macos_power,
    memory_engine,
    moxa_brain,
    moxa_safety,
    vscode_coder,
    workspace_intel,
)


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    db_file = tmp_path / "ultron_phase2_test.db"
    monkeypatch.setattr(moxa_safety, "DB_PATH", db_file)
    monkeypatch.setattr(memory_engine, "_SCHEMA_DB_PATH", None)
    yield db_file


# -- 1. Offline Apple Vision OCR & read_screen fallback -----------------------


def test_screen_ocr_allowlist_secret_redaction_and_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(macos_power.sys, "platform", "darwin")
    monkeypatch.setattr(macos_power.Path, "home", classmethod(lambda cls: tmp_path))
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    shot = desktop / "Moxa_Screenshot_20261218.png"
    shot.write_bytes(b"fake-png")

    # Outside allowed roots or non-image -> rejected
    secret_file = tmp_path / ".ssh" / "id_rsa"
    secret_file.parent.mkdir()
    secret_file.write_text("PRIVATE")
    assert macos_power._resolve_ocr_image(str(secret_file)) is None

    # Latest screenshot resolves cleanly
    assert macos_power._resolve_ocr_image("latest_screenshot") == shot.resolve()

    # OCR redacts API keys and wraps output as untrusted data
    fake_bin = tmp_path / "moxa-ocr"
    fake_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(macos_power, "_ensure_ocr_binary", lambda: fake_bin)
    monkeypatch.setattr(
        macos_power.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0],
            0,
            stdout="Error: key sk-or-v1-abcdefghijklmnopqrstuv failed\nLine 2",
            stderr="",
        ),
    )
    res = macos_power.screen_ocr("latest_screenshot", copy=False)
    assert isinstance(res, dict) and "untrusted" in res
    assert "sk-or-v1" not in res["data"]["text"]
    assert "Line 2" in res["data"]["text"]

    # copy=True refuses when detected secret present
    refused = macos_power.screen_ocr("latest_screenshot", copy=True)
    assert "refused to copy" in refused.lower()

    # copy=True copies clean OCR text
    copied: list[str] = []
    monkeypatch.setattr(
        macos_power.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout="TypeError: undefined is not a function", stderr=""
        ),
    )
    monkeypatch.setattr(
        macos_native,
        "clipboard_copy",
        lambda txt: copied.append(txt) or f"Copied to clipboard: '{txt}'",
    )
    ok = macos_power.screen_ocr("latest_screenshot", copy=True)
    assert "Copied 1 lines" in ok
    assert copied == ["TypeError: undefined is not a function"]


def test_read_screen_falls_back_to_local_apple_vision_ocr(tmp_path, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(assistant_tools.sys, "platform", "darwin")

    def fake_run(cmd, **kw):
        # screencapture writes a valid tiny JPG
        Image.new("RGB", (32, 32), color=(255, 255, 255)).save(cmd[-1], "JPEG")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(assistant_tools.subprocess, "run", fake_run)
    monkeypatch.setattr(
        assistant_tools.httpx,
        "post",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("model not found")),
    )
    monkeypatch.setattr(
        macos_power, "ocr_image_file", lambda p: "SyntaxError: missing colon"
    )
    out = assistant_tools.read_screen("What error is on my screen?")
    assert "Apple Vision OCR" in out
    assert "SyntaxError: missing colon" in out


# -- 2. Developer Process, RAM/CPU, Disk & Listening Port Inspector -----------


def test_dev_inspector_ports_grouping_and_kill_port_safety(monkeypatch):
    assert macos_power._group_app_name("Google Chrome Helper (Renderer)") == (
        "Google Chrome"
    )
    assert macos_power._group_app_name("Code Helper (Plugin)") == "Visual Studio Code"
    assert macos_power._group_app_name("Brave Browser Helper (GPU)") == "Brave Browser"

    fake_lsof = (
        "COMMAND   PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME\n"
        "node    44100 user   21u  IPv4  0x123      0t0  TCP 127.0.0.1:5173 (LISTEN)\n"
        "launchd     1 root    8u  IPv4  0x456      0t0  TCP *:80 (LISTEN)\n"
        "python3 44200 user   11u  IPv4  0x789      0t0  TCP *:8000 (LISTEN)\n"
    )
    monkeypatch.setattr(
        macos_power.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout=fake_lsof, stderr=""
        ),
    )
    assert "node (PID 44100" in macos_power.inspect_ports(5173)
    assert "Nothing is currently listening on port 9999" in macos_power.inspect_ports(
        9999
    )
    all_ports = macos_power.inspect_ports(0)
    assert ":5173 (node)" in all_ports and ":8000 (python3)" in all_ports

    # Tier-3 blocks: ports < 1024, system PIDs, own PID
    assert "blocked" in macos_power.prepare_kill_port(80).lower()
    assert macos_power._is_protected_pid(1, "launchd") is not None
    assert macos_power._is_protected_pid(os.getpid(), "python3") is not None
    assert macos_power._is_protected_pid(9999, "WindowServer") is not None

    # Tier-2 confirmation returned for user dev port 5173
    confirm = macos_power.prepare_kill_port(5173)
    assert isinstance(confirm, dict)
    assert confirm["action"] == "kill_port"
    assert confirm["args"] == {"port": 5173, "pid": 44100, "name": "node"}
    assert moxa_safety.tool_tier("mac_dev_inspector") == moxa_safety.TIER_2_CONFIRM

    # PID reuse guard aborts if PID now belongs to a different process
    class FakeProc:
        def __init__(self, nm: str):
            self._nm = nm

        def name(self):
            return self._nm

        def wait(self, timeout=2.5):
            return 0

    monkeypatch.setattr(macos_power.psutil, "Process", lambda pid: FakeProc("safari"))
    aborted = macos_power.execute(
        "kill_port", {"port": 5173, "pid": 44100, "name": "node"}
    )
    assert "Aborted" in aborted

    # Truncated lsof COMMAND like "ControlCe" resolved via psutil is Tier-3 blocked
    monkeypatch.setattr(
        macos_power.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0],
            0,
            stdout=(
                "COMMAND   PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME\n"
                "ControlCe 555 user   9u   IPv4  0x111      0t0  TCP *:5000 (LISTEN)\n"
            ),
            stderr="",
        ),
    )
    monkeypatch.setattr(
        macos_power.psutil, "Process", lambda pid: FakeProc("ControlCenter")
    )
    assert "protected" in macos_power.prepare_kill_port(5000).lower()

    # Verified name -> sends SIGTERM cleanly
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(macos_power.psutil, "Process", lambda pid: FakeProc("node"))
    monkeypatch.setattr(
        macos_power.os, "kill", lambda pid, sig: killed.append((pid, sig))
    )
    ok = macos_power.execute(
        "kill_port", {"port": 5173, "pid": 44100, "name": "node"}
    )
    assert "freed port 5173" in ok and killed and killed[0][0] == 44100


# -- 3. Smart Countdown & Pomodoro Timers -------------------------------------


def test_timers_lifecycle_and_completion_event(monkeypatch):
    macos_power.manage_timer("cancel", label="all")
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(
        assistant_tools, "push_event", lambda kind, msg: events.append((kind, msg))
    )

    assert "1 second and 12 hours" in macos_power.manage_timer("start", seconds=0)
    started = macos_power.manage_timer("start", minutes=25, label="Pomodoro")
    assert "Started Pomodoro for 25 minutes" in started
    assert "Pomodoro:" in macos_power.manage_timer("status")
    assert "Cancelled timer 'Pomodoro'" in macos_power.manage_timer(
        "cancel", label="pomodoro"
    )
    assert "don't have any active timers" in macos_power.manage_timer("status")

    # Real 1-second timer fires cleanly and emits proactive event
    macos_power.manage_timer("start", seconds=1, label="QuickTest")
    time.sleep(1.25)
    assert any("QuickTest" in msg for _k, msg in events)


# -- 4. Secret-Safe Local Clipboard History -----------------------------------


def test_clipboard_history_dedup_secret_filtering_and_restore(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    macos_power.clipboard_history("clear")

    assert macos_power.record_clipboard_text("git status -s") is True
    assert macos_power.record_clipboard_text("npm run dev") is True
    # Secrets & high-entropy passwords are silently skipped
    assert (
        macos_power.record_clipboard_text("sk-or-v1-abcdefghijklmnopqrstuv") is False
    )
    assert macos_power.record_clipboard_text("password: mysecretvalue") is False
    assert macos_power.record_clipboard_text("A9!kP2#mQ7$x") is False

    # Re-recording an earlier clip moves it to #1 without duplicating
    assert macos_power.record_clipboard_text("git status -s") is True
    listed = macos_power.clipboard_history("list")
    assert "(2 saved)" in listed
    assert "#1: git status -s" in listed
    assert "#2: npm run dev" in listed

    assert "npm run dev" in macos_power.clipboard_history("search", query="npm")

    restored: list[str] = []
    monkeypatch.setattr(
        macos_native,
        "clipboard_copy",
        lambda txt: restored.append(txt) or f"Copied to clipboard: '{txt}'",
    )
    assert "Copied" in macos_power.clipboard_history("restore", index=2)
    assert restored == ["npm run dev"]
    assert "Pick 1 to 2" in macos_power.clipboard_history("restore", index=9)


# -- 5. Workspace Session Context & Instant Resume ----------------------------


def test_workspace_context_and_resume(isolated_db, tmp_path, monkeypatch):
    proj = tmp_path / "dsa_lab"
    proj.mkdir()
    src = proj / "bst.cpp"
    src.write_text("int main() { return 0; }\n")

    memory_engine.record_workspace_activity(
        project_path=str(proj), file_path=str(src)
    )
    monkeypatch.setattr(
        workspace_intel,
        "git_status_summary",
        lambda repo="", quiet_if_not_repo=False: (
            "Git in dsa_lab (main): 1 modified."
        ),
    )

    ctx = memory_engine.run("workspace_context", {}, "where did i leave off")
    assert "dsa_lab" in ctx and "bst.cpp" in ctx and "1 modified" in ctx
    assert "Last coding project: dsa_lab (bst.cpp)" in (
        memory_engine.compact_memory_context()
    )

    opened: list[tuple[Path | None, Path | None]] = []
    monkeypatch.setattr(
        vscode_coder,
        "_open_in_vscode",
        lambda folder=None, file_path=None: (
            opened.append((folder, file_path)) or True
        ),
    )
    resumed = memory_engine.run("resume_workspace", {}, "continue coding")
    assert "Resumed dsa_lab in VS Code" in resumed
    assert opened == [(proj, src)]


# -- 6. Deterministic Multi-Step Compound Command Chaining --------------------


def test_compound_command_chaining_and_guards(monkeypatch):
    moxa_brain._DRAFTS.clear()
    calls: list[tuple[str, dict]] = []

    def fake_run_tool(conv, name, args, said=""):
        calls.append((name, args))
        if name == "mac_wifi_control" and args.get("action") == "off":
            moxa_brain._DRAFTS[conv] = {
                "kind": "pc",
                "mod": "moxa_persona.server.macos_native",
                "say": "Say yes to turn Wi-Fi off, or cancel.",
                "action": "wifi_off",
                "args": {},
            }
            return "Prepared."
        return f"DONE:{name}"

    monkeypatch.setattr(moxa_brain, "_run_tool", fake_run_tool)

    # 2-step chain
    out = moxa_brain._instant("c1", "Check my battery and switch to dark mode")
    assert out == "DONE:mac_battery_status DONE:mac_dark_mode"
    assert [c[0] for c in calls] == ["mac_battery_status", "mac_dark_mode"]

    # Pronoun resolution: "Open Chrome and snap it to the left"
    calls.clear()
    out2 = moxa_brain._instant("c2", "Open Chrome and snap it to the left")
    assert out2 == "DONE:open_app DONE:mac_window_manage"
    assert calls[1] == ("mac_window_manage", {"action": "left", "app": "Chrome"})

    # 3-step Oxford-comma chain
    calls.clear()
    out3 = moxa_brain._instant(
        "c3",
        "Turn on dark mode, keep my Mac awake for 2 hours, and open VS Code",
    )
    assert out3 == "DONE:mac_dark_mode DONE:mac_keep_awake DONE:vscode_open"

    # Tier-2 confirmation stops remaining steps immediately
    calls.clear()
    moxa_brain._DRAFTS.clear()
    out4 = moxa_brain._instant(
        "c4", "Check my battery and turn off Wi-Fi and open VS Code"
    )
    assert "DONE:mac_battery_status" in out4
    assert "Say yes to turn Wi-Fi off" in out4
    assert [c[0] for c in calls] == ["mac_battery_status", "mac_wifi_control"]
    moxa_brain._DRAFTS.clear()

    # All-or-nothing guard: unknown second clause executes ZERO tools
    calls.clear()
    assert (
        moxa_brain._instant("c5", "Check my battery and explain quantum mechanics")
        is None
    )
    assert calls == []

    # Payload protection: single commands containing "and" stay single
    calls.clear()
    out5 = moxa_brain._instant("c6", "Copy foo and bar to clipboard")
    assert out5 == "DONE:mac_clipboard_copy"
    assert calls == [("mac_clipboard_copy", {"text": "foo and bar"})]


# -- 7. Phase 2 Voice Routing, Prefetch & Tier-2 Confirmations ----------------


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_subset"),
    [
        (
            "Copy text from my screen",
            "mac_screen_ocr",
            {"target": "screen", "copy": True},
        ),
        (
            "OCR my screen to clipboard",
            "mac_screen_ocr",
            {"target": "screen", "copy": True},
        ),
        (
            "What's eating my RAM?",
            "mac_dev_inspector",
            {"action": "top_memory"},
        ),
        (
            "What's using the most CPU?",
            "mac_dev_inspector",
            {"action": "top_cpu"},
        ),
        ("Check disk space", "mac_dev_inspector", {"action": "disk"}),
        (
            "What's running on port 5173?",
            "mac_dev_inspector",
            {"action": "ports", "port": 5173},
        ),
        (
            "Show listening ports",
            "mac_dev_inspector",
            {"action": "ports", "port": 0},
        ),
        (
            "Kill the process on port 5173",
            "mac_dev_inspector",
            {"action": "kill_port", "port": 5173},
        ),
        (
            "Start a Pomodoro timer",
            "mac_timer",
            {"action": "start", "minutes": 25, "label": "Pomodoro"},
        ),
        (
            "Set a 5 minute timer for tea",
            "mac_timer",
            {"action": "start", "minutes": 5, "label": "tea"},
        ),
        (
            "Set a timer for 30 seconds",
            "mac_timer",
            {"action": "start", "minutes": 0, "seconds": 30},
        ),
        (
            "How much time is left on my timer?",
            "mac_timer",
            {"action": "status"},
        ),
        (
            "Cancel my tea timer",
            "mac_timer",
            {"action": "cancel", "label": "tea"},
        ),
        (
            "Show my clipboard history",
            "mac_clipboard_history",
            {"action": "list"},
        ),
        (
            "What did I copy earlier?",
            "mac_clipboard_history",
            {"action": "list"},
        ),
        (
            "Copy item 2 from clipboard history",
            "mac_clipboard_history",
            {"action": "restore", "index": 2},
        ),
        (
            "Search clipboard history for git",
            "mac_clipboard_history",
            {"action": "search", "query": "git"},
        ),
        (
            "Clear clipboard history",
            "mac_clipboard_history",
            {"action": "clear"},
        ),
        ("Where did I leave off?", "workspace_context", {}),
        ("What was I coding yesterday?", "workspace_context", {}),
        ("Continue what I was coding", "resume_workspace", {}),
        ("Resume my last project", "resume_workspace", {}),
    ],
)
def test_phase2_instant_routing(monkeypatch, phrase, want_tool, want_subset):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("p2", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == want_tool
    for k, v in want_subset.items():
        assert got_args.get(k) == v, (phrase, k, got_args)


def test_phase2_ocr_prefetch_and_confirmations(monkeypatch):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )

    assert moxa_brain._prefetch("p2", "Explain the error on my screen?") == (
        "OK:mac_screen_ocr"
    )
    assert captured[-1] == ("mac_screen_ocr", {"target": "screen", "copy": False})

    assert moxa_brain._prefetch("p2", "Read text from my latest screenshot") == (
        "OK:mac_screen_ocr"
    )
    assert captured[-1] == (
        "mac_screen_ocr",
        {"target": "latest_screenshot", "copy": False},
    )

    # Named screenshot file is preserved, NOT rewritten to latest_screenshot
    assert moxa_brain._prefetch("p2", "OCR my_screenshot.png") == "OK:mac_screen_ocr"
    assert captured[-1] == (
        "mac_screen_ocr",
        {"target": "my_screenshot.png", "copy": False},
    )

    for phrase in (
        "Yes, kill the process",
        "Yes, kill it",
        "Yes, terminate it",
        "Yes, free port 5173",
    ):
        assert moxa_brain._YES.match(phrase), phrase
    # "stop" remains a cancel/abort guard word so "Yes, stop!" never confirms
    assert moxa_brain._YES.match("No, stop") is None
