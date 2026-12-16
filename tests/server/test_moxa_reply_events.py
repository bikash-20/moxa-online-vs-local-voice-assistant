"""Status frames for the HUD orb: thinking effort and tool use in the reply stream."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from moxa_persona.server import assistant_tools, moxa_brain  # noqa: E402


def _script(rounds: int):
    """A fake model that calls one tool for `rounds` rounds, then answers."""
    state = {"n": 0}

    def chat_stream(_convo, **_kwargs):
        state["n"] += 1
        if state["n"] <= rounds:
            call = {
                "id": f"c{state['n']}",
                "function": {"name": "open_app", "arguments": '{"name": "calc"}'},
            }
            return {"content": "", "tool_calls": [call]}
            yield  # pragma: no cover - makes this a generator
        yield "Done, "
        yield "sir."
        return {"content": "Done, sir."}

    return chat_stream


@pytest.fixture
def brain(monkeypatch):
    monkeypatch.setattr(moxa_brain, "_instant", lambda conv, said: None)
    monkeypatch.setattr(moxa_brain, "_prefetch", lambda conv, said: None)
    monkeypatch.setattr(moxa_brain, "_run_tool", lambda conv, name, args, said="": "ok")
    monkeypatch.setattr(assistant_tools, "memory_facts", lambda: [])
    moxa_brain._DRAFTS.clear()
    moxa_brain._FINAL.clear()
    return moxa_brain


MSGS = [{"role": "user", "content": "open the calculator"}]


@pytest.mark.parametrize(
    ("rounds", "levels"),
    [(0, ["easy"]), (1, ["easy", "normal"]), (3, ["easy", "normal", "normal", "hard"])],
)
def test_effort_grows_with_tool_rounds(brain, monkeypatch, rounds, levels):
    monkeypatch.setattr(brain, "_chat_stream", _script(rounds))
    items = list(brain.reply_events("t", MSGS))
    efforts = [
        i["level"] for i in items if isinstance(i, dict) and i["type"] == "effort"
    ]
    assert efforts == levels
    tools = [
        (i["name"], i["phase"])
        for i in items
        if isinstance(i, dict) and i["type"] == "tool"
    ]
    assert tools == [("open_app", "start"), ("open_app", "end")] * rounds
    assert "".join(i for i in items if isinstance(i, str)).strip() == "Done, sir."


def test_reply_stream_is_text_only(brain, monkeypatch):
    monkeypatch.setattr(brain, "_chat_stream", _script(2))
    parts = list(brain.reply_stream("t", MSGS))
    assert all(isinstance(p, str) for p in parts)
    assert "".join(parts).strip() == "Done, sir."


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(moxa_brain.moxa_router)
    return TestClient(app, base_url="http://127.0.0.1")


def test_route_sends_frames_only_when_asked(brain, monkeypatch):
    monkeypatch.setattr(brain, "_chat_stream", _script(1))
    client = _client()
    plain = client.post("/v1/moxa/reply/stream", json={"messages": MSGS})
    assert plain.status_code == 200
    assert brain.EVENT_MARK not in plain.text
    assert plain.text.strip() == "Done, sir."

    monkeypatch.setattr(brain, "_chat_stream", _script(1))
    rich = client.post("/v1/moxa/reply/stream", json={"messages": MSGS, "events": True})
    text, frames = _split(rich.text, brain.EVENT_MARK)
    assert {"type": "tool", "name": "open_app", "phase": "start"} in frames
    assert {"type": "effort", "level": "normal", "round": 1} in frames
    assert text.strip() == "Done, sir."


def test_reset_and_clear_actions_routes(brain, monkeypatch):
    monkeypatch.setattr(moxa_brain, "clear_actions", lambda: 7)
    moxa_brain._DRAFTS["voice"] = {"to": "a@b.com", "subject": "hi", "body": "yo"}
    client = _client()
    r_reset = client.post("/v1/moxa/reset")
    assert r_reset.status_code == 200
    assert r_reset.json()["reset"] is True
    assert "voice" not in moxa_brain._DRAFTS

    r_clear = client.delete("/v1/moxa/actions")
    assert r_clear.status_code == 200
    assert r_clear.json() == {"cleared": 7}


def test_local_think_kwargs_and_tool_history():
    assert moxa_brain._local_think_kwargs("ministral-3:3b") == {}
    assert moxa_brain._local_think_kwargs("qwen2.5:3b") == {}
    assert moxa_brain._local_think_kwargs("qwen3:4b").get("think") is False
    assert moxa_brain._local_think_kwargs("nemotron-3.5-bolt:e4b").get("think") is False

    msgs = [
        {"role": "system", "content": "Base"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "42"},
    ]
    kept = moxa_brain._merge_system_messages(
        msgs, local_only=True, keep_tool_history=True
    )
    assert any(m.get("role") == "tool" for m in kept)
    stripped = moxa_brain._merge_system_messages(
        msgs, local_only=True, keep_tool_history=False
    )
    assert not any(m.get("role") == "tool" for m in stripped)
    assert any(
        t["function"]["name"] == "vscode_delete_file" for t in moxa_brain._local_tools()
    )


def test_local_ollama_connect_error_auto_starts_or_falls_back(monkeypatch):
    import httpx

    monkeypatch.setenv("MOXA_BRAIN_MODE", "local")
    started = {"called": 0}
    attempts = {"n": 0}

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"role": "assistant", "content": "Ready."}}]
            }

    def fake_post(url, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("Connection refused")
        return FakeResp()

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(
        moxa_brain,
        "_ensure_ollama_running",
        lambda: (started.__setitem__("called", started["called"] + 1) or True),
    )

    msg = moxa_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert msg["content"] == "Ready."
    assert started["called"] == 1
    assert attempts["n"] == 2

    # When Ollama stays unreachable and OpenRouter key is configured, fall back cleanly
    def fail_post(*a, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", fail_post)
    monkeypatch.setattr(moxa_brain, "_ensure_ollama_running", lambda: False)
    monkeypatch.setattr(moxa_brain, "_openrouter_key", lambda: "sk-test")
    monkeypatch.setattr(
        moxa_brain,
        "_openrouter_chat",
        lambda msgs, tools: {"role": "assistant", "content": "From cloud."},
    )
    msg2 = moxa_brain._chat([{"role": "user", "content": "hi"}], tools=False)
    assert msg2["content"] == "From cloud."


def _split(body: str, mark: str) -> tuple[str, list[dict]]:
    """Separate answer text from status frames (mark + one JSON line)."""
    head, *rest = body.split(mark)
    text, frames = [head], []
    for chunk in rest:
        line, _, tail = chunk.partition("\n")
        frames.append(json.loads(line))
        text.append(tail)
    return "".join(text), frames
