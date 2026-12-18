"""Unit & integration tests for Moxa macOS Knowledge Index, Macros & Browser AGI."""

from __future__ import annotations

import json

import pytest

from moxa_persona.server import (
    browser_agi,
    macos_knowledge,
    macos_native,
    memory_engine,
    moxa_brain,
    moxa_safety,
)


@pytest.fixture()
def isolated_kb(tmp_path, monkeypatch):
    db_file = tmp_path / "ultron_agi_test.db"
    monkeypatch.setattr(moxa_safety, "DB_PATH", db_file)
    monkeypatch.setattr(memory_engine, "_SCHEMA_DB_PATH", None)
    monkeypatch.setattr(macos_knowledge, "_SCHEMA_DB_PATH", None)
    monkeypatch.setattr(macos_knowledge, "_APP_NAME_CACHE", {})
    monkeypatch.setattr(macos_knowledge, "_APP_CACHE_TS", 0.0)
    yield tmp_path


# -- 1. Personal macOS FTS5 Knowledge Index & Secret Safety -------------------


def test_train_macos_index_fts5_search_and_secret_filtering(isolated_kb, monkeypatch):
    home = isolated_kb / "home"
    home.mkdir()
    monkeypatch.setattr(macos_knowledge.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(macos_knowledge.sys, "platform", "darwin")

    # Fake Coding project with pyproject.toml, git HEAD & README
    proj = home / "Coding" / "wallet_app"
    proj.mkdir(parents=True)
    (proj / "pyproject.toml").write_text('[project]\nname = "wallet"\n')
    (proj / ".git").mkdir()
    (proj / ".git" / "HEAD").write_text("ref: refs/heads/feat-payments\n")
    (proj / "README.md").write_text(
        "# Wallet App\nFastAPI backend for personal finance tracking."
    )

    # Fake Downloads with one safe note + one secret .env file
    dl = home / "Downloads"
    dl.mkdir()
    (dl / "dbms_notes.txt").write_text("B+ trees and BCNF normalization lecture notes.")
    (dl / ".env").write_text("OPENAI_API_KEY=sk-or-v1-abcdefghijklmnopqrstuv\n")
    (dl / "passwords.txt").write_text("password: supersecret123\n")

    # Fake Chrome Bookmarks with safe bookmark + tokenized URL + secret title
    bm_dir = home / "Library/Application Support/Google/Chrome/Default"
    bm_dir.mkdir(parents=True)
    bm_data = {
        "roots": {
            "bookmark_bar": {
                "name": "Bookmarks Bar",
                "type": "folder",
                "children": [
                    {
                        "type": "url",
                        "name": "Metropolitan University Portal",
                        "url": "https://metropolitanuniversity.edu.bd/portal?token=secret999",
                    },
                    {
                        "type": "url",
                        "name": "My Passwords Vault",
                        "url": "https://vault.example.com",
                    },
                ],
            }
        }
    }
    (bm_dir / "Bookmarks").write_text(json.dumps(bm_data))

    # Fake installed apps
    monkeypatch.setattr(
        macos_knowledge,
        "_collect_installed_apps",
        lambda: [
            ("app", "Docker", "/Applications/Docker.app", "macOS app Docker", "app"),
            (
                "app",
                "Brave Browser",
                "/Applications/Brave Browser.app",
                "macOS app Brave Browser",
                "app",
            ),
        ],
    )

    stats = macos_knowledge.train_macos_index(include_notes=False)
    assert stats["apps"] == 2
    assert stats["projects"] >= 1
    assert stats["bookmarks"] == 1  # secret-titled bookmark filtered out
    assert stats["docs"] == 2  # dbms_notes.txt + README.md (.env/passwords skipped)
    assert macos_knowledge.search_knowledge("passwords", kind="doc") == []
    assert macos_knowledge.search_knowledge("OPENAI_API_KEY", kind="doc") == []

    # Bookmark URL query token was stripped cleanly
    bm_hits = macos_knowledge.search_knowledge("Metropolitan", kind="bookmark")
    assert len(bm_hits) == 1
    assert bm_hits[0]["target"] == "https://metropolitanuniversity.edu.bd/portal"
    assert "token=" not in bm_hits[0]["target"]

    # Project FTS5 retrieval + RAG grounding
    proj_hits = macos_knowledge.search_knowledge("wallet FastAPI", kind="project")
    assert proj_hits and proj_hits[0]["title"] == "wallet_app"
    assert "feat-payments" in proj_hits[0]["snippet"]
    rag = macos_knowledge.retrieve_relevant_context("tell me about BCNF normalization")
    assert "dbms_notes.txt" in rag
    assert "wallet_app" in macos_knowledge.compact_mac_profile()

    # Dynamic installed app resolution flows into macos_native & open_app
    assert macos_knowledge.resolve_installed_app("docker") == "Docker"
    assert macos_knowledge.resolve_installed_app("brave") == "Brave Browser"
    assert macos_native._canonical_app_name("Docker") == "Docker"


# -- 2. User-Taught Custom Voice Macros ---------------------------------------


def test_user_taught_macros_execute_single_and_compound(isolated_kb, monkeypatch):
    # Secret refused
    assert "won't save" in macos_knowledge.teach_macro(
        "my key", "copy sk-or-v1-abcdefghijklmnopqrstuv to clipboard"
    )
    # Self-loop refused
    assert "can't be identical" in macos_knowledge.teach_macro("open uni", "open uni")

    # Teach a compound macro and verify _instant executes both steps!
    msg = macos_knowledge.teach_macro(
        "night coding", "Turn on dark mode and check my battery"
    )
    assert "Learned voice macro" in msg

    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": calls.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("m1", "night coding")
    assert out == "OK:mac_dark_mode OK:mac_battery_status"
    assert [c[0] for c in calls] == ["mac_dark_mode", "mac_battery_status"]

    listed = macos_knowledge.run("teach_moxa_macro", {"action": "list"}, "list macros")
    assert "night coding" in listed
    assert macos_knowledge.delete_macro("night coding") is True
    assert macos_knowledge.match_macro("night coding") is None


# -- 3. Browser AGI Layer (DOM Inspect, Type/Submit, Click, Navigate) ---------


def test_browser_agi_inspect_type_tier2_and_tier3_guards(monkeypatch):
    monkeypatch.setattr(browser_agi.sys, "platform", "darwin")
    assert moxa_safety.tool_tier("chrome_type_text") == moxa_safety.TIER_2_CONFIRM

    # Inspect page returns untrusted DOM map
    fake_dom = {
        "url": "https://chatgpt.com/",
        "title": "ChatGPT",
        "inputs": [{"id": "m1", "label": "Message ChatGPT", "role": "textbox"}],
        "buttons": [{"id": "m2", "label": "Send"}],
        "links": [],
    }
    monkeypatch.setattr(
        browser_agi, "_run_chrome_js", lambda js, activate=False: json.dumps(fake_dom)
    )
    inspected = browser_agi.inspect_page()
    assert isinstance(inspected, dict) and "untrusted" in inspected
    assert inspected["data"]["inputs"][0]["id"] == "m1"

    # Tier-3: refuses secret text
    assert "Refused" in browser_agi.type_text_in_chrome(
        "sk-or-v1-abcdefghijklmnopqrstuv", submit=True
    )

    # Tier-2: submitting on facebook.com asks voice confirmation
    monkeypatch.setattr(
        browser_agi,
        "_probe_active_url_and_field",
        lambda target: ("https://www.facebook.com/", False),
    )
    confirm = browser_agi.type_text_in_chrome("Hello friends!", submit=True)
    assert isinstance(confirm, dict) and confirm["action"] == "chrome_submit_text"

    # Safe AI host (chatgpt.com) auto-submits cleanly without Tier-2 friction
    monkeypatch.setattr(
        browser_agi,
        "_probe_active_url_and_field",
        lambda target: ("https://chatgpt.com/", False),
    )
    monkeypatch.setattr(
        browser_agi,
        "_run_chrome_js",
        lambda js, activate=False: json.dumps(
            {"ok": True, "submitted": True, "label": "Message ChatGPT"}
        ),
    )
    sent = browser_agi.type_text_in_chrome("Explain B+ trees", submit=True)
    assert "submitted" in sent.lower()

    # Tier-3: password/card field rejected by JS returns clear refusal
    monkeypatch.setattr(
        browser_agi,
        "_run_chrome_js",
        lambda js, activate=False: json.dumps(
            {"ok": False, "reason": "BLOCKED_SECRET_FIELD"}
        ),
    )
    assert "never type into password" in browser_agi.type_text_in_chrome(
        "hello", submit=False
    )

    # Tier-3: risky payment/checkout clicks refused
    assert "Refused for safety" in browser_agi.smart_click("Checkout and Pay Now")

    # Safe button click succeeds
    monkeypatch.setattr(
        browser_agi,
        "_run_chrome_js",
        lambda js, activate=False: json.dumps({"ok": True, "label": "Subscribe"}),
    )
    assert browser_agi.smart_click("m2") == "Clicked 'Subscribe'."


def test_browser_agi_navigation_and_copy_url(monkeypatch):
    monkeypatch.setattr(browser_agi.sys, "platform", "darwin")
    monkeypatch.setattr(
        browser_agi,
        "_run_chrome_js",
        lambda js, activate=False: (
            "https://github.com/bikash-20/moxa?token=secret123"
            if "location.href" in js
            else "FOUND"
            if "window.find" in js
            else "Page"
        ),
    )
    copied: list[str] = []
    monkeypatch.setattr(
        macos_native,
        "clipboard_copy",
        lambda txt: copied.append(txt) or f"Copied to clipboard: '{txt}'",
    )
    assert "Went back" in browser_agi.navigate_chrome("back")
    assert "Went forward" in browser_agi.navigate_chrome("forward")
    assert "Refreshed" in browser_agi.navigate_chrome("reload")
    assert "Highlighted 'binary search'" in browser_agi.navigate_chrome(
        "find_text", "binary search"
    )
    url_msg = browser_agi.navigate_chrome("copy_url")
    assert "Copied URL" in url_msg
    assert copied == ["https://github.com/bikash-20/moxa"]  # token stripped!


# -- 4. Instant & Prefetch Voice Routing for AGI & Browser Tools --------------


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_subset"),
    [
        ("Train on my Mac", "mac_train_index", {"include_notes": True}),
        ("Scan my MacBook", "mac_train_index", {"include_notes": True}),
        (
            "Open my wallet project",
            "mac_knowledge_search",
            {"query": "wallet", "kind": "project", "open_match": True},
        ),
        (
            "Open my university bookmark",
            "chrome_navigate",
            {"action": "open_bookmark", "query": "university"},
        ),
        (
            "Remember that whenever I say open uni, open metropolitanuniversity.edu.bd",
            "teach_moxa_macro",
            {
                "action": "teach",
                "trigger": "open uni",
                "command": "open metropolitanuniversity.edu.bd",
            },
        ),
        (
            "Teach Moxa that focus now means turn on dark mode",
            "teach_moxa_macro",
            {
                "action": "teach",
                "trigger": "focus now",
                "command": "turn on dark mode",
            },
        ),
        ("List my voice macros", "teach_moxa_macro", {"action": "list"}),
        (
            "Forget macro open uni",
            "teach_moxa_macro",
            {"action": "delete", "trigger": "open uni"},
        ),
        ("Click m4", "chrome_smart_click", {"target": "m4"}),
        ("Previous page", "chrome_navigate", {"action": "back"}),
        ("Go back a page", "chrome_navigate", {"action": "back"}),
        ("Go forward", "chrome_navigate", {"action": "forward"}),
        ("Refresh this page", "chrome_navigate", {"action": "reload"}),
        ("Copy this page link", "chrome_navigate", {"action": "copy_url"}),
        ("Zoom in", "chrome_navigate", {"action": "zoom_in"}),
        ("Reset zoom", "chrome_navigate", {"action": "zoom_reset"}),
        (
            "Find binary search on this page",
            "chrome_navigate",
            {"action": "find_text", "query": "binary search"},
        ),
        (
            "Type explain quicksort and submit",
            "chrome_type_text",
            {"text": "explain quicksort", "submit": True},
        ),
        (
            "Type python tutorial into search box and press enter",
            "chrome_type_text",
            {"text": "python tutorial", "target": "search box", "submit": True},
        ),
    ],
)
def test_agi_and_browser_instant_routing(
    isolated_kb, monkeypatch, phrase, want_tool, want_subset
):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("agi", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == want_tool
    for k, v in want_subset.items():
        assert got_args.get(k) == v, (phrase, k, got_args)


def test_inspect_page_prefetch_and_yes_submit(monkeypatch):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    assert moxa_brain._prefetch("agi", "What buttons are on this page?") == (
        "OK:chrome_inspect_page"
    )
    assert moxa_brain._YES.match("Yes, submit it")
    assert moxa_brain._YES.match("Yes, post it")
