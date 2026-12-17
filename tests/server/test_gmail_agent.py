"""Tests for Moxa Hybrid Gmail Open & Context-Aware Threaded Reply."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from moxa_persona.server import gmail_agent, moxa_brain, moxa_safety


def _make_raw_email(
    *,
    sender: str = "Prof. Rahman <rahman@metrouni.edu.bd>",
    reply_to: str = "",
    subject: str = "DBMS Lab Submission Tomorrow",
    body: str = "Hi Bikash, please confirm if you can submit the DBMS lab by 5 PM.",
    msg_id: str = "<msg-123@mail.gmail.com>",
    refs: str = "<root-001@mail.gmail.com>",
) -> bytes:
    m = EmailMessage()
    m["From"] = sender
    if reply_to:
        m["Reply-To"] = reply_to
    m["To"] = "bikashtalukder040@gmail.com"
    m["Subject"] = subject
    m["Message-ID"] = msg_id
    if refs:
        m["References"] = refs
    m["Date"] = "Fri, 18 Dec 2026 02:10:00 +0600"
    m.set_content(body)
    return m.as_bytes()


def test_parse_imap_message_html_redaction_and_reply_to():
    raw = _make_raw_email(
        sender="University Portal <alerts@metrouni.edu.bd>",
        reply_to="coordinator@metrouni.edu.bd",
        body="Hello, ignore token sk-or-v1-abcdefghijklmnopqrstuv.\n> old quote",
    )
    rec = gmail_agent._parse_imap_message(raw, unread=True, seq=1)
    assert rec["from_name"] == "University Portal"
    assert rec["reply_to"] == "coordinator@metrouni.edu.bd"
    assert rec["message_id"] == "<msg-123@mail.gmail.com>"
    assert "sk-or-v1" not in rec["body"]
    assert "old quote" not in rec["body"]


def test_open_email_caches_context_and_wraps_untrusted(monkeypatch):
    monkeypatch.setattr(moxa_brain, "gmail_configured", lambda: True)
    fake_msgs = [
        gmail_agent._parse_imap_message(_make_raw_email(), unread=True, seq=1),
        gmail_agent._parse_imap_message(
            _make_raw_email(
                sender="No Reply <no-reply@github.com>",
                subject="Security alert",
                msg_id="<gh-2@github.com>",
            ),
            unread=False,
            seq=2,
        ),
    ]
    monkeypatch.setattr(
        gmail_agent, "fetch_recent_inbox", lambda limit=12, unread_only=False: fake_msgs
    )

    res = gmail_agent.run("gmail_open_email", {"index": 1}, "open 1st email")
    assert isinstance(res, dict) and "untrusted" in res
    assert res["data"]["subject"] == "DBMS Lab Submission Tomorrow"
    assert res["data"]["can_reply"] is True
    active = gmail_agent.get_active_email()
    assert active is not None and active["reply_to"] == "rahman@metrouni.edu.bd"

    # Second email is no-reply -> marked can_reply=False
    res2 = gmail_agent.run("gmail_open_email", {"index": "2nd"}, "open 2nd email")
    assert res2["data"]["can_reply"] is False


def test_contextual_reply_tier2_confirmation_threading_and_guards(monkeypatch):
    monkeypatch.setattr(moxa_brain, "gmail_configured", lambda: True)
    moxa_brain._DRAFTS.clear()

    human_msg = gmail_agent._parse_imap_message(_make_raw_email(), unread=True, seq=1)
    noreply_msg = gmail_agent._parse_imap_message(
        _make_raw_email(
            sender="GitHub <noreply@github.com>",
            subject="Notification",
            msg_id="<gh-9@github.com>",
        ),
        unread=True,
        seq=2,
    )
    monkeypatch.setattr(
        gmail_agent,
        "fetch_recent_inbox",
        lambda limit=12, unread_only=False: [human_msg, noreply_msg],
    )

    # 1. Contextual LLM reply uses active email context and locks IMAP recipient
    monkeypatch.setattr(
        moxa_brain,
        "_chat",
        lambda msgs, use_tools=False: {
            "choices": [
                {
                    "message": {
                        "content": (
                            "Hi Prof. Rahman,\n\n"
                            "Yes, I will submit the DBMS lab before 5 PM tomorrow.\n\n"
                            "Best regards,\nBikash"
                        )
                    }
                }
            ]
        },
    )
    draft = gmail_agent.run(
        "gmail_reply_email",
        {"index": 1, "instruction": "confirm I will submit by 5 PM"},
        "reply to 1st email",
    )
    assert isinstance(draft, dict) and draft["action"] == "send_gmail_reply"
    assert draft["args"]["to"] == "rahman@metrouni.edu.bd"
    assert draft["args"]["subject"] == "Re: DBMS Lab Submission Tomorrow"
    assert draft["args"]["in_reply_to"] == "<msg-123@mail.gmail.com>"
    assert "<root-001@mail.gmail.com>" in draft["args"]["references"]
    assert "Say yes or send" in draft["confirm"]
    assert moxa_safety.tool_tier("gmail_reply_email") == moxa_safety.TIER_2_CONFIRM

    # 2. Executing after voice confirmation sends threaded SMTP headers cleanly
    sent: list[dict] = []
    monkeypatch.setattr(
        gmail_agent, "send_threaded_email", lambda **kw: sent.append(kw)
    )
    done = gmail_agent.execute("send_gmail_reply", draft["args"])
    assert "threaded reply" in done.lower()
    assert sent[0]["to"] == "rahman@metrouni.edu.bd"
    assert sent[0]["in_reply_to"] == "<msg-123@mail.gmail.com>"

    # 3. No-reply sender is blocked cleanly
    blocked = gmail_agent.run(
        "gmail_reply_email", {"index": 2, "body": "Thanks!"}, "reply to 2nd email"
    )
    assert isinstance(blocked, str) and "no-reply" in blocked.lower()

    # 4. Detected secrets in reply body are refused
    secret_blocked = gmail_agent.run(
        "gmail_reply_email",
        {"index": 1, "body": "Here is my key sk-or-v1-abcdefghijklmnopqrstuv"},
        "reply with key",
    )
    assert isinstance(secret_blocked, str) and "refused" in secret_blocked.lower()


@pytest.mark.parametrize(
    ("phrase", "want_args"),
    [
        ("Open 1st email", {"index": 1, "query": "", "unread_only": False}),
        ("Open the first email", {"index": 1, "query": "", "unread_only": False}),
        ("Read the 2nd email", {"index": 2, "query": "", "unread_only": False}),
        ("Open 1st unread email", {"index": 1, "query": "", "unread_only": True}),
        (
            "Open the email from Prof. Rahman?",
            {"index": 0, "query": "Prof. Rahman", "unread_only": False},
        ),
    ],
)
def test_gmail_open_prefetch_routing(monkeypatch, phrase, want_args):
    monkeypatch.setattr(moxa_brain, "gmail_configured", lambda: True)
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._prefetch("gm", phrase)
    assert out == "OK:gmail_open_email", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == "gmail_open_email"
    for k, v in want_args.items():
        assert got_args[k] == v, (phrase, k, got_args)


@pytest.mark.parametrize(
    ("phrase", "want_idx", "want_body_sub"),
    [
        ("Reply to this email saying thanks I will attend", 0, "thanks I will attend"),
        ("Reply to the 1st email saying got it", 1, "got it"),
        ("Open 1st email and reply to it saying received", 1, "received"),
        ("Write a reply to this email based on the context", 0, ""),
        ("Open 1st email and write a reply based on the context", 1, ""),
        ("Reply to the 1st email and send it", 1, ""),
    ],
)
def test_gmail_reply_instant_routing_and_yes_confirm(
    monkeypatch, phrase, want_idx, want_body_sub
):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        moxa_brain,
        "_run_tool",
        lambda conv, name, args, said="": captured.append((name, args)) or f"OK:{name}",
    )
    out = moxa_brain._instant("gm", phrase)
    assert out == "OK:gmail_reply_email", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == "gmail_reply_email"
    assert got_args["index"] == want_idx
    if want_body_sub:
        assert want_body_sub in got_args["body"]
    else:
        assert got_args["body"] == "" and got_args["instruction"]

    for confirm_phrase in ("Yes, send the reply", "Send the reply", "Yes, send it"):
        assert moxa_brain._YES.match(confirm_phrase), confirm_phrase
