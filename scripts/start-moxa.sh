#!/usr/bin/env bash
# Moxa macOS launcher — dual online (OmniRoute / Direct OpenRouter + Clean Natural Male TTS / ElevenLabs)
# & local offline fallback (Ollama llama3.2:3b + Faster-Whisper small.en + Apple Silicon MLX Ryan / Kokoro CPU bm_daniel).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export MOXA_HOME="${MOXA_HOME:-$HOME/.moxa}"
export OMNIROUTE_LOCAL_FALLBACK="${OMNIROUTE_LOCAL_FALLBACK:-llama3.2:3b}"
export MOXA_VOICE="${MOXA_VOICE:-en-US-BrianMultilingualNeural}"
export MOXA_HINDI_VOICE="${MOXA_HINDI_VOICE:-hi-IN-MadhurNeural}"
export MOXA_FX="${MOXA_FX:-0}"
export MOXA_PITCH="${MOXA_PITCH:-+0Hz}"
export MOXA_RATE="${MOXA_RATE:-+0%}"
export MOXA_LOCAL_VOICE="${MOXA_LOCAL_VOICE:-Ryan}"
export MOXA_FALLBACK_VOICE="${MOXA_FALLBACK_VOICE:-bm_daniel}"
export UV_NO_SYNC=1

# Load optional cloud keys if present (never echoed)
if [[ -f "$MOXA_HOME/cloud-keys.env" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$MOXA_HOME/cloud-keys.env"
  set +a
fi

MODE="gui"
OFFLINE=0
EXTRA_ARGS=()

for arg in "$@"; do
  case "$arg" in
    --cli) MODE="cli" ;;
    --gui) MODE="gui" ;;
    --desktop) MODE="desktop" ;;
    --serve) MODE="serve" ;;
    --doctor) MODE="doctor" ;;
    --offline) OFFLINE=1 ;;
    --online) export MOXA_VOICE_MODE="auto"; export MOXA_BRAIN_MODE="auto" ;;
    -h|--help)
      cat <<'EOF'
Usage: scripts/start-moxa.sh [--gui | --cli | --desktop | --serve | --doctor] [--offline | --online]

Modes:
  --gui       Start Moxa API + HUD web interface at http://127.0.0.1:5173/moxa (default)
  --cli       Start interactive voice chat in Terminal (local MLX male voice + Faster-Whisper)
  --desktop   Start always-listening background wake-word assistant ("Moxa") + HUD
  --serve     Start the Moxa API server only
  --doctor    Run Moxa environment and speech health diagnostics

Flags:
  --offline   Force 100% local offline mode (Ollama llama3.2:3b + local MLX/Kokoro male voice)
  --online    Use Online-first with automatic local offline fallback (default)
EOF
      exit 0
      ;;
    *) EXTRA_ARGS+=("$arg") ;;
  esac
done

if [[ "$OFFLINE" -eq 1 ]]; then
  export MOXA_VOICE_MODE="local"
  export MOXA_BRAIN_MODE="local"
fi

# Bootstrap ~/.moxa/config.toml on first run
if [[ ! -f "$MOXA_HOME/config.toml" ]]; then
  mkdir -p "$MOXA_HOME"
  cp "$ROOT/config/moxa.macos.example.toml" "$MOXA_HOME/config.toml"
  echo "Initialized $MOXA_HOME/config.toml"
fi

MOXA_BIN="$ROOT/.venv/bin/moxa"
PY_BIN="$ROOT/.venv/bin/python"
if [[ ! -x "$MOXA_BIN" ]]; then
  echo "Error: $MOXA_BIN not found. Run: uv sync --python 3.12 --extra dev --extra desktop --extra voice --extra voice-mlx --extra ultron-desktop --extra speech-vosk" >&2
  exit 1
fi

case "$MODE" in
  cli)
    exec "$MOXA_BIN" chat --voice --skip-runtime-panel ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  gui)
    exec "$MOXA_BIN" gui ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  desktop)
    DESKTOP_ARGS=(--headless --open)
    if [[ "$OFFLINE" -eq 1 ]]; then
      DESKTOP_ARGS+=(--offline)
    fi
    exec "$PY_BIN" -m moxa_persona.ultron_desktop "${DESKTOP_ARGS[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  serve)
    exec "$MOXA_BIN" serve ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  doctor)
    exec "$MOXA_BIN" doctor ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
esac
