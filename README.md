# Moxa — Dual Online & Local Offline AI Voice Assistant

**Moxa** is a personal, **strictly male-voiced**, dual **Online + 100% Local Offline** AI voice assistant engineered by **[Bikash Talukder](https://github.com/bikash-20)** for **macOS (Apple Silicon)** and Windows.

It combines an **Online Cloud Stack** (**OmniRoute** → **Direct OpenRouter**, natural human zero-FX **`en-US-BrianMultilingualNeural`** or optional **ElevenLabs** studio male TTS) with a fast **Local Offline Fallback Stack** (**Ollama `nemotron-3.5-bolt:e4b`** running 100% GPU via native MLX with local tool calling + local vision, **Faster-Whisper `small.en` + Silero Neural VAD**, **Apple Silicon MLX Qwen3-TTS `Ryan`**, and **Kokoro-82M CPU `bm_daniel`**) — all wrapped in a **Dark Chocolate & High-Contrast Warm Cream** WebGL Voice HUD.

> Pure Moxa persona (`moxa_persona`), isolated runtime config (`~/.moxa`), strict male-voice enforcement, real Chrome/YouTube/Social Media automation, voice-driven VS Code coding AGI, live Gmail/Classroom/Calendar/News/Weather integrations, and OWASP-hardened confirmation & secret-redaction guardrails.

---

## What Moxa Can Do Right Now

### 1. Voice-Driven VS Code Coding AGI (`vscode_coder.py`)
Turn spoken ideas into compiled, executed projects directly inside Visual Studio Code — works both **online** and **100% offline**:
- **Workspace & Session Memory**: Defaults to `~/Coding` (or `MOXA_CODE_WORKSPACE`) and remembers your active project folder and file across voice turns.
- **Create Folders & Files by Voice**: Supports `.cpp`, `.py`, `.java`, `.c`, `.js`, `.ts`, `.html`, `.css`, `.rs`, `.go`, `.sql`, and more, with spoken filename normalization (`"binary search dot cpp"` → `binary_search.cpp`, `"quick sort"` Java → `QuickSort.java` with exact `public class QuickSort` matching).
- **AI Code Generation & Editing**: Generates clean, runnable C++17 (macOS-portable headers), Python, Java, and JS/TS code on any topic (DSA, algorithms, graphs, DP, OOP, utilities) and updates existing files on command.
- **Compile & Run Locally**: Compiles and executes `.cpp`/`.c` (`clang++`/`g++`), `.py` (`python3`), `.java` (`javac`/`java`), and `.js` (`node`) safely with an 8-second timeout and speaks the output.
- **Trash-Safe File & Folder Deletion**: Moves deleted files or folders to recoverable **macOS Trash (`~/.Trash`)** only after explicit voice confirmation (*"yes"* / *"delete it"* / *"cancel"*), with strict protection against deleting workspace roots, `~/Moxa`, `~/.moxa`, or dotfiles.

### 2. Real Google Chrome, YouTube & Social Media Control (`pc_control.py`)
Drive your actual logged-in Google Chrome browser hands-free — even while working in another tab or app:
- **Background Listening + Seamless Cross-Tab Auto-Handoff**: Even though Chrome suspends browser `SpeechRecognition` in background tabs, Moxa automatically hands off to the live `MediaStream` with **unthrottled audio-thread adaptive VAD** + **Faster-Whisper + Silero Neural VAD** whenever you switch to YouTube, Facebook, LinkedIn, Instagram, Chrome, or VS Code — say **"Go back to Moxa UI"** anytime to snap back to the HUD.
- **Universal SPA & Social Media Scrolling**: Container-aware JavaScript scroller handles both standard `window` pages (YouTube, Google Search, articles) and modern inner scroll containers (**LinkedIn `<main>` feed**, **Facebook Reels snap containers**, **Instagram feed/Reels/modals**, ChatGPT, DeepSeek), plus **hands-free auto-scrolling** (*"auto scroll down slowly"* / *"stop scrolling"*) and Reel stepping (*"go down"*, *"next reel"*, *"previous reel"*).
- **Chrome Tabs, Search & Link Opening**: Open fresh Chrome tabs, search Google directly in Chrome, switch/list open tabs, scroll results, and open **any link or search result by ordinal or keywords** (*"open the first link"*, *"open the second result"*, *"scroll down and open the first link"*, *"open system design"*).
- **Full YouTube Control**: Search and auto-play the top non-ad video, open any visible video by position (*"open the third video"*) or title, and control playback (*pause, resume, skip ad, next video, mute, fullscreen, forward/rewind 10s*) even from background tabs.
- **Autonomous Moxa Browser (`browser_control.py`)**: Dedicated Playwright browser for reading, clicking, typing, scrolling, and DevTools inspection on web pages.

### 3. Live Personal & Real-Time Integrations (`moxa_brain.py`, `assistant_tools.py`)
- **Google Classroom Updates**: Reads teacher announcements, new assignments, due dates, and class notices directly from Classroom notifications (*"any Google Classroom updates?"*).
- **Gmail (Read-Only + Confirm-Before-Send)**: Summarizes unread and recent inbox messages via IMAP without marking them read; drafts replies and only sends after explicit voice confirmation.
- **Google Calendar**: Checks today's, tomorrow's, or upcoming events via private iCal (`.ics`) and opens pre-filled Google Calendar event drafts.
- **Zero-Key Live Breaking News**: Fetches live headlines from official Google News RSS → BBC World RSS → DuckDuckGo News (plus optional `GNEWS_API_KEY` / `NEWSAPI_KEY`), with clean topic queries (*"latest AI news"*, *"today's headlines"*).
- **Zero-Key Live Weather**: Real-time weather and 2-day forecast via Open-Meteo using `MOXA_HOME_CITY` or automatic IP city detection.
- **Morning Brief**: Combines weather, unread Gmail, Google Classroom updates, today's Calendar, reminders, and top news in one concise spoken briefing.
- **Private Local Screen Vision (`read_screen`)**: Captures your screen and analyzes it locally with multimodal `nemotron-3.5-bolt:e4b` (*"what's on my screen?"*, *"what do you see on my screen?"*) — screenshots never leave your Mac.

### 4. macOS Desktop, Memory, Reminders & HUD Controls
- **Persistent Memory & Reminders**: Remember, recall, or forget personal facts; schedule local reminders that speak automatically when due.
- **System & Media Control**: Launch or confirm-close apps, search/open/move local files, read clipboard (`pbpaste`), control volume/mute/brightness/Spotify/Apple Music, lock/sleep Mac, and check CPU/RAM/disk usage.
- **Dark Chocolate High-Contrast HUD**: Espresso/cocoa glassmorphism (`#120906` / `#24140c`), WCAG AAA warm cream typography (`#fff8f0`), molten caramel WebGL Neural Orb + full-screen Humanoid Sentinel mode, 7 curated accents, live backend/model status polling, and **one-click + voice history clearing** (`N/12` context counter, Trash buttons in Transcript & Activity drawers, or just say *"clear history"* / *"new chat"*).

---

## Online vs. Local Offline Stack Comparison

| Layer | Online Mode (Cloud-First) | Local Offline Fallback (100% Private, Zero Network) |
| :--- | :--- | :--- |
| **LLM Brain** | **OmniRoute** (`http://127.0.0.1:20128`) → **Direct OpenRouter** (`openrouter/free` with full tool calling) | **Local Ollama `nemotron-3.5-bolt:e4b`** (`7.2 GB`, native Apple MLX runner, **100% GPU**, `0.26 s` warm TTFT, **local tool calling + local vision**, 10-min idle RAM unload) |
| **Speech-to-Text (STT)** | Browser WebSpeech API (foreground live captions) with automatic **background-tab handoff** to local Faster-Whisper + Silero VAD | **Faster-Whisper** (`small.en` `int8` CPU) + **Silero Neural VAD** (`vad_filter=True`, noise-floor adaptive audio-thread VAD, Moxa command vocabulary bias) + **Vosk** (`0.22`) backup |
| **Text-to-Speech (Male Only)** | **Optional Tier 1:** **ElevenLabs** (`George`, `Brian`, `Adam`, `Daniel`, `Chris`, `Callum` via `eleven_flash_v2_5`)<br>**Default Free Tier 2:** Clean Zero-FX **Edge Neural Male** (`en-US-BrianMultilingualNeural`, `MOXA_FX=0`, `hi-IN-MadhurNeural` for Hindi) | **Primary:** Apple Silicon **MLX Qwen3-TTS 0.6B CustomVoice 8-bit** (`Ryan` / `Aiden`)<br>**Fallback:** **Kokoro-82M on CPU** (`bm_daniel` / `am_michael`) |
| **Coding & Automation** | Full VS Code AGI + Chrome/YouTube/Social Media + Live Data | Full VS Code AGI (local codegen + compile/run + Trash-safe delete) + Chrome/YouTube/Social Media + 26 local tools |
| **Speaker Verification** | Local WeSpeaker ResNet34 ONNX voiceprint (`~/.moxa/voiceid/`) | Same (runs 100% locally) |
| **Privacy & Safety** | Secret/OTP/API-key redaction before cloud calls; confirmation required for sending email, deleting files/folders, closing apps, power actions | **Zero bytes leave your Mac** — mic, STT, LLM, vision, codegen, and TTS all execute locally |

---

## Architecture

```mermaid
flowchart LR
    Mic["Microphone / HUD / Terminal"] --> STT{"STT Path"}
    STT -->|"Online HUD"| WebSpeech["Browser WebSpeech"]
    STT -->|"Offline / Background / CLI"| LocalSTT["Faster-Whisper small.en (int8)<br/>+ Vosk 0.22 backup"]

    WebSpeech --> Brain{"Moxa Brain<br/>/v1/moxa/reply/stream"}
    LocalSTT --> Brain

    Brain -->|"0.05s Fast Path"| Instant["Instant Router & Live Prefetch<br/>Chrome · YouTube · VS Code · News · Weather · Gmail · Classroom"]
    Brain -->|"Online Cloud"| Cloud["OmniRoute -> Direct OpenRouter<br/>Full Tool Calling"]
    Cloud -->|"Rate-limited / Offline"| Ollama["Local Ollama nemotron-3.5-bolt:e4b<br/>Native MLX · 100% GPU · Tools · Vision"]
    Brain -->|"--offline / Local only"| Ollama

    Instant --> Tools["Action & AGI Modules<br/>pc_control · vscode_coder · assistant_tools · browser_control"]
    Cloud --> Tools
    Ollama --> Tools

    Tools --> Norm["Speech Normalizer"]
    Norm --> TTS{"Strict Male Voice Router<br/>/v1/moxa/speak"}
    TTS -->|"Optional Key"| EL["ElevenLabs Studio Male<br/>George / Brian / Adam"]
    TTS -->|"Free Online Default"| Edge["Zero-FX Edge Neural Male<br/>en-US-BrianMultilingualNeural"]
    Edge -->|"Offline / Fallback"| MLX["Apple Silicon MLX Qwen3-TTS<br/>Ryan / Aiden"]
    MLX -->|"CPU Fallback"| Kokoro["Kokoro-82M (CPU)<br/>bm_daniel / am_michael"]

    Edge --> Audio["Browser WebAudio / 48 kHz Stereo Audio Player"]
    MLX --> Audio
    Kokoro --> Audio
```

---

## Example Voice Commands

| Category | Say Things Like |
| :--- | :--- |
| **VS Code Coding AGI** | *"Open VS Code and create a folder called DSA"* · *"Create a file called binary search dot cpp and write binary search"* · *"Create a Java file called QuickSort and write quick sort"* · *"Write Dijkstra's algorithm in Python"* · *"Update this file to add comments"* · *"Compile and run this code"* · *"Delete file binary search dot cpp"* → *"Yes"* · *"Delete folder DSA"* → *"Delete it"* |
| **Chrome & Links** | *"Open a new tab"* · *"Open a new tab and search system design"* · *"Search machine learning on Chrome"* · *"Scroll down"* · *"Open the first link"* · *"Open the second result"* · *"Scroll down and open the first link"* · *"Switch to the LinkedIn tab"* · *"Go back to Moxa UI"* |
| **YouTube** | *"Play lo-fi beats on YouTube"* · *"Search YouTube for system design"* · *"Open the third video"* · *"Pause the video"* · *"Skip the ad"* · *"Next video"* · *"Fullscreen"* |
| **Social Media Feeds** | *"Open Facebook and scroll down"* · *"Next reel"* · *"Previous reel"* · *"Scroll down LinkedIn"* · *"Open Instagram and scroll down"* · *"Auto scroll down slowly"* · *"Stop scrolling"* |
| **Personal & Live Data** | *"Any Google Classroom updates?"* · *"Check my recent emails"* · *"What's on my calendar today?"* · *"Give me my morning brief"* · *"What's today's news?"* · *"What's the weather?"* · *"What do you see on my screen?"* |
| **Memory, Context & System** | *"Remember I prefer C++17"* · *"Remind me in 20 minutes to stretch"* · *"Set volume to 50%"* · *"Clear history"* / *"New chat"* · *"Switch to humanoid mode"* / *"Back to orb"* |

---

## Strict Male-Voice Policy

Moxa enforces **male voices only** across the CLI, HTTP API, desktop daemon, and HUD settings. Any female speaker ID passed via config, API request, or `/voice set` is rejected or safely mapped back to an approved male voice.

| Engine | Mode | Default Voice | Approved Male Voices |
| :--- | :--- | :--- | :--- |
| **ElevenLabs (Optional)** | Online Studio | `George` | `George`, `Brian`, `Adam`, `Daniel`, `Chris`, `Callum` (`eleven_flash_v2_5`) |
| **Edge Neural TTS (Zero FX)** | Online Free Default | `en-US-BrianMultilingualNeural` | `en-US-BrianMultilingualNeural`, `en-US-AndrewMultilingualNeural`, `en-US-ChristopherNeural`, `en-US-BrianNeural`, `en-US-AndrewNeural`, `en-US-GuyNeural`, `en-US-EricNeural`, `en-GB-RyanNeural`, `en-GB-ThomasNeural`, `hi-IN-MadhurNeural` |
| **MLX Qwen3-TTS** | Offline Primary (Apple Silicon) | `Ryan` | `Ryan`, `Aiden`, `Dylan`, `Eric`, `Uncle_Fu` |
| **Kokoro-82M (CPU)** | Offline Fallback | `bm_daniel` | `bm_daniel`, `am_michael`, `bm_george`, `bm_lewis`, `bm_fable`, `am_adam`, `am_fenrir` |
| **Browser SpeechSynthesis** | HUD Instant Fallback | Auto Male | Filtered strictly to male English system voices (`Daniel`, `Alex`, `Ryan`, `Thomas`, `Christopher`, `Guy`, `George`, `Oliver`, etc.) |

---

## Quick Start (macOS Apple Silicon)

### Prerequisites
- **macOS on Apple Silicon** (M1/M2/M3/M4) with Python **3.12**, [`uv`](https://docs.astral.sh/uv/), **Node.js 22+**, and **Google Chrome**
- [**Ollama**](https://ollama.com/) with `nemotron-3.5-bolt:e4b` (7.2 GB — fast native Apple MLX runner, strong coding + vision):
  ```bash
  ollama pull nemotron-3.5-bolt:e4b
  ```
- **For live Chrome scrolling, YouTube & link clicking**: in Google Chrome enable **View → Developer → Allow JavaScript from Apple Events** (one-time setting).
- **For VS Code Coding AGI**: install VS Code's `code` CLI (`Cmd+Shift+P` → *Shell Command: Install 'code' command in PATH*).

### 1. Clone & Install

```bash
git clone https://github.com/bikash-20/moxa-online-vs-local-voice-assistant.git Moxa
cd Moxa

# Install Python 3.12 environment (MLX, Kokoro, Edge TTS, Faster-Whisper, Vosk, Playwright, Desktop)
uv sync --python 3.12 --extra dev --extra desktop --extra voice --extra voice-mlx --extra ultron-desktop --extra speech-vosk

# Install spaCy English model for Kokoro G2P
uv pip install --python .venv/bin/python https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl

# Build the Moxa HUD web frontend
cd frontend
npm install
npm run build
cd ..
```

### 2. Configure Private Runtime Directory (`~/.moxa`)

Personal keys and preferences live strictly outside git in `~/.moxa/cloud-keys.env` (`chmod 600`):

```bash
mkdir -p ~/.moxa
cp config/moxa.macos.example.toml ~/.moxa/config.toml
cp config/cloud-keys.env.example ~/.moxa/cloud-keys.env
chmod 600 ~/.moxa/cloud-keys.env
```

Key optional settings in `~/.moxa/cloud-keys.env`:
- `OMNIROUTE_LOCAL_FALLBACK=nemotron-3.5-bolt:e4b` & `MOXA_VISION_MODEL=nemotron-3.5-bolt:e4b` & `MOXA_VISION_KEEP=10m` & `MOXA_LOCAL_TOOLS=1`
- `OPENROUTER_API_KEY=...` & `OPENROUTER_MODEL=openrouter/free` *(optional cloud brain)*
- `GMAIL_ADDRESS=...` & `GMAIL_APP_PASSWORD=...` *(enables Gmail + Google Classroom updates)*
- `GOOGLE_CALENDAR_ICS=...` *(enables Google Calendar)*
- `MOXA_HOME_CITY=...` *(default weather city)* · `MOXA_CODE_WORKSPACE=~/Coding` *(VS Code AGI workspace)*
- `ELEVENLABS_API_KEY=...` *(optional studio voice)* · `GNEWS_API_KEY=...` / `NEWSAPI_KEY=...` *(optional; free RSS works out of the box)*

### 3. Launch Moxa

Use the unified macOS launcher (or double-click **`Start Moxa.command`** in Finder):

```bash
# Holographic Voice HUD (Online-first + Local nemotron-3.5-bolt:e4b fallback) at http://127.0.0.1:5173/moxa
./scripts/start-moxa.sh --gui

# Clean restart (stops stale processes first, then starts fresh)
./scripts/start-moxa.sh --gui --restart

# Force 100% Local Offline Mode (Ollama nemotron-3.5-bolt:e4b + Local MLX Ryan male voice)
./scripts/start-moxa.sh --gui --offline

# Interactive Terminal Voice Chat (100% Local Offline)
./scripts/start-moxa.sh --cli --offline

# Always-Listening Background Wake-Word Assistant ("Moxa") + HUD
./scripts/start-moxa.sh --desktop

# Stop running Moxa services / Run diagnostics
./scripts/start-moxa.sh --stop
./scripts/start-moxa.sh --doctor
```

---

## HTTP API Endpoints

Served on `http://127.0.0.1:8000` (with CSRF Origin + localhost Host guards and `/v1/ultron/*` aliases):

- `GET /v1/moxa/status` — Live online (`omniroute_ready`, `openrouter_ready`) vs. local offline (`ollama_ready`, `local_model`, MLX/Kokoro voice status, integrations)
- `POST /v1/moxa/reply` & `POST /v1/moxa/reply/stream` — Dual-mode streaming brain with orb effort/tool status frames
- `POST /v1/moxa/speak` — Strict male-only TTS (`audio/wav`) with `X-Moxa-Voice-Backend` & `X-Moxa-Voice-Id` headers
- `POST /v1/moxa/reset` — Reset pending server-side draft/confirmation state for a fresh chat
- `GET /v1/moxa/actions` & `DELETE /v1/moxa/actions` — Inspect or clear the redacted SQLite tool activity log
- `GET/POST/DELETE /v1/moxa/voice` & `POST /v1/moxa/voice/check` — Local speaker voiceprint enrollment & verification
- `GET /v1/moxa/events`, `GET/POST /v1/moxa/presence`, `POST /v1/moxa/sentinel`, `GET /v1/moxa/apps`

---

## Measured Benchmarks (Apple M4 MacBook Air, 16 GB)

| Component | Configuration | Measured Result |
| :--- | :--- | :--- |
| **Local Brain (Chat + Vision)** | Ollama `nemotron-3.5-bolt:e4b` (`7.2 GB`, native MLX, 100% GPU) | **0.26 s** warm TTFT · **1.06 s** total reply (10-min idle unload) |
| **Local Coding AGI (C++ / Python / Java)** | `nemotron-3.5-bolt:e4b` → `clang++ -std=c++17` / `python3` / `javac` | **7.7–12.5 s** full 70–105 line solutions (compiled & passed) |
| **Offline MLX Male TTS** | `Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit` (`Ryan` / `Aiden`) | Warm RTF **0.54×** · Cold RTF **0.91×** |
| **Offline Kokoro CPU Male TTS** | `Kokoro-82M` CPU (`bm_daniel` / `am_michael`) | RTF **0.90×** (2.1×–3.4× faster & cleaner than MPS) |
| **Online Clean Edge Male TTS** | `en-US-BrianMultilingualNeural` (`MOXA_FX=0`) | ~**1–2 s** round-trip (natural human cadence) |
| **Offline + Background STT** | `Faster-Whisper small.en` (`int8`) + **Silero Neural VAD** | **~1.4 s** noisy-speech transcription, unthrottled cross-tab VAD |
| **Frontend Production Build** | TypeScript + Vite (`frontend/`) | **~412 ms** clean build, 0 errors |

---

## Testing & Verification

```bash
# Run Moxa server, Chrome control, VS Code coding AGI, speech, and fallback suites (105+ tests)
.venv/bin/pytest -q tests/server/test_vscode_coder.py tests/server/test_chrome_voice_controls.py tests/server/test_moxa_reply_events.py tests/speech/test_moxa_voice_and_fallback.py

# Lint core Moxa modules with Ruff
.venv/bin/ruff check src/moxa_persona/server/moxa_brain.py src/moxa_persona/server/pc_control.py src/moxa_persona/server/vscode_coder.py src/moxa_persona/server/assistant_tools.py src/moxa_persona/server/moxa_safety.py

# Verify frontend TypeScript & Vite build
cd frontend && npm run build
```

---

## Author & License

- Built and maintained by **Bikash Talukder** ([@bikash-20](https://github.com/bikash-20))
- Repository: [bikash-20/moxa-online-vs-local-voice-assistant](https://github.com/bikash-20/moxa-online-vs-local-voice-assistant)
- Licensed under the **Apache License 2.0** (see [LICENSE](LICENSE)).
