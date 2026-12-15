import numpy as np

from moxa_persona import moxa


def test_features_and_pass_through_when_off(tmp_path, monkeypatch):
    one_second = np.random.default_rng(0).normal(0, 0.1, 16000).astype(np.float32)
    assert moxa.fbank(one_second).shape == (98, 80)
    monkeypatch.setattr(moxa, "PRINT", tmp_path / "none.npy")
    moxa._owner.cache_clear()
    assert moxa.is_owner(one_second)  # nobody enrolled: everyone gets through
    moxa._owner.cache_clear()


def test_model_download_rejects_wrong_file(tmp_path, monkeypatch):
    monkeypatch.setattr(moxa, "DIR", tmp_path)
    monkeypatch.setattr(moxa, "MODEL", tmp_path / "m.onnx")
    junk = type("R", (), {"content": b"junk", "raise_for_status": lambda self: None})
    monkeypatch.setattr("httpx.get", lambda *a, **k: junk())
    assert not moxa.ensure_model()
    assert not moxa.MODEL.exists() and not list(tmp_path.iterdir())


def test_voice_routes_and_forget_command(tmp_path, monkeypatch):
    import pytest

    pytest.importorskip("faster_whisper")  # the voice extra; CI's base install lacks it
    import io
    import wave

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from moxa_persona.server import ultron_brain

    monkeypatch.setattr(moxa, "PRINT", tmp_path / "owner.npy")
    monkeypatch.setattr(moxa, "ensure_model", lambda: True)
    monkeypatch.setattr(
        moxa, "enroll", lambda clips: np.save(moxa.PRINT, [1.0])
    )
    app = FastAPI()
    app.include_router(ultron_brain.ultron_router)
    c = TestClient(app, base_url="http://127.0.0.1")
    assert c.get("/v1/moxa/voice").json() == {
        "enrolled": False,
        "lines": moxa.LINES,
    }

    def wav(secs):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
            w.writeframes(b"\0\0" * int(16000 * secs))
        return buf.getvalue()

    short = {f"clip{i}": (f"{i}.wav", wav(0.5)) for i in range(3)}
    assert c.post("/v1/ultron/voice", files=short).status_code == 400
    good = {f"clip{i}": (f"{i}.wav", wav(2)) for i in range(3)}
    assert c.post("/v1/ultron/voice", files=good).json() == {"enrolled": True}
    assert (
        c.post(
            "/v1/ultron/voice", files=good, headers={"Origin": "http://evil.com"}
        ).status_code
        == 403
    )
    assert "answer any voice" in ultron_brain._instant("t", "Moxa, forget my voice.")
    assert not moxa.PRINT.exists()
    assert "nothing to forget" in ultron_brain._instant("t", "forget my voice")
    assert "voice setup" in ultron_brain._instant("t", "Moxa, learn my voice.")


def test_voice_check_takes_raw_pcm(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from moxa_persona.server import ultron_brain

    monkeypatch.setattr(moxa, "PRINT", tmp_path / "owner.npy")
    moxa._owner.cache_clear()
    app = FastAPI()
    app.include_router(ultron_brain.ultron_router)
    c = TestClient(app, base_url="http://127.0.0.1")
    pcm = np.zeros(48000 * 2, np.int16).tobytes()  # 2 s at 48 kHz
    url = "/v1/moxa/voice/check?rate=48000"
    assert c.post(url, content=pcm).json() == {"owner": True, "score": None}
    monkeypatch.setattr(moxa, "active", lambda: True)
    got = []
    monkeypatch.setattr(moxa, "score", lambda clip: got.append(len(clip)) or 0.1)
    assert c.post(url, content=pcm).json()["owner"] is False
    assert got == [32000]  # resampled to 16 kHz
    moxa._owner.cache_clear()


def test_voice_check_stops_reading_when_upload_exceeds_limit(monkeypatch):
    import asyncio

    import pytest
    from fastapi import HTTPException

    from moxa_persona.server import ultron_brain

    monkeypatch.setattr(moxa, "active", lambda: True)

    class OversizedRequest:
        headers = {"host": "127.0.0.1"}

        async def stream(self):
            # One chunk already exceeds the 30-second limit at 8 kHz.
            yield b"\\0" * (8000 * 2 * 30 + 1)
            raise AssertionError("The endpoint continued reading an oversized body")

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(ultron_brain.ultron_voice_check(OversizedRequest(), rate=8000))

    assert exc_info.value.status_code == 413
