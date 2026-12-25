"""Unit tests for Moxa Chrome control, scrolling, new tab, search, and links."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from moxa_persona.server import moxa_brain, pc_control


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_subset"),
    [
        ("open a new tab", "chrome_new_tab", {}),
        ("new tab", "chrome_new_tab", {}),
        ("chrome new tab", "chrome_new_tab", {}),
        ("open a new tab in chrome", "chrome_new_tab", {}),
        ("open github in a new tab", "chrome_new_tab", {"url": "github"}),
        (
            "open a new tab and search python",
            "chrome_search",
            {"query": "python", "new_tab": True},
        ),
        (
            "search python tutorial on chrome",
            "chrome_search",
            {"query": "python tutorial", "new_tab": True},
        ),
        (
            "search on chrome machine learning",
            "chrome_search",
            {"query": "machine learning", "new_tab": True},
        ),
        (
            "chrome search system design",
            "chrome_search",
            {"query": "system design", "new_tab": True},
        ),
        (
            "open chrome and search fastapi",
            "chrome_search",
            {"query": "fastapi", "new_tab": True},
        ),
        (
            "google react hooks",
            "chrome_search",
            {"query": "react hooks", "new_tab": True, "force_google": True},
        ),
        (
            "search python tutorial",
            "chrome_search",
            {"query": "python tutorial", "force_google": False},
        ),
        (
            "open youtube and search python tutorial",
            "youtube_play",
            {"query": "python tutorial", "open_first": False},
        ),
        (
            "open youtube and play lo-fi beats",
            "youtube_play",
            {"query": "lo-fi beats", "open_first": True},
        ),
        (
            "can you please scroll down a little bit on this google page",
            "scroll_screen",
            {"direction": "down", "target": ""},
        ),
        (
            "search youtube for lo-fi beats",
            "youtube_play",
            {"query": "lo-fi beats", "open_first": False},
        ),
        (
            "play lo-fi beats on youtube",
            "youtube_play",
            {"query": "lo-fi beats", "open_first": True},
        ),
        ("open the first link", "chrome_click_item", {"index": 1, "target": ""}),
        ("click the second result", "chrome_click_item", {"index": 2, "target": ""}),
        ("open 3rd google result", "chrome_click_item", {"index": 3, "target": ""}),
        ("open link 4", "chrome_click_item", {"index": 4, "target": ""}),
        (
            "open the link about python docs",
            "chrome_click_item",
            {"query": "python docs", "target": ""},
        ),
        ("click wikipedia", "chrome_click_item", {"query": "wikipedia", "target": ""}),
        (
            "open the first video",
            "chrome_click_item",
            {"index": 1, "target": "youtube"},
        ),
        (
            "scroll down",
            "scroll_screen",
            {"direction": "down", "amount": 1, "target": ""},
        ),
        ("go down", "scroll_screen", {"direction": "down", "amount": 1, "target": ""}),
        ("go up", "scroll_screen", {"direction": "up", "amount": 1, "target": ""}),
        (
            "next reel",
            "scroll_screen",
            {"direction": "down", "amount": 1, "target": ""},
        ),
        (
            "previous reel",
            "scroll_screen",
            {"direction": "up", "amount": 1, "target": ""},
        ),
        (
            "scroll down facebook",
            "scroll_screen",
            {"direction": "down", "target": "facebook"},
        ),
        (
            "scroll down on linkedin",
            "scroll_screen",
            {"direction": "down", "target": "linkedin"},
        ),
        (
            "scroll down instagram",
            "scroll_screen",
            {"direction": "down", "target": "instagram"},
        ),
        (
            "scroll linkedin",
            "scroll_screen",
            {"direction": "down", "target": "linkedin"},
        ),
        ("scroll down on chrome", "scroll_screen", {"direction": "down", "target": ""}),
        ("scroll down chrome", "scroll_screen", {"direction": "down", "target": ""}),
        ("stop scrolling", "auto_scroll", {"action": "stop"}),
        ("what are you watching on my screen", "read_screen", {}),
        ("what do you see on my screen", "read_screen", {}),
        ("go back to moxa ui", "focus_moxa_ui", {}),
        ("pause", "youtube_control", {"action": "pause", "target": ""}),
        ("pause it", "youtube_control", {"action": "pause", "target": ""}),
        ("pause the video", "youtube_control", {"action": "pause", "target": ""}),
        (
            "pause facebook",
            "youtube_control",
            {"action": "pause", "target": "facebook"},
        ),
        (
            "pause the instagram reel",
            "youtube_control",
            {"action": "pause", "target": "instagram"},
        ),
        (
            "pause the linkedin video",
            "youtube_control",
            {"action": "pause", "target": "linkedin"},
        ),
        ("resume", "youtube_control", {"action": "play", "target": ""}),
        ("play it", "youtube_control", {"action": "play", "target": ""}),
        ("play again", "youtube_control", {"action": "play_again", "target": ""}),
        (
            "play the same video",
            "youtube_control",
            {"action": "play_again", "target": ""},
        ),
        (
            "play the video again",
            "youtube_control",
            {"action": "play_again", "target": ""},
        ),
        ("replay the video", "youtube_control", {"action": "replay", "target": ""}),
        (
            "restart the youtube video",
            "youtube_control",
            {"action": "replay", "target": "youtube"},
        ),
        ("unmute the video", "youtube_control", {"action": "unmute", "target": ""}),
        ("mute the video", "youtube_control", {"action": "mute", "target": ""}),
        ("Hosta video.", "youtube_control", {"action": "pause", "target": ""}),
        ("Posit.", "youtube_control", {"action": "pause", "target": ""}),
        (
            "I told you, post the video.",
            "youtube_control",
            {"action": "pause", "target": ""},
        ),
        (
            "You didn't pause, please pause it.",
            "youtube_control",
            {"action": "pause", "target": ""},
        ),
        ("pause the song", "media_control", {"action": "play_pause"}),
    ],
)
def test_instant_chrome_and_scroll_routing(monkeypatch, phrase, want_tool, want_subset):
    captured: list[tuple[str, dict]] = []

    def fake_run(conv, name, args, said=""):
        captured.append((name, args))
        return f"OK:{name}"

    monkeypatch.setattr(moxa_brain, "_run_tool", fake_run)
    out = moxa_brain._instant("test", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    assert len(captured) == 1
    got_tool, got_args = captured[0]
    assert got_tool == want_tool
    for k, v in want_subset.items():
        assert got_args.get(k) == v, (phrase, k, got_args)


def test_normalize_chrome_hint():
    assert pc_control._normalize_chrome_hint("chrome") == ""
    assert pc_control._normalize_chrome_hint("Google Chrome") == ""
    assert pc_control._normalize_chrome_hint("this page") == ""
    assert pc_control._normalize_chrome_hint("facebook") == "facebook.com"
    assert pc_control._normalize_chrome_hint("insta") == "instagram.com"
    assert pc_control._normalize_chrome_hint("linkedin") == "linkedin.com"


def test_news_topic_extraction_strips_conversational_fillers():
    assert moxa_brain._extract_news_topic("and could you tell me today's news") == ""
    assert (
        moxa_brain._extract_news_topic("hey moxa check latest news about Bangladesh")
        == "Bangladesh"
    )


def test_scroll_and_click_compound(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_pc_run(name, args, said):
        calls.append((name, args))
        if name == "scroll_screen":
            return "Scrolled down on Google."
        return "Opened Example Site."

    monkeypatch.setattr(pc_control, "run", fake_pc_run)
    out = moxa_brain._instant("test", "scroll down and open the first link")
    assert out == "Scrolled down on Google. Opened Example Site."
    assert calls[0][0] == "scroll_screen"
    assert calls[1][0] == "chrome_click_item"
    assert calls[1][1]["index"] == 1


def test_context_aware_search_uses_active_youtube_tab(monkeypatch):
    monkeypatch.setattr(
        pc_control,
        "get_live_browser_context",
        lambda: {
            "focus_url": "https://www.youtube.com/",
            "focus_title": "YouTube",
            "tabs": [],
        },
    )
    yt_calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        pc_control,
        "_youtube_play",
        lambda q, open_first=True: (
            yt_calls.append((q, open_first)) or f"Searching YouTube for {q}."
        ),
    )
    res = pc_control._chrome_search("python tutorial", force_google=False)
    assert res == "Searching YouTube for python tutorial."
    assert yt_calls == [("python tutorial", False)]

    opened: list[str] = []
    monkeypatch.setattr(
        pc_control,
        "_mac_open_in_chrome_tab",
        lambda url, *a, **kw: opened.append(url) or True,
    )
    res_g = pc_control._chrome_search("python tutorial", force_google=True)
    assert "Google" in res_g
    assert opened and "google.com/search" in opened[0]


def test_moxa_hud_search_never_hijacked_by_background_youtube_tab(monkeypatch):
    """On the Moxa HUD tab, a background YouTube tab must NOT hijack searches."""
    monkeypatch.setattr(
        pc_control,
        "get_live_browser_context",
        lambda: {
            "active_url": "http://127.0.0.1:5173/moxa",
            "active_title": "Moxa",
            "focus_url": "https://www.youtube.com/watch?v=abc",
            "focus_title": "YouTube",
            "tabs": ["YouTube [https://www.youtube.com/watch?v=abc]"],
        },
    )
    opened: list[str] = []
    monkeypatch.setattr(
        pc_control,
        "_mac_open_in_chrome_tab",
        lambda url, *a, **kw: opened.append(url) or True,
    )
    yt_calls: list[str] = []
    monkeypatch.setattr(
        pc_control,
        "_youtube_play",
        lambda q, open_first=True: yt_calls.append(q) or f"Searching YouTube for {q}.",
    )

    res = pc_control._chrome_search("emustranger", force_google=False)
    assert res == "Searching Google in Chrome for emustranger."
    assert yt_calls == []
    assert opened and "google.com/search?q=emustranger" in opened[0]

    # Even when YouTube IS foreground, "from Google, emustranger" forces Google
    opened.clear()
    monkeypatch.setattr(
        pc_control,
        "get_live_browser_context",
        lambda: {
            "active_url": "https://www.youtube.com/",
            "active_title": "YouTube",
            "focus_url": "https://www.youtube.com/",
            "focus_title": "YouTube",
            "tabs": [],
        },
    )
    res2 = pc_control._chrome_search("from Google, emustranger", force_google=False)
    assert res2 == "Searching Google in Chrome for emustranger."
    assert opened and "google.com/search?q=emustranger" in opened[0]


def test_search_from_google_and_not_in_youtube_followup(monkeypatch):
    """Natural Google phrasing and 'Not in YouTube, search it in Google' fixes."""
    moxa_brain._LAST_SEARCH_QUERY.clear()
    opened: list[str] = []
    monkeypatch.setattr(
        pc_control,
        "_mac_open_in_chrome_tab",
        lambda url, *a, **kw: opened.append(url) or True,
    )
    monkeypatch.setattr(
        pc_control,
        "get_live_browser_context",
        lambda: {
            "active_url": "https://www.youtube.com/",
            "active_title": "YouTube",
            "focus_url": "https://www.youtube.com/",
            "focus_title": "YouTube",
            "tabs": [],
        },
    )
    monkeypatch.setattr(
        pc_control,
        "_youtube_play",
        lambda q, open_first=True: f"Searching YouTube for {q}.",
    )

    # 1. Exact phrase from user screenshot: "Search from Google, emustranger."
    out1 = moxa_brain._instant("search_fix", "Search from Google, emustranger.")
    assert out1 == "Searching Google in Chrome for emustranger."
    assert opened and "google.com/search?q=emustranger" in opened[-1]

    # 2. Follow-up correction after an accidental YouTube search:
    #    "Not in YouTube, search it in Google."
    moxa_brain._LAST_SEARCH_QUERY["search_fix"] = "MU stranger"
    opened.clear()
    out2 = moxa_brain._instant("search_fix", "Not in YouTube, search it in Google.")
    assert out2 == "Searching Google in Chrome for MU stranger."
    assert opened and "google.com/search?q=MU+stranger" in opened[-1]

    # 3. Tool selector avoids youtube_play on "Not in YouTube, search it in Google"
    tools = [
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": "Not in YouTube, search it in Google."}]
        )
    ]
    assert tools[0] == "chrome_search"
    assert "youtube_play" not in tools


def test_open_gmail_and_check_recent_email_runs_both(monkeypatch):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(moxa_brain, "gmail_configured", lambda: True)

    def fake_run(conv, name, args, said=""):
        calls.append((name, args))
        return f"OK:{name}"

    monkeypatch.setattr(moxa_brain, "_run_tool", fake_run)
    out = moxa_brain._prefetch("t", "open my gmail and check recent emails")
    assert out == "OK:check_email"
    assert [c[0] for c in calls] == ["open_website", "check_email"]
    assert calls[0][1]["url_or_search"] == "mail.google.com"


def test_dynamic_local_tool_selection_and_live_context():
    coding_tools = {
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": "create a file called demo.cpp"}]
        )
    }
    assert "vscode_create_file" in coding_tools
    assert "get_weather" not in coding_tools

    browser_tools = {
        t["function"]["name"]
        for t in moxa_brain._select_local_tools(
            [{"role": "user", "content": "scroll down this youtube page"}]
        )
    }
    assert "scroll_screen" in browser_tools
    assert "vscode_delete_folder" not in browser_tools

    assert (
        moxa_brain._should_attach_local_tools(
            [{"role": "user", "content": "what is binary search?"}], True
        )
        is False
    )

    merged = moxa_brain._merge_system_messages(
        [
            {"role": "system", "content": "You have tools for live data (...)"},
            {
                "role": "system",
                "content": "LIVE WORKSPACE CONTEXT: Active browser tab: YouTube",
            },
            {"role": "user", "content": "search python"},
        ],
        local_only=True,
        keep_tool_history=True,
    )
    assert "LIVE WORKSPACE CONTEXT: Active browser tab: YouTube" in merged[0]["content"]


def test_universal_scroll_js_is_valid_javascript():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    for direction in ("down", "up", "top", "bottom"):
        js = pc_control._build_universal_scroll_js(direction, 2)
        proc = subprocess.run(
            [node, "-e", f"new Function({json.dumps(js)})"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
    for act in ("pause", "play", "play_again", "replay", "toggle", "mute", "unmute"):
        js = pc_control._build_universal_video_control_js(act)
        proc = subprocess.run(
            [node, "-e", f"new Function({json.dumps(js)})"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
    proc = subprocess.run(
        [node, "-e", f"new Function({json.dumps(pc_control._build_video_probe_js())})"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_args"),
    [
        (
            "Okay, switch to YouTube.",
            "switch_chrome_tab",
            {"action": "switch", "target": "YouTube"},
        ),
        (
            "Go to the YouTube tab.",
            "switch_chrome_tab",
            {"action": "switch", "target": "YouTube"},
        ),
        (
            "Switch from Facebook to YouTube",
            "switch_chrome_tab",
            {"action": "switch", "target": "YouTube"},
        ),
        (
            "Switch from YouTube to Instagram",
            "switch_chrome_tab",
            {"action": "switch", "target": "Instagram"},
        ),
        (
            "Go back to Facebook again",
            "switch_chrome_tab",
            {"action": "switch", "target": "Facebook"},
        ),
        (
            "Back to Instagram",
            "switch_chrome_tab",
            {"action": "switch", "target": "Instagram"},
        ),
        (
            "Change tab to LinkedIn",
            "switch_chrome_tab",
            {"action": "switch", "target": "LinkedIn"},
        ),
        (
            "No, I have told you that open YouTube.",
            "switch_chrome_tab",
            {"action": "switch", "target": "YouTube"},
        ),
        (
            "Hi Moxa, tell me what are the tabs I have opened on my skin.",
            "switch_chrome_tab",
            {"action": "list"},
        ),
        (
            "Hi Moxa, tell me what are the tabs I have open on my screen.",
            "switch_chrome_tab",
            {"action": "list"},
        ),
        ("Go to the Moxa tab", "focus_moxa_ui", {}),
        ("Okay, go back to Moxa.", "focus_moxa_ui", {}),
    ],
)
def test_instant_tab_switching_loop_and_listing(
    monkeypatch, phrase, want_tool, want_args
):
    captured: list[tuple[str, dict]] = []

    def fake_run(conv, name, args, said=""):
        captured.append((name, args))
        return f"OK:{name}"

    monkeypatch.setattr(moxa_brain, "_run_tool", fake_run)
    out = moxa_brain._instant("test", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    assert captured == [(want_tool, want_args)]


def test_switch_chrome_tab_updates_last_url_across_loop(monkeypatch):
    monkeypatch.setattr(pc_control.sys, "platform", "darwin")
    fake_tabs = {
        "facebook.com": ("https://www.facebook.com/", "(1) Facebook"),
        "youtube.com": ("https://www.youtube.com/", "(24) YouTube"),
        "instagram.com": ("https://www.instagram.com/", "(3) Instagram"),
    }

    def fake_subproc(cmd, **kw):
        hint = cmd[2]
        u, t = fake_tabs[hint]
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"FOUND|||{u}|||{t}\n", stderr=""
        )

    monkeypatch.setattr(pc_control.subprocess, "run", fake_subproc)
    for target, want_url, want_label in (
        ("Facebook", "https://www.facebook.com/", "Facebook"),
        ("YouTube", "https://www.youtube.com/", "YouTube"),
        ("Instagram", "https://www.instagram.com/", "Instagram"),
        ("Facebook", "https://www.facebook.com/", "Facebook"),
    ):
        res = pc_control._switch_chrome_tab("switch", target)
        assert res == f"Switched to {want_label}."
        assert pc_control._LAST_CHROME_TAB_URL == want_url


@pytest.mark.parametrize(
    ("phrase", "want_args"),
    [
        ("Close this tab", {"action": "close", "target": ""}),
        ("Close the current tab", {"action": "close", "target": ""}),
        ("Close tab", {"action": "close", "target": ""}),
        ("Close WhatsApp", {"action": "close", "target": "WhatsApp"}),
        ("Close, what's up.", {"action": "close", "target": "WhatsApp"}),
        ("Close the YouTube tab", {"action": "close", "target": "YouTube"}),
        ("Close Facebook tab", {"action": "close", "target": "Facebook"}),
        ("Close all YouTube tabs", {"action": "close_all", "target": "YouTube"}),
    ],
)
def test_instant_close_chrome_tab_and_stt_whatsapp_fix(monkeypatch, phrase, want_args):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("tab", phrase)
    assert out == "OK:switch_chrome_tab", (phrase, out, captured)
    assert captured == [("switch_chrome_tab", want_args)]
    # Normal greeting must NEVER be rewritten to WhatsApp
    assert moxa_brain._fix_heard("Hey Moxa, what's up?") == "Hey Moxa, what's up?"


def test_close_chrome_tab_behavior_and_moxa_protection(monkeypatch):
    monkeypatch.setattr(pc_control.sys, "platform", "darwin")

    # Closing Moxa itself is refused before AppleScript runs
    assert "won't close the Moxa voice tab" in pc_control._switch_chrome_tab(
        "close", "moxa"
    )

    seen_args: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen_args.append(cmd)
        hint, all_flag = cmd[2], cmd[3]
        if hint == "":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="PROTECTED_MOXA\n", stderr=""
            )
        if all_flag == "1":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="CLOSED_ALL|||3\n", stderr=""
            )
        return subprocess.CompletedProcess(
            cmd, 0, stdout="CLOSED|||(4) WhatsApp\n", stderr=""
        )

    monkeypatch.setattr(pc_control.subprocess, "run", fake_run)
    assert "Moxa voice tab" in pc_control._switch_chrome_tab("close", "")
    assert pc_control._switch_chrome_tab("close", "WhatsApp") == "Closed WhatsApp."
    assert seen_args[-1][2:] == ["web.whatsapp.com", "0"]
    assert (
        pc_control._switch_chrome_tab("close_all", "YouTube")
        == "Closed 3 YouTube tabs."
    )
    assert seen_args[-1][2:] == ["youtube.com", "1"]
