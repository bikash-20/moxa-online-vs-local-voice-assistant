"""Tests for Moxa's online/offline voice engine, brain routing, and male-only policy."""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from moxa_persona import moxa_voice
from moxa_persona.cli._voice_chat import VoiceSession, handle_voice_command
from moxa_persona.core import paths
from moxa_persona.speech._text_normalize import normalize_for_speech
from moxa_persona.speech.kokoro_tts import KokoroTTSBackend
from moxa_persona.speech.mlx_tts import MLXTTSBackend, _resolve_male_speaker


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

    def test_moxa_voice_enforces_male_online_elevenlabs_and_local(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MOXA_FX", raising=False)
        monkeypatch.delenv("ULTRON_FX", raising=False)
        assert moxa_voice._default_fx_amount() == 0.0

        # Default online male voice is clean zero-FX Brian Multilingual
        assert (
            moxa_voice.resolve_male_online_voice(None)
            == "en-US-BrianMultilingualNeural"
        )
        assert (
            moxa_voice.resolve_male_online_voice("en-US-JennyNeural")
            == "en-US-BrianMultilingualNeural"
        )
        assert (
            moxa_voice.resolve_male_online_voice("en-GB-SoniaNeural")
            == "en-US-BrianMultilingualNeural"
        )
        assert (
            moxa_voice.resolve_male_online_voice("en-US-AndrewMultilingualNeural")
            == "en-US-AndrewMultilingualNeural"
        )
        assert (
            moxa_voice.resolve_male_online_voice("en-GB-RyanNeural")
            == "en-GB-RyanNeural"
        )
        assert (
            moxa_voice.resolve_male_online_voice(None, "नमस्ते मोक्सा")
            == "hi-IN-MadhurNeural"
        )

        # ElevenLabs strictly male resolution
        assert moxa_voice.resolve_male_elevenlabs_voice("Brian") == (
            "Brian",
            moxa_voice.MALE_ELEVENLABS_VOICES["Brian"],
        )
        assert moxa_voice.resolve_male_elevenlabs_voice("Rachel") == (
            "George",
            moxa_voice.MALE_ELEVENLABS_VOICES["George"],
        )
        assert moxa_voice.is_elevenlabs_voice("George") is True
        assert (
            moxa_voice.is_elevenlabs_voice("en-US-BrianMultilingualNeural") is False
        )

        # Local MLX & Kokoro strictly male resolution
        assert moxa_voice.resolve_male_mlx_voice("Vivian") == "Ryan"
        assert moxa_voice.resolve_male_mlx_voice("Aiden") == "Aiden"
        assert moxa_voice.resolve_male_kokoro_voice("af_heart") == "bm_daniel"
        assert moxa_voice.resolve_male_kokoro_voice("am_michael") == "am_michael"

    def test_zero_fx_default_returns_clean_unmodified_audio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MOXA_FX", raising=False)
        monkeypatch.delenv("ULTRON_FX", raising=False)
        t = np.linspace(0, 0.25, 6000, dtype=np.float32)
        sine = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        out = moxa_voice.fx(sine, 24000)
        assert np.allclose(out, sine)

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
    def test_elevenlabs_priority_and_fallback_to_edge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MOXA_VOICE_MODE", raising=False)
        monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_test_fake_key")

        # 1) When ElevenLabs succeeds, auto mode uses it first
        monkeypatch.setattr(
            moxa_voice,
            "_synth_elevenlabs",
            lambda text, voice=None, speed=1.0: (
                np.ones(2400, dtype=np.float32) * 0.2,
                24000,
                "elevenlabs",
                "George",
            ),
        )
        audio, sr, backend_id, voice_id = moxa_voice.synth_with_meta("Hello Moxa")
        assert backend_id == "elevenlabs"
        assert voice_id == "George"
        assert sr == 24000 and len(audio) == 2400

        # 2) When ElevenLabs fails, it cleanly falls back to Edge Brian Multilingual
        monkeypatch.setattr(
            moxa_voice,
            "_synth_elevenlabs",
            lambda text, voice=None, speed=1.0: (_ for _ in ()).throw(
                RuntimeError("quota")
            ),
        )
        monkeypatch.setattr(
            moxa_voice,
            "_synth_online",
            lambda text, voice=None, speed=1.0: (
                np.ones(1800, dtype=np.float32) * 0.15,
                24000,
                "edge_tts",
                "en-US-BrianMultilingualNeural",
            ),
        )
        audio2, sr2, backend2, voice2 = moxa_voice.synth_with_meta("Hello Moxa")
        assert backend2 == "edge_tts"
        assert voice2 == "en-US-BrianMultilingualNeural"
        assert sr2 == 24000 and len(audio2) == 1800

    def test_online_failure_falls_back_to_local_male_voice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MOXA_VOICE_MODE", raising=False)
        monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
        monkeypatch.setattr(
            moxa_voice,
            "_synth_online",
            lambda text, voice=None, speed=1.0: (_ for _ in ()).throw(
                RuntimeError("offline")
            ),
        )
        monkeypatch.setattr(
            moxa_voice,
            "synth_offline_with_meta",
            lambda text, voice=None, speed=1.0: (
                np.ones(2400, dtype=np.float32) * 0.1,
                24000,
                "mlx_tts",
                "Ryan",
            ),
        )
        audio, sr, backend_id, voice_id = moxa_voice.synth_with_meta("Hello Moxa")
        assert sr == 24000
        assert len(audio) == 2400
        assert backend_id == "mlx_tts"
        assert voice_id == "Ryan"

    def test_explicit_offline_skips_online(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        online_called = []
        monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
        monkeypatch.setattr(
            moxa_voice,
            "_synth_online",
            lambda text, voice=None, speed=1.0: online_called.append(text),
        )
        monkeypatch.setattr(
            moxa_voice,
            "synth_offline_with_meta",
            lambda text, voice=None, speed=1.0: (
                np.ones(1200, dtype=np.float32) * 0.1,
                24000,
                "kokoro",
                "bm_daniel",
            ),
        )
        audio, sr, backend_id, voice_id = moxa_voice.synth_with_meta(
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

    def test_local_prompt_merge_and_text_sanitizer(self) -> None:
        from moxa_persona.server import moxa_brain

        convo = [
            {
                "role": "system",
                "content": (
                    "You are Moxa. You have tools for live data "
                    "(web_search, get_weather)."
                ),
            },
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "What's the news?"},
        ]
        local_msgs = moxa_brain._merge_system_messages(convo, local_only=True)
        sys_msgs = [m for m in local_msgs if m["role"] == "system"]
        assert len(sys_msgs) == 1
        assert "You have tools for live data (" not in sys_msgs[0]["content"]
        assert "Be concise." in sys_msgs[0]["content"]

        cleaned = moxa_brain._clean_local_text(
            "assistant Let me check... (websearch) Today's headline is ready."
        )
        assert not cleaned.lower().startswith("assistant")
        assert "(websearch)" not in cleaned
        assert "Today's headline is ready." in cleaned

    def test_openrouter_routing_when_omniroute_unreachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain

        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
        monkeypatch.delenv("MOXA_BRAIN_MODE", raising=False)
        monkeypatch.setattr(
            moxa_brain.httpx,
            "post",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("omniroute down")),
        )
        monkeypatch.setattr(
            moxa_brain,
            "_openrouter_chat",
            lambda msgs, tools=False: {
                "role": "assistant",
                "content": "Direct OpenRouter reply.",
            },
        )
        msg = moxa_brain._chat(
            [{"role": "user", "content": "Hello"}], tools=False, offline=False
        )
        assert msg["content"] == "Direct OpenRouter reply."

    def test_weather_prefetch_uses_home_city_and_ip_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain

        monkeypatch.setenv("MOXA_HOME_CITY", "Dhaka")
        captured: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            moxa_brain,
            "_run_tool",
            lambda conv, name, args, said="": (
                captured.append((name, args)) or "sunny 30C"
            ),
        )
        res = moxa_brain._prefetch("c1", "So what's the today's weather")
        assert res == "sunny 30C"
        assert captured == [("get_weather", {"location": "Dhaka"})]

        # When MOXA_HOME_CITY is unset, fall back to free IP geolocation
        captured.clear()
        monkeypatch.delenv("MOXA_HOME_CITY", raising=False)
        monkeypatch.delenv("ULTRON_HOME_CITY", raising=False)
        monkeypatch.setattr(moxa_brain, "_detect_city", lambda: "Chittagong")
        res2 = moxa_brain._prefetch("c1", "What's today's weather?")
        assert res2 == "sunny 30C"
        assert captured == [("get_weather", {"location": "Chittagong"})]

    def test_live_news_topic_extraction_rss_parser_and_prefetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain

        assert moxa_brain._extract_news_topic("about today's news.") == ""
        assert (
            moxa_brain._extract_news_topic("latest Bangladesh news today")
            == "Bangladesh"
        )
        assert moxa_brain._extract_news_topic("AI tech headlines") == "AI tech"

        sample_rss = (
            "<rss><channel>"
            "<item><title>AI breakthrough announced - Reuters</title>"
            "<pubDate>Tue, 16 Dec 2026 00:00:00 GMT</pubDate></item>"
            "<item><title>AI breakthrough announced - Reuters</title></item>"
            "<item><title>Markets rally</title><source>BBC</source></item>"
            "</channel></rss>"
        )
        parsed = moxa_brain._parse_rss_headlines(sample_rss, 5)
        assert len(parsed) == 2
        assert parsed[0]["title"] == "AI breakthrough announced"
        assert parsed[0]["publisher"] == "Reuters"
        assert parsed[1]["title"] == "Markets rally"
        assert parsed[1]["publisher"] == "BBC"

        captured: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            moxa_brain,
            "_run_tool",
            lambda conv, name, args, said="": (
                captured.append((name, args)) or "Live top headlines"
            ),
        )
        out = moxa_brain._prefetch("c2", "Tell me about today's news.")
        assert out == "Live top headlines"
        assert captured == [("get_news", {"topic": "", "limit": 5})]

    def test_gmail_and_personal_tools_prefetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain

        # Missing GMAIL_APP_PASSWORD -> clear guidance instead of hallucinating
        monkeypatch.setenv("GMAIL_ADDRESS", "user@example.com")
        monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
        assert moxa_brain.gmail_configured() is False
        guidance = moxa_brain._prefetch("c3", "Check my recent emails")
        assert guidance and "GMAIL_APP_PASSWORD" in guidance

        # When configured -> calls check_email (read-only), skips compose/send
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
        assert moxa_brain.gmail_configured() is True
        captured: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            moxa_brain,
            "_run_tool",
            lambda conv, name, args, said="": (
                captured.append((name, args)) or f"ok:{name}"
            ),
        )
        assert (
            moxa_brain._prefetch("c3", "Check my recent emails") == "ok:check_email"
        )
        assert captured[-1] == ("check_email", {"limit": 5})

        captured.clear()
        assert moxa_brain._prefetch("c3", "Send an email to Alex") is None
        assert captured == []

        assert (
            moxa_brain._prefetch("c3", "What's on my calendar tomorrow?")
            == "ok:calendar_events"
        )
        assert captured[-1] == ("calendar_events", {"day": "tomorrow"})

        assert (
            moxa_brain._prefetch("c3", "Show my reminders") == "ok:list_reminders"
        )
        assert (
            moxa_brain._prefetch("c3", "What is my CPU usage?")
            == "ok:system_status"
        )

    def test_instant_website_app_reminder_and_memory_actions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain

        calls: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            moxa_brain,
            "_run_tool",
            lambda conv, name, args, said="": (
                calls.append((name, args)) or f"ran:{name}"
            ),
        )

        assert (
            moxa_brain._instant("t", "Okay open www.metropolitanuniversity.com")
            == "ran:open_website"
        )
        assert calls[-1] == (
            "open_website",
            {"url_or_search": "www.metropolitanuniversity.com"},
        )

        assert moxa_brain._instant("t", "Open the Chrome website") == "ran:open_app"
        assert calls[-1] == ("open_app", {"name": "Chrome"})

        assert moxa_brain._instant("t", "Open YouTube") == "ran:open_website"
        assert calls[-1] == ("open_website", {"url_or_search": "youtube.com"})

        assert moxa_brain._instant("t", "Open Insta") == "ran:open_website"
        assert calls[-1] == ("open_website", {"url_or_search": "instagram.com"})

        assert moxa_brain._instant("t", "Open Google Classroom") == "ran:open_website"
        assert calls[-1] == ("open_website", {"url_or_search": "classroom.google.com"})

        # Env-driven personal bookmarks override generic site defaults
        monkeypatch.setenv(
            "MOXA_BOOKMARKS",
            "linkedin=https://linkedin.com/in/bikash,uni=https://www.metropolitanuniversity.com",
        )
        assert (
            moxa_brain._instant("t", "Open my LinkedIn profile") == "ran:open_website"
        )
        assert calls[-1] == (
            "open_website",
            {"url_or_search": "https://linkedin.com/in/bikash"},
        )
        assert moxa_brain._instant("t", "Open my uni portal") == "ran:open_website"
        assert calls[-1] == (
            "open_website",
            {"url_or_search": "https://www.metropolitanuniversity.com"},
        )

        # Classroom updates route through _prefetch -> check_classroom
        monkeypatch.setenv("GMAIL_ADDRESS", "user@example.com")
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
        calls.clear()
        assert (
            moxa_brain._prefetch("c4", "Any updates from my Google Classroom?")
            == "ran:check_classroom"
        )
        assert calls[-1] == ("check_classroom", {"limit": 6})

        assert (
            moxa_brain._instant("t", "Remind me in 15 minutes to check email")
            == "ran:set_reminder"
        )
        assert calls[-1] == (
            "set_reminder",
            {"in_minutes": 15, "text": "check email"},
        )

        assert (
            moxa_brain._instant(
                "t", "Remember that I study at Metropolitan University"
            )
            == "ran:remember"
        )
        assert calls[-1] == (
            "remember",
            {"fact": "I study at Metropolitan University"},
        )

    def test_instant_scroll_autoscroll_and_moxa_browser_commands(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain, pc_control

        calls: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            moxa_brain,
            "_run_tool",
            lambda conv, name, args, said="": (
                calls.append((name, args)) or f"ran:{name}"
            ),
        )

        assert (
            moxa_brain._instant("t", "Scroll down my Facebook") == "ran:scroll_screen"
        )
        assert calls[-1] == (
            "scroll_screen",
            {"direction": "down", "amount": 1, "target": "Facebook"},
        )

        assert moxa_brain._instant("t", "Scroll down 3 times") == "ran:scroll_screen"
        assert calls[-1] == (
            "scroll_screen",
            {"direction": "down", "amount": 3, "target": ""},
        )

        assert moxa_brain._instant("t", "Scroll up a lot") == "ran:scroll_screen"
        assert calls[-1] == (
            "scroll_screen",
            {"direction": "up", "amount": 3, "target": ""},
        )

        assert moxa_brain._instant("t", "Go to top") == "ran:scroll_screen"
        assert calls[-1] == (
            "scroll_screen",
            {"direction": "top", "amount": 1, "target": ""},
        )

        assert (
            moxa_brain._instant("t", "Keep scrolling my Instagram slowly")
            == "ran:auto_scroll"
        )
        assert calls[-1] == (
            "auto_scroll",
            {
                "action": "start",
                "direction": "down",
                "speed": "slow",
                "target": "Instagram",
            },
        )

        assert moxa_brain._instant("t", "Stop scrolling") == "ran:auto_scroll"
        assert calls[-1] == ("auto_scroll", {"action": "stop"})

        assert (
            moxa_brain._instant("t", "Open Facebook in Moxa browser")
            == "ran:browser_open"
        )
        assert calls[-1] == ("browser_open", {"url": "https://facebook.com"})

        # Verify pc_control._scroll_once delegates to Moxa browser when open
        from moxa_persona.server import browser_control

        monkeypatch.setattr(browser_control, "has_open_page", lambda: True)
        monkeypatch.setattr(
            browser_control,
            "run",
            lambda name, args, said="": f"bscroll:{args['direction']}:{args['pages']}",
        )
        assert (
            pc_control._scroll_once("down", 2, "facebook") == "bscroll:down:2"
        )

    def test_instant_moxa_ui_focus_tabs_youtube_and_page_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from moxa_persona.server import moxa_brain

        calls: list[tuple[str, dict]] = []
        monkeypatch.setattr(
            moxa_brain,
            "_run_tool",
            lambda conv, name, args, said="": (
                calls.append((name, args)) or f"ran:{name}"
            ),
        )

        # Return to Moxa Voice UI
        for phrase in (
            "Go back to the Moxa UI",
            "Go back to the Moxa voice UI",
            "Back to Moxa",
            "Switch to Moxa",
        ):
            assert moxa_brain._instant("t", phrase) == "ran:focus_moxa_ui"
            assert calls[-1] == ("focus_moxa_ui", {})

        # Switch Chrome tabs
        assert (
            moxa_brain._instant("t", "Switch to the YouTube tab")
            == "ran:switch_chrome_tab"
        )
        assert calls[-1] == (
            "switch_chrome_tab",
            {"action": "switch", "target": "YouTube"},
        )
        assert moxa_brain._instant("t", "Next tab") == "ran:switch_chrome_tab"
        assert calls[-1] == ("switch_chrome_tab", {"action": "next"})

        # YouTube search + instant play vs search-only
        assert (
            moxa_brain._instant("t", "Play lofi hip hop on YouTube")
            == "ran:youtube_play"
        )
        assert calls[-1] == (
            "youtube_play",
            {"query": "lofi hip hop", "open_first": True},
        )

        assert (
            moxa_brain._instant("t", "Search YouTube for Python tutorial")
            == "ran:youtube_play"
        )
        assert calls[-1] == (
            "youtube_play",
            {"query": "Python tutorial", "open_first": False},
        )

        assert (
            moxa_brain._instant("t", "Search Next.js tutorial on YouTube and play it")
            == "ran:youtube_play"
        )
        assert calls[-1] == (
            "youtube_play",
            {"query": "Next.js tutorial", "open_first": True},
        )

        # Pick Nth video or by title keywords
        assert (
            moxa_brain._instant("t", "Open the second video")
            == "ran:chrome_click_item"
        )
        assert calls[-1] == (
            "chrome_click_item",
            {"index": 2, "target": "youtube"},
        )

        assert (
            moxa_brain._instant("t", "Open the video about neural networks")
            == "ran:chrome_click_item"
        )
        assert calls[-1] == (
            "chrome_click_item",
            {"query": "neural networks", "target": "youtube"},
        )

        # YouTube background playback controls
        assert moxa_brain._instant("t", "Skip the ad") == "ran:youtube_control"
        assert calls[-1] == ("youtube_control", {"action": "skip_ad"})
        assert moxa_brain._instant("t", "Pause the video") == "ran:youtube_control"
        assert calls[-1] == ("youtube_control", {"action": "pause", "target": ""})
        assert moxa_brain._instant("t", "Next video") == "ran:youtube_control"
        assert calls[-1] == ("youtube_control", {"action": "next"})

        # Read/summarize active Chrome tab via _prefetch
        calls.clear()
        assert (
            moxa_brain._prefetch("c5", "What videos are on YouTube?")
            == "ran:chrome_read_tab"
        )
        assert calls[-1] == ("chrome_read_tab", {"target": "youtube"})

    def test_moxa_brain_wake_and_instant_commands(self) -> None:
        from moxa_persona.server import moxa_brain

        t_reply = moxa_brain._instant("t", "Hey Moxa, what's the time?")
        d_reply = moxa_brain._instant("t", "Moxa, what day is today?")
        assert t_reply and t_reply.startswith("It's")
        assert d_reply and d_reply.startswith("Today is")
        assert moxa_brain._YES.match("yes moxa")
        assert moxa_brain.LOCAL_MODEL

    def test_moxa_desktop_wake_and_mac_mic_helpers(self) -> None:
        from moxa_persona import moxa_desktop

        assert (
            moxa_desktop._WAKE_PREFIX.sub("", "Hey Moxa, what's the weather?").strip()
            == "what's the weather?"
        )
        assert moxa_desktop._WAKE_PREFIX.match("Moxa.")
        assert moxa_desktop._WAKE_PREFIX.match("Hey Moksha, hi")
        assert not moxa_desktop._WAKE_PREFIX.match("Hey Ultron, hi")
        assert not moxa_desktop._WAKE_PREFIX.match("Ultraviolet light")
        assert isinstance(moxa_desktop.list_mics(), list)

    def test_moxa_http_routes_status_and_speak(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from moxa_persona.server.moxa_brain import moxa_router

        monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.setattr(
            moxa_voice,
            "synth_with_meta",
            lambda text, voice=None, offline=False, speed=1.0: (
                np.zeros(2400, dtype=np.float32),
                24000,
                "mlx_tts",
                "Ryan",
            ),
        )
        app = FastAPI()
        app.include_router(moxa_router)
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
        assert body["online"]["edge_voice"] == "en-US-BrianMultilingualNeural"
        assert body["online"]["openrouter_ready"] is False
        assert body["online"]["elevenlabs_ready"] is False
        assert "integrations" in body
        assert "gmail_configured" in body["integrations"]
