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
    # Secret note titles (e.g. an API key saved in Notes) are automatically filtered
    monkeypatch.setattr(
        macos_native,
        "_osascript",
        lambda *a, **kw: subprocess.CompletedProcess(
            a,
            0,
            stdout="sk-or-v1-abcdefghijklmnopqrstuv || Exam Notes || My Passwords",
            stderr="",
        ),
    )
    listed = macos_native.apple_notes("list")
    assert "Exam Notes" in listed
    assert "sk-or-v1" not in listed
    assert "My Passwords" not in listed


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
        ("Switch to dark mode", "mac_dark_mode", {"mode": "dark"}),
        ("Turn on light mode", "mac_dark_mode", {"mode": "light"}),
        ("Toggle dark mode", "mac_dark_mode", {"mode": "toggle"}),
        ("Dark mode off", "mac_dark_mode", {"mode": "light"}),
        ("Check Wi-Fi status", "mac_wifi_control", {"action": "status"}),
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
