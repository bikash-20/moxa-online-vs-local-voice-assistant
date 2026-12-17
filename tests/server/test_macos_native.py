"""Unit tests for Moxa Native macOS Power Controls & voice routing."""

from __future__ import annotations

import subprocess

import pytest

from moxa_persona.server import macos_native, moxa_brain, moxa_safety


def test_battery_parsing_and_safety_tiers(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    fake_out = (
        "Now drawing from 'Battery Power'\n"
        " -InternalBattery-0 (id=1)\t84%; discharging; 6:15 remaining present: true\n"
    )
    monkeypatch.setattr(
        macos_native.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout=fake_out, stderr=""
        ),
    )
    msg = macos_native.battery_status()
    assert "84%" in msg and "discharging" in msg and "6 hours 15 minutes" in msg

    # Tier-2 safety policy
    assert moxa_safety.tool_tier("mac_wifi_control") == moxa_safety.TIER_2_CONFIRM
    assert moxa_safety.tool_tier("mac_shortcut_run") == moxa_safety.TIER_2_CONFIRM
    assert moxa_safety.tool_tier("mac_empty_trash") == moxa_safety.TIER_2_CONFIRM
    assert moxa_safety.tool_tier("mac_battery_status") == moxa_safety.TIER_1_AUTO


def test_wifi_off_empty_trash_and_shortcut_require_tier2_confirmation(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    moxa_brain._DRAFTS.clear()

    # Wi-Fi off -> asks confirmation
    res_wifi = macos_native.run("mac_wifi_control", {"action": "off"}, "turn off wifi")
    assert isinstance(res_wifi, dict) and res_wifi["action"] == "wifi_off"

    # Empty Trash with 3 items -> asks confirmation
    monkeypatch.setattr(macos_native, "_trash_count", lambda: 3)
    res_trash = macos_native.run("mac_empty_trash", {}, "empty trash")
    assert isinstance(res_trash, dict) and "3 items" in res_trash["confirm"]
    assert res_trash["action"] == "empty_trash"

    # Empty Trash with 0 items -> instant message
    monkeypatch.setattr(macos_native, "_trash_count", lambda: 0)
    assert "already empty" in macos_native.run("mac_empty_trash", {}, "empty trash")

    # Shortcut run -> asks confirmation after case-insensitive lookup
    monkeypatch.setattr(
        macos_native, "_list_shortcuts", lambda: ["Morning Lights", "Focus"]
    )
    res_sc = macos_native.run(
        "mac_shortcut_run", {"action": "run", "name": "morning lights"}, "run shortcut"
    )
    assert isinstance(res_sc, dict) and res_sc["args"] == {"name": "Morning Lights"}


def test_clipboard_and_apple_notes_refuse_secrets(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    assert "Refused" in macos_native.clipboard_copy(
        "api_key=sk-or-v1-abcdefghijklmnopqrstuv"
    )
    assert "won't save" in macos_native.apple_notes(
        "create", title="Creds", body="password: supersecret123"
    )
    # Secret note titles (API keys, keyword titles, high-entropy passwords) are filtered
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(
            a,
            0,
            stdout=(
                "sk-or-v1-abcdefghijklmnopqrstuv || Exam\u2028Notes || "
                "My Passwords || A9!kP2#mQ7$x || student@example.edu"
            ),
            stderr="",
        ),
    )
    listed = macos_native.apple_notes("list")
    assert "Exam Notes" in listed
    assert "student@example.edu" in listed
    assert "sk-or-v1" not in listed
    assert "My Passwords" not in listed
    assert "A9!kP2#mQ7$x" not in listed


def test_keep_awake_lifecycle(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")

    class FakeProc:
        def __init__(self):
            self.stopped = False

        def poll(self):
            return 0 if self.stopped else None

        def terminate(self):
            self.stopped = True

        def wait(self, timeout=2):
            return 0

    proc_holder: list[FakeProc] = []

    def fake_popen(cmd, **kw):
        p = FakeProc()
        proc_holder.append(p)
        return p

    monkeypatch.setattr(macos_native.subprocess, "Popen", fake_popen)
    start_msg = macos_native.keep_awake("start", minutes=90)
    assert "90 minutes" in start_msg
    assert "active" in macos_native.keep_awake("status")
    stop_msg = macos_native.keep_awake("stop")
    assert "Stopped keeping your Mac awake" in stop_msg
    assert proc_holder[0].stopped is True


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_subset"),
    [
        ("What's my battery percentage?", "mac_battery_status", {}),
        ("How much battery is left?", "mac_battery_status", {}),
        ("How much battery do I have left?", "mac_battery_status", {}),
        ("Switch to dark mode", "mac_dark_mode", {"mode": "dark"}),
        ("Turn on light mode", "mac_dark_mode", {"mode": "light"}),
        ("Turn off dark mode", "mac_dark_mode", {"mode": "light"}),
        ("Disable dark mode", "mac_dark_mode", {"mode": "light"}),
        ("Turn dark mode off", "mac_dark_mode", {"mode": "light"}),
        ("Turn dark mode on", "mac_dark_mode", {"mode": "dark"}),
        ("Turn light mode off", "mac_dark_mode", {"mode": "dark"}),
        ("Toggle dark mode", "mac_dark_mode", {"mode": "toggle"}),
        ("Dark mode off", "mac_dark_mode", {"mode": "light"}),
        ("Check Wi-Fi status", "mac_wifi_control", {"action": "status"}),
        ("What's my Wi-Fi status?", "mac_wifi_control", {"action": "status"}),
        ("Is Wi-Fi on?", "mac_wifi_control", {"action": "status"}),
        ("Turn off Wi-Fi", "mac_wifi_control", {"action": "off"}),
        ("Take a screenshot", "mac_screenshot", {"target": "desktop"}),
        (
            "Capture a screenshot to clipboard",
            "mac_screenshot",
            {"target": "clipboard"},
        ),
        (
            "Keep my Mac awake for 2 hours",
            "mac_keep_awake",
            {"action": "start", "minutes": 120},
        ),
        (
            "Keep awake for 30 minutes",
            "mac_keep_awake",
            {"action": "start", "minutes": 30},
        ),
        ("Let my Mac sleep", "mac_keep_awake", {"action": "stop"}),
        (
            "Snap Chrome to the left half",
            "mac_window_manage",
            {"action": "left", "app": "Chrome"},
        ),
        (
            "Put VS Code to the right",
            "mac_window_manage",
            {"action": "right", "app": "VS Code"},
        ),
        (
            "Put VS Code on the right",
            "mac_window_manage",
            {"action": "right", "app": "VS Code"},
        ),
        (
            "Switch to Terminal",
            "mac_window_manage",
            {"action": "switch", "app": "Terminal"},
        ),
        (
            "Switch to VS Code",
            "mac_window_manage",
            {"action": "switch", "app": "VS Code"},
        ),
        (
            "Maximize this window",
            "mac_window_manage",
            {"action": "maximize", "app": ""},
        ),
        (
            "Minimize Chrome",
            "mac_window_manage",
            {"action": "minimize", "app": "Chrome"},
        ),
        (
            "Create an Apple Note titled Exam Prep saying revise DBMS and OS",
            "mac_apple_notes",
            {"action": "create", "title": "Exam Prep", "body": "revise DBMS and OS"},
        ),
        (
            "Write an Apple Note titled OS Checklist",
            "mac_apple_notes",
            {"action": "create", "title": "OS Checklist", "body": ""},
        ),
        ("List my Apple Notes", "mac_apple_notes", {"action": "list"}),
        (
            "Search Apple Notes for DBMS",
            "mac_apple_notes",
            {"action": "search", "query": "DBMS"},
        ),
        (
            "Copy hello world to clipboard",
            "mac_clipboard_copy",
            {"text": "hello world"},
        ),
        ("List my shortcuts", "mac_shortcut_run", {"action": "list"}),
        (
            "Run shortcut Morning Lights",
            "mac_shortcut_run",
            {"action": "run", "name": "Morning Lights"},
        ),
        ("Open Downloads in Finder", "mac_finder_open", {"location": "Downloads"}),
        ("Open Downloads folder", "mac_finder_open", {"location": "Downloads"}),
        ("Empty my Trash", "mac_empty_trash", {}),
    ],
)
def test_instant_macos_native_routing(monkeypatch, phrase, want_tool, want_subset):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("mac", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == want_tool
    for k, v in want_subset.items():
        assert got_args.get(k) == v, (phrase, k, got_args)


def test_macos_tool_gating_stays_compact():
    mac_tools = {
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": "switch to dark mode and check battery"}]
        )
    }
    assert "mac_dark_mode" in mac_tools
    assert "mac_battery_status" in mac_tools
    assert "whatsapp_send_message" not in mac_tools
    assert "git_push" not in mac_tools


def test_vscode_process_mapping_and_window_errors(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    assert macos_native._canonical_app_name("VS Code") == "Code"
    assert macos_native._canonical_app_name("Brave") == "Brave Browser"

    # Friendly display name translates "Code" back to "Visual Studio Code"
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, stdout="OK:Positioned Code (right).", stderr=""
        ),
    )
    assert (
        macos_native.window_manage("right", "VS Code")
        == "Positioned Visual Studio Code (right)."
    )

    # Not-running Code reports Visual Studio Code cleanly
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, stdout="ERR:NOT_RUNNING:Code", stderr=""
        ),
    )
    assert "Visual Studio Code isn't currently running" in macos_native.window_manage(
        "left", "VS Code"
    )

    # Switch to non-existent app checks open -a exit code instead of lying
    monkeypatch.setattr(
        macos_native.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 1, stdout="", stderr="Unable to find application named 'NoSuchApp'"
        ),
    )
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, stdout="ERR:NOT_RUNNING:NoSuchApp", stderr=""
        ),
    )
    assert "Couldn't open NoSuchApp" in macos_native.window_manage(
        "switch", "NoSuchApp"
    )


def test_wifi_status_strict_power_parsing(monkeypatch):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    monkeypatch.setattr(macos_native, "_detect_wifi_device", lambda: "en0")

    # Non-zero exit containing word "connection" must NOT false-positive as "on"
    monkeypatch.setattr(
        macos_native.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 1, stdout="Connection error", stderr="Connection failed"
        ),
    )
    assert "Couldn't check Wi-Fi status" in macos_native.wifi_status()

    # Power Off must not match stray substrings
    monkeypatch.setattr(
        macos_native.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout="Wi-Fi Power (en0): Off\n", stderr=""
        ),
    )
    assert "turned off" in macos_native.wifi_status()


def test_apple_notes_read_skips_secret_match_and_create_blocks_secret_title(
    monkeypatch,
):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    # Secret title is blocked on create even if body itself doesn't look like a token
    assert "won't save" in macos_native.apple_notes(
        "create", title="My Passwords", body="note text"
    )

    # Read skips a secret-titled match and returns the next safe match
    payload = (
        "DBMS Passwords|||secret123<<<MOXA_NOTE_SEP>>>"
        "DBMS Exam Notes|||Study B+ trees and normalization"
    )
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=payload, stderr=""),
    )
    res = macos_native.apple_notes("read", query="DBMS")
    assert isinstance(res, dict)
    assert res["data"]["title"] == "DBMS Exam Notes"
    assert "B+ trees" in res["data"]["text"]


def test_finder_locations_dynamic_home_and_dark_mode_error_and_keep_awake_parse(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(macos_native.sys, "platform", "darwin")
    monkeypatch.setattr(macos_native.Path, "home", classmethod(lambda cls: tmp_path))
    assert macos_native._finder_locations()["downloads"] == tmp_path / "Downloads"

    # Dark mode status checks returncode rather than falsely reporting light mode
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(
            a, 1, stdout="", stderr="Not authorized"
        ),
    )
    assert "Couldn't check appearance mode" in macos_native.dark_mode("status")

    # Resilient minutes parsing when LLM passes string like "45 minutes"
    assert macos_native._parse_int("45 minutes", 60) == 45
    assert macos_native._parse_int("bad", 60) == 60
    assert macos_native._parse_int(None, 60) == 60


def test_window_negative_guards_apple_note_prefetch_and_yes_confirmations(monkeypatch):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )

    # Non-app phrases must NOT hijack mac_window_manage
    assert moxa_brain._instant("mac", "Hide my files") is None
    assert moxa_brain._instant("mac", "Move my bag to the left") is None
    assert captured == []

    # Prefetch reads Apple Notes and strips trailing punctuation
    out = moxa_brain._prefetch("mac", "Read my Apple Note about DBMS?")
    assert out == "OK:mac_apple_notes"
    assert captured[-1] == ("mac_apple_notes", {"action": "read", "query": "DBMS"})

    # Tier-2 voice confirmations must accept natural macOS phrases without looping
    for phrase in (
        "Yes, turn off Wi-Fi",
        "Yes, turn Wi-Fi off",
        "Yes, empty the trash",
        "Yes, run the shortcut",
        "Empty the trash",
        "Turn off Wi-Fi",
    ):
        assert moxa_brain._YES.match(phrase), phrase
