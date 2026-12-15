"""Tests for Moxa's dual online/offline voice assistant and male-only voice policy."""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from ultron import ultron_voice
from ultron.cli._voice_chat import VoiceSession, handle_voice_command
from ultron.core import paths
from ultron.speech._text_normalize import normalize_for_speech
from ultron.speech.kokoro_tts import KokoroTTSBackend
from ultron.speech.mlx_tts import MLXTTSBackend, _resolve_male_speaker


def _fake_wav(sr: int = 24000, dur_s: float = 0.1) -> bytes:
    buf = io.BytesIO()
    samples = np.zeros(int(sr * dur_s), dtype=np.float32)
    sf.write(buf, samples, sr, format="WAV")
    return buf.getvalue()


class TestStrictMaleVoicePolicy:
    def test_mlx_backend_blocks_female_speakers(self) -> None:
        backend = MLXTTSBackend()
        for female in ("Vivian", "Serena", "Ono_Anna", "Sohee", "vivian", "serena"):
            assert _resolve_male_speaker(female) == "Ryan"
        assert _resolve_male_speaker("Ryan") == "Ryan"
        assert _resolve_male_speaker("aiden") == "Aiden"
        assert "Vivian" not in backend.available_voices()
        assert "Serena" not in backend.available_voices()
        assert "Ryan" in backend.available_voices()

    def test_kokoro_male_voices_curated(self) -> None:
        males = KokoroTTSBackend.male_voices()
        assert "bm_daniel" in males
        assert "am_michael" in males
        assert all(v[1] == "m" for v in males)

    def test_ultron_voice_enforces_male_online_and_local(self) -> None:
        assert (
            ultron_voice.resolve_male_online_voice("en-US-JennyNeural")
            == "en-US-ChristopherNeural"
        )
        assert (
            ultron_voice.resolve_male_online_voice("en-GB-SoniaNeural")
            == "en-US-ChristopherNeural"
        )
        assert (
            ultron_voice.resolve_male_online_voice("en-GB-RyanNeural")
            == "en-GB-RyanNeural"
        )
        assert (
            ultron_voice.resolve_male_online_voice(None, "नमस्ते मोक्सा")
            == "hi-IN-MadhurNeural"
        )
        assert ultron_voice.resolve_male_mlx_voice("Vivian") == "Ryan"
        assert ultron_voice.resolve_male_mlx_voice("Aiden") == "Aiden"
        assert ultron_voice.resolve_male_kokoro_voice("af_heart") == "bm_daniel"
        assert ultron_voice.resolve_male_kokoro_voice("am_michael") == "am_michael"

    def test_voice_session_rejects_female_voices(self) -> None:
        @dataclass
        class _Speech:
            tts_backend: str = "mlx_tts"
            voice_id: str = "Ryan"
            voice_speed: float = 1.0

        @dataclass
        class _Cfg:
            speech: _Speech

        session = VoiceSession(config=_Cfg(speech=_Speech()))
        for bad in ("Vivian", "Serena", "af_heart", "bf_emma", "nova"):
            with pytest.raises(ValueError, match="male voices only"):
                session.set_voice(bad, persist=False)

        assert session.set_voice("Aiden", persist=False) == ("mlx_tts", "Aiden", 1.0)
        assert session.set_voice("bm_daniel", persist=False) == (
            "kokoro",
            "bm_daniel",
            1.0,
        )
        assert session.set_voice("am_michael", persist=False) == (
            "kokoro",
            "am_michael",
            1.0,
        )

    def test_handle_voice_command_blocks_female_in_repl(self) -> None:
        @dataclass
        class _Speech:
            tts_backend: str = "mlx_tts"
            voice_id: str = "Ryan"
            voice_speed: float = 1.0

        @dataclass
        class _Cfg:
            speech: _Speech

        messages: list[str] = []

        class _Console:
            def print(self, msg: object) -> None:
                messages.append(str(msg))

        session = VoiceSession(config=_Cfg(speech=_Speech()))
        assert handle_voice_command("/voice set Vivian", _Console(), session) is True
        assert any("male voices only" in m for m in messages)


class TestOnlineToOfflineFallback:
    def test_online_failure_falls_back_to_local_male_voice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MOXA_VOICE_MODE", raising=False)
        monkeypatch.setattr(
            ultron_voice,
            "_synth_online",
            lambda text, voice=None: (_ for _ in ()).throw(RuntimeError("offline")),
        )
        monkeypatch.setattr(
            ultron_voice,
            "synth_offline_with_meta",
            lambda text, voice=None, speed=1.0: (
                np.ones(2400, dtype=np.float32) * 0.1,
                24000,
                "mlx_tts",
                "Ryan",
            ),
        )
        audio, sr, backend_id, voice_id = ultron_voice.synth_with_meta("Hello Moxa")
        assert sr == 24000
        assert len(audio) == 2400
        assert backend_id == "mlx_tts"
        assert voice_id == "Ryan"

    def test_explicit_offline_skips_online(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        online_called = []
        monkeypatch.setattr(
            ultron_voice,
            "_synth_online",
            lambda text, voice=None: online_called.append(text),
        )
        monkeypatch.setattr(
            ultron_voice,
            "synth_offline_with_meta",
            lambda text, voice=None, speed=1.0: (
                np.ones(1200, dtype=np.float32) * 0.1,
                24000,
                "kokoro",
                "bm_daniel",
            ),
        )
        audio, sr, backend_id, voice_id = ultron_voice.synth_with_meta(
            "Testing local", voice="bm_daniel", offline=True
        )
        assert online_called == []
        assert backend_id == "kokoro"
        assert voice_id == "bm_daniel"
        assert sr == 24000 and len(audio) == 1200


class TestMoxaConfigBrainAndPlatform:
    def test_moxa_home_takes_precedence_over_openjarvis_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        moxa_dir = tmp_path / "moxa_home"
        oj_dir = tmp_path / "oj_home"
        monkeypatch.setenv("MOXA_HOME", str(moxa_dir))
        monkeypatch.setenv("OPENJARVIS_HOME", str(oj_dir))
        assert paths.get_config_dir() == moxa_dir.resolve()

    def test_text_normalizer_cleans_markdown_and_preserves_prose(self) -> None:
        raw = (
            "**Moxa** ran `uv sync` — see [docs](https://example.com) and "
            "```python\nprint(1)\n```."
        )
        cleaned = normalize_for_speech(raw)
        assert "**" not in cleaned
        assert "```" not in cleaned
        assert "https://" not in cleaned
        assert "Moxa" in cleaned
        assert "docs" in cleaned

    def test_moxa_brain_wake_and_instant_commands(self) -> None:
        from ultron.server import ultron_brain

        t_reply = ultron_brain._instant("t", "Hey Moxa, what's the time?")
        d_reply = ultron_brain._instant("t", "Moxa, what day is today?")
        assert t_reply and t_reply.startswith("It's")
        assert d_reply and d_reply.startswith("Today is")
        assert ultron_brain._YES.match("yes moxa")
        assert ultron_brain.LOCAL_MODEL

    def test_moxa_desktop_wake_and_mac_mic_helpers(self) -> None:
        from ultron import ultron_desktop

        assert (
            ultron_desktop._WAKE_PREFIX.sub("", "Hey Moxa, what's the weather?").strip()
            == "what's the weather?"
        )
        assert ultron_desktop._WAKE_PREFIX.match("Moxa.")
        assert ultron_desktop._WAKE_PREFIX.match("Hey Moksha, hi")
        assert not ultron_desktop._WAKE_PREFIX.match("Hey Ultron, hi")
        assert not ultron_desktop._WAKE_PREFIX.match("Ultraviolet light")
        assert isinstance(ultron_desktop.list_mics(), list)

    def test_moxa_http_routes_status_and_speak(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from ultron.server.ultron_brain import ultron_router

        monkeypatch.setattr(
            ultron_voice,
            "synth_with_meta",
            lambda text, voice=None, offline=False, speed=1.0: (
                np.zeros(2400, dtype=np.float32),
                24000,
                "mlx_tts",
                "Ryan",
            ),
        )
        app = FastAPI()
        app.include_router(ultron_router)
        client = TestClient(app, base_url="http://127.0.0.1:8000")

        r = client.post(
            "/v1/moxa/speak",
            json={"text": "Moxa online.", "offline": True, "voice": "Ryan"},
        )
        assert r.status_code == 200
        assert r.headers["content-type"] == "audio/wav"
        assert r.headers["x-moxa-voice-backend"] == "mlx_tts"
        assert r.headers["x-moxa-voice-id"] == "Ryan"
        assert r.content[:4] == b"RIFF"

        s = client.get("/v1/moxa/status")
        assert s.status_code == 200
        body = s.json()
        assert body["name"] == "Moxa"
        assert body["offline"]["default_local_voice"] == "Ryan"
        assert body["online"]["edge_voice"] == "en-US-ChristopherNeural"
