# Moxa — Online vs. Local Offline AI Voice Assistant

**Moxa** is a personal dual-mode, strictly **male-voiced** AI voice assistant built and engineered by **[Bikash Talukder](https://github.com/bikash-20)** for **macOS (Apple Silicon)** and Windows. It pairs an **Online Cloud Stack** (**OmniRoute** or **Direct OpenRouter**, natural human zero-FX **`en-US-BrianMultilingualNeural`** or optional **ElevenLabs** studio male TTS, live web search, weather, Gmail, Google Calendar, Telegram, and a **Dark Chocolate & High-Contrast Cream** WebGL HUD) with an **automatic 100% Local Offline Fallback Stack** powered by **Ollama (`llama3.2:3b`)**, **Faster-Whisper (`small.en` / `tiny.en`)**, **Vosk (`0.22`)**, **Apple Silicon MLX Qwen3-TTS (`Ryan` / `Aiden`)**, and **Kokoro-82M on CPU (`bm_daniel` / `am_michael`)**.

> Built with isolated runtime state (`~/.moxa`), studio-clean 48 kHz stereo Apple Silicon playback, Dark Chocolate WCAG AAA high-contrast HUD, pure Moxa persona (`moxa_persona`), and strict male-voice enforcement across every mode.

---

## Online vs. Local Offline Stack Comparison

| Layer | Online Mode (Cloud-First) | Local Offline Fallback (100% Private, Zero Network) |
| :--- | :--- | :--- |
| **LLM Brain** | **OmniRoute** (`http://127.0.0.1:20128`) → **Direct OpenRouter** (when `OPENROUTER_API_KEY` is set: `openrouter/free`, Llama 3.3 70B, Gemma 3 27B with live tools) | **Local Ollama** (`http://localhost:11434`, `llama3.2:3b`, streamed token-by-token with clean single-system prompt & zero roleplay leaks) |
| **Speech-to-Text (STT)** | Browser WebSpeech API (live interim captions in HUD) | **Faster-Whisper** (`small.en` `int8` CPU + `tiny.en` wake-word detector) + **Vosk** (`vosk-model-en-us-0.22`) backup |
| **Text-to-Speech (Male Only)** | **Optional Tier 1:** **ElevenLabs** (`ELEVENLABS_API_KEY` — `George`, `Brian`, `Adam`, `Daniel`, `Chris`, `Callum` via `eleven_flash_v2_5`)<br>**Default Free Tier 2:** Clean Zero-FX **Edge Neural Multilingual Male** (`en-US-BrianMultilingualNeural`, `MOXA_FX=0`, `hi-IN-MadhurNeural` for Hindi) | **Primary:** Apple Silicon **MLX Qwen3-TTS 0.6B CustomVoice 8-bit** (`Ryan` / `Aiden`)<br>**Fallback:** **Kokoro-82M on CPU** (`bm_daniel` / `am_michael`) |
| **Visual Interface** | **Dark Chocolate & Caramel WebGL HUD** (`#120906` espresso canvas, `#24140c` cocoa glass, `#fff8f0` warm ivory WCAG AAA text, molten caramel neural orb, 7 curated chocolate/earth accents) | Same HUD — switches seamlessly to Local Offline mode |
| **Audio Playback** | Browser WebAudio / PortAudio | Hardened **48 kHz Stereo `ContinuousAudioPlayer`** (`blocksize=2048`, `350 ms` MacBook Air speaker wake-up cushion, `220 ms` drain settle, polyphase resampling, Markdown speech normalizer) |
| **Speaker Verification** | Local WeSpeaker ResNet34 ONNX voiceprint (`~/.moxa/voiceid/`) | Same (runs 100% locally) |
| **Tools & Actions** | Live Breaking News (Zero-key Google News & BBC RSS + optional `GNEWS_API_KEY` / `NEWSAPI_KEY`), Live Weather (Zero-key Open-Meteo + auto IP city / `MOXA_HOME_CITY`), Web Search (DuckDuckGo), Gmail (read + confirm-before-send), Google Calendar, Telegram, macOS/PC control | Instant local commands (time, date, apps, media/volume, lock, sleep, system status, files, clipboard, local memory & reminders) |
| **Privacy** | Reply text & search queries go to configured free cloud providers | **Zero bytes leave your Mac** — mic, STT, LLM, and TTS all execute locally |

---

## Architecture

```mermaid
flowchart LR
    Mic["Microphone / HUD / Terminal"] --> STT{"STT Path"}
    STT -->|"Online HUD"| WebSpeech["Browser WebSpeech"]
    STT -->|"Offline / Desktop / CLI"| LocalSTT["Faster-Whisper small.en (int8)<br/>+ Vosk 0.22 backup"]

    WebSpeech --> Brain{"Moxa Brain<br/>/v1/moxa/reply/stream"}
    LocalSTT --> Brain

    Brain -->|"Online (OmniRoute / OpenRouter)"| Cloud["OmniRoute -> Direct OpenRouter<br/>+ Live Tools (Weather, Search, Gmail, Cal)"]
    Cloud -->|"Unreachable / Offline mode"| Ollama["Local Ollama<br/>llama3.2:3b (streamed)"]
    Brain -->|"--offline / Local only"| Ollama

    Cloud --> Norm["Markdown Speech Normalizer"]
    Ollama --> Norm

    Norm --> TTS{"Male-Only Voice Router<br/>/v1/moxa/speak"}
    TTS -->|"Optional ElevenLabs Key"| EL["ElevenLabs Studio Male<br/>George / Brian / Adam / Daniel"]
    EL -->|"Not set / Error"| Edge["Clean Zero-FX Edge Neural Male<br/>en-US-BrianMultilingualNeural / hi-IN-MadhurNeural"]
    TTS -->|"Online Free Default"| Edge
    Edge -->|"Offline / Network Error"| MLX["Apple Silicon MLX Qwen3-TTS<br/>Ryan (default) / Aiden"]
    TTS -->|"--offline / Local MLX"| MLX
    MLX -->|"Non-MLX / Fallback"| Kokoro["Kokoro-82M (CPU)<br/>bm_daniel / am_michael"]

    Edge --> Audio["48 kHz Stereo ContinuousAudioPlayer<br/>(zero crackle, zero first-line cutoff)"]
    MLX --> Audio
    Kokoro --> Audio
```

---

## Strict Male-Voice Policy

Moxa enforces **male voices only** across the CLI, HTTP API, desktop daemon, and HUD settings. Any female speaker ID passed via config, API request, or `/voice set` is rejected or safely mapped back to an approved male voice.

| Engine | Mode | Default Voice | Approved Male Voices |
| :--- | :--- | :--- | :--- |
| **ElevenLabs (Optional)** | Online Studio | `George` | `George`, `Brian`, `Adam`, `Daniel`, `Chris`, `Callum` (`eleven_flash_v2_5`) |
| **Edge Neural TTS (Zero FX)** | Online Free Default | `en-US-BrianMultilingualNeural` | `en-US-BrianMultilingualNeural` (default), `en-US-AndrewMultilingualNeural`, `en-US-ChristopherNeural`, `en-US-BrianNeural`, `en-US-AndrewNeural`, `en-US-GuyNeural`, `en-US-EricNeural`, `en-GB-RyanNeural`, `en-GB-ThomasNeural`, `hi-IN-MadhurNeural` |
| **MLX Qwen3-TTS** | Offline Primary (Apple Silicon) | `Ryan` | `Ryan` (deep natural male), `Aiden` (warm American male), `Dylan`, `Eric`, `Uncle_Fu` |
| **Kokoro-82M (CPU)** | Offline Fallback | `bm_daniel` | `bm_daniel`, `am_michael`, `bm_george`, `bm_lewis`, `bm_fable`, `am_adam`, `am_fenrir` |
| **Browser SpeechSynthesis** | HUD Instant Fallback | Auto Male | Filtered strictly to male English system voices (`Daniel`, `Alex`, `Ryan`, `Thomas`, `Christopher`, `Guy`, `George`, `Oliver`, etc.) |

---

## Apple Silicon & macOS Engineering Highlights

- **Zero-Crackle, Zero-Cutoff macOS Audio Pipeline (`src/moxa_persona/speech/voice_io.py`)**:
  - MacBook Air speakers natively run at **48 kHz stereo** and take ~250–350 ms to wake the internal amp after silence.
  - `ContinuousAudioPlayer` resamples 24 kHz TTS output with `scipy.signal.resample_poly`, writes fixed `blocksize=2048` stereo frames, prepends a `350 ms` warm-up silence cushion, and drains for `220 ms` — eliminating both PortAudio GIL crackling and first-line cutoffs.
  - TTY `stdin` is flushed (`termios.tcflush`) after speech playback so stray keypresses never auto-interrupt Moxa in Terminal voice mode.
- **CPU Kokoro Over PyTorch MPS (`src/moxa_persona/speech/kokoro_tts.py`)**:
  - Benchmarked on Apple M4: PyTorch MPS is 2.1×–3.4× slower than CPU for Kokoro-82M and introduces audible vocoder drift. Moxa routes Kokoro `device="auto"` to `cpu` on macOS while reserving Apple Silicon GPU/Metal for native **MLX Qwen3-TTS**.
- **Native macOS Desktop & System Controls**:
  - `ultron_desktop.py`: Core Audio mic discovery (`pick_mic` / `list_mics`), `fcntl.flock` single-instance locking, `~/Library/LaunchAgents/com.moxa.desktop.plist` autostart, `--headless` & `--offline` flags, and automatic discovery of local Faster-Whisper snapshots.
  - `pc_control.py` & `assistant_tools.py`: `/Applications` app launching (`open -a`), `osascript` volume/mute/Spotify/Music controls, `pbpaste` clipboard, `pmset` lock/sleep, `screencapture` local screen vision, and `NSWorkspace` foreground app tracking.
- **Isolated Runtime State (`MOXA_HOME`)**:
  - Moxa stores its config, logs, SQLite memory/reminders, and voiceprint under `~/.moxa/` when launched via `scripts/start-moxa.sh` or `MOXA_HOME=~/.moxa`, keeping any existing `~/.openjarvis/` setup untouched.

---

## Quick Start (macOS)

### Prerequisites
- **macOS on Apple Silicon** (M1/M2/M3/M4) with Python **3.12**, [`uv`](https://docs.astral.sh/uv/), and **Node.js 22+**
- [**Ollama**](https://ollama.com/) installed with `llama3.2:3b` pulled for offline local fallback:
  ```bash
  ollama pull llama3.2:3b
  ```
- *(Optional for Online Cloud LLM & Studio Voice)*: Add `OPENROUTER_API_KEY` (recommended for live cloud reasoning & tool calling) and/or optional `ELEVENLABS_API_KEY` to `~/.moxa/cloud-keys.env`, or run [OmniRoute](https://github.com/cheaper-inference/OmniRoute) on `http://127.0.0.1:20128`. Without any cloud keys, Moxa runs cleanly with local `llama3.2:3b` and free zero-FX `en-US-BrianMultilingualNeural` (falling back to local MLX `Ryan` offline).

### 1. Clone & Install

```bash
git clone https://github.com/bikash-20/moxa-online-vs-local-voice-assistant.git Moxa
cd Moxa

# Install Python 3.12 environment with Apple Silicon MLX, Kokoro, Edge TTS, Faster-Whisper, Vosk, and Desktop extras
uv sync --python 3.12 --extra dev --extra desktop --extra voice --extra voice-mlx --extra ultron-desktop --extra speech-vosk

# Install spaCy English model for Kokoro G2P
uv pip install --python .venv/bin/python https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl

# Build the Moxa HUD web frontend
cd frontend
npm install
npm run build
cd ..
```

### 2. Configure Runtime Directory (`~/.moxa`)

```bash
mkdir -p ~/.moxa
cp config/moxa.macos.example.toml ~/.moxa/config.toml
# Optional: copy cloud-keys template if you want Gmail / Calendar / Telegram online integrations
cp config/cloud-keys.env.example ~/.moxa/cloud-keys.env
```

### 3. Launch Moxa

Use the unified macOS launcher script (or double-click **`Start Moxa.command`** in Finder):

```bash
# 1) Holographic Voice HUD (Online-first with automatic Local Offline Fallback)
#    Opens http://127.0.0.1:5173/moxa
./scripts/start-moxa.sh --gui

# 2) Interactive Terminal Voice Chat (100% Local Offline MLX Male Voice + Faster-Whisper)
./scripts/start-moxa.sh --cli --offline

# 3) Always-Listening Background Wake-Word Assistant ("Hey Moxa...") + HUD
./scripts/start-moxa.sh --desktop

# 4) Force 100% Local Offline Mode in HUD (Ollama llama3.2:3b + Local MLX Ryan male voice)
./scripts/start-moxa.sh --gui --offline

# 5) Run System & Speech Diagnostics
./scripts/start-moxa.sh --doctor
```

---

## Voice Commands & Controls

### Terminal Voice Mode (`./scripts/start-moxa.sh --cli`)
| Command | Action |
| :--- | :--- |
| *(Press Enter)* | Start speaking — adaptive VAD stops automatically on silence |
| `/voice` | Show active male TTS backend, speaker, speed, and online/local mode |
| `/voice list` | List all approved MLX & Kokoro male voices |
| `/voice set Ryan` | Switch to Apple Silicon MLX `Ryan` (deep natural male) |
| `/voice set Aiden` | Switch to Apple Silicon MLX `Aiden` (warm American male) |
| `/voice set bm_daniel` | Switch to Kokoro CPU `bm_daniel` (British male) |
| `/voice set am_michael` | Switch to Kokoro CPU `am_michael` (American male) |
| `/voice speed 1.1` | Adjust speaking speed (`0.5`–`2.0`) |
| `/voice mode local` | Switch voice mode (`auto`, `online`, or `local`) |
| `/quit` | Exit session |

### Moxa HTTP API Endpoints
All routes are served on `http://127.0.0.1:8000` (with backward-compatible `/v1/ultron/*` aliases):

- `GET /v1/moxa/status` — Live online (`omniroute_ready`) vs. local offline (`ollama_ready`, MLX/Kokoro male TTS status) health snapshot
- `POST /v1/moxa/reply` / `POST /v1/moxa/reply/stream` — Dual-mode brain (`{"conversation_id": "voice", "messages": [...], "offline": false, "events": true}`)
- `POST /v1/moxa/speak` — Male-only TTS returning `audio/wav` with `X-Moxa-Voice-Backend` & `X-Moxa-Voice-Id` headers (`{"text": "...", "offline": false, "voice": "Ryan", "speed": 1.0}`)
- `GET/POST/DELETE /v1/moxa/voice` & `POST /v1/moxa/voice/check` — Local speaker voiceprint enrollment & verification
- `GET /v1/moxa/events`, `GET/POST /v1/moxa/presence`, `GET /v1/moxa/actions`, `GET /v1/moxa/apps`

---

## Measured Benchmarks (Apple M4 MacBook Air, 16 GB)

| Component | Configuration | Measured Result |
| :--- | :--- | :--- |
| **Offline MLX Male TTS** | `Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit` (`Ryan` / `Aiden`) | Warm RTF **0.54×** (`2.83 s` for `5.28 s` audio); Cold RTF **0.91×** (`5.75 s` for `6.32 s` audio) |
| **Offline Kokoro CPU Male TTS** | `Kokoro-82M` CPU (`bm_daniel` / `am_michael`) | RTF **0.90×** (`5.25 s` for `5.83 s` audio) |
| **Online Clean Edge Male TTS** | `en-US-BrianMultilingualNeural` (`MOXA_FX=0`, zero distortion) | ~`1–2 s` round-trip (natural human cadence) |
| **Offline STT** | `Faster-Whisper small.en` (`cpu`, `int8`, local snapshot) | **1.43 s** (`3.63 s` audio, 100% exact transcription) |
| **Offline LLM Streaming** | Local Ollama `llama3.2:3b` via `/v1/moxa/reply/stream` | **0.25 s** warm streamed reply (`3.36 s` cold fallback) |
| **Frontend Production Build** | TypeScript + Vite (`frontend/`) | **331 ms** clean build, 0 errors |

---

## Testing & Verification

```bash
# Run speech, male-voice policy, fallback, config-path, and CLI test suites
.venv/bin/pytest tests/speech/ tests/core/test_config_paths.py tests/cli/test_cli.py -q

# Lint all modified modules with Ruff
.venv/bin/ruff check src/moxa_persona/ultron_voice.py src/moxa_persona/ultron_desktop.py src/moxa_persona/speech/ src/moxa_persona/server/ultron_brain.py src/moxa_persona/server/pc_control.py src/moxa_persona/server/assistant_tools.py

# Verify macOS microphone, wake-word, and desktop helpers
MOXA_HOME=~/.moxa .venv/bin/python -m moxa_persona.ultron_desktop --check

# Verify frontend TypeScript & Vite build
cd frontend && npm run build
```

---

## Author & License

- Built and maintained by **Bikash Talukder** ([@bikash-20](https://github.com/bikash-20))
- Repository: [bikash-20/moxa-online-vs-local-voice-assistant](https://github.com/bikash-20/moxa-online-vs-local-voice-assistant)
- Licensed under the **Apache License 2.0** (see [LICENSE](LICENSE)).
