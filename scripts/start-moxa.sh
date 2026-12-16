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

# Load optional cloud keys safely (handles spaces in values like Gmail App Passwords; never echoed)
if [[ -f "$MOXA_HOME/cloud-keys.env" ]]; then
  while IFS= read -r _moxa_line || [[ -n "$_moxa_line" ]]; do
    _moxa_line="${_moxa_line%$'\r'}"
    [[ -z "$_moxa_line" || "$_moxa_line" =~ ^[[:space:]]*# ]] && continue
    if [[ "$_moxa_line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      _moxa_k="${BASH_REMATCH[1]}"
      _moxa_v="${BASH_REMATCH[2]}"
      _moxa_v="${_moxa_v#\"}" ; _moxa_v="${_moxa_v%\"}"
      _moxa_v="${_moxa_v#\'}" ; _moxa_v="${_moxa_v%\'}"
      export "$_moxa_k=$_moxa_v"
    fi
  done < "$MOXA_HOME/cloud-keys.env"
fi

MODE="gui"
OFFLINE=0
RESTART=0
STOP_ONLY=0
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
    --restart) RESTART=1 ;;
    --stop) STOP_ONLY=1 ;;
    -h|--help)
      cat <<'EOF'
Usage: scripts/start-moxa.sh [--gui | --cli | --desktop | --serve | --doctor] [--offline | --online] [--restart | --stop]

Modes:
  --gui       Start Moxa API + HUD web interface at http://127.0.0.1:5173/moxa (default)
  --cli       Start interactive voice chat in Terminal (local MLX male voice + Faster-Whisper)
  --desktop   Start always-listening background wake-word assistant ("Moxa") + HUD
  --serve     Start the Moxa API server only
  --doctor    Run Moxa environment and speech health diagnostics

Flags:
  --offline   Force 100% local offline mode (Ollama llama3.2:3b + local MLX/Kokoro male voice)
  --online    Use Online-first with automatic local offline fallback (default)
  --restart   Stop any running Moxa backend/frontend processes first, then launch cleanly
  --stop      Stop any running Moxa backend/frontend processes and exit
EOF
      exit 0
      ;;
    *) EXTRA_ARGS+=("$arg") ;;
  esac
done

stop_moxa_processes() {
  local force_all="${1:-0}"
  # Stop stale legacy `ultron.cli serve` processes automatically, and stop current
  # `moxa_persona.cli serve` + Moxa Vite dev servers when restarting or stopping.
  local pids=""
  if [[ "$force_all" -eq 1 ]]; then
    pids="$(pgrep -f "$ROOT/.venv/bin/python.*(ultron|moxa_persona)\.cli serve|$ROOT/frontend/node_modules/.bin/vite" 2>/dev/null || true)"
  else
    pids="$(pgrep -f "$ROOT/.venv/bin/python.*ultron\.cli serve|$ROOT/frontend/node_modules/.bin/vite" 2>/dev/null || true)"
  fi
  if [[ -n "$pids" ]]; then
    echo "Stopping previous Moxa process(es): $pids"
    # shellcheck disable=SC2086
    kill $pids 2>/dev/null || true
    sleep 1
    # shellcheck disable=SC2086
    kill -9 $pids 2>/dev/null || true
  fi
  if [[ "$force_all" -eq 1 ]]; then
    rm -f "$MOXA_HOME/frontend.json" "$MOXA_HOME/server.json" "$MOXA_HOME/server.pid" 2>/dev/null || true
  fi
}

if [[ "$STOP_ONLY" -eq 1 ]]; then
  stop_moxa_processes 1
  echo "Moxa stopped."
  exit 0
fi

if [[ "$MODE" == "gui" || "$MODE" == "serve" ]]; then
  stop_moxa_processes "$RESTART"
fi

ensure_ollama_running() {
  local ollama_url="${OLLAMA_HOST:-http://127.0.0.1:11434}"
  ollama_url="${ollama_url%/}"
  if curl -fsS --max-time 1 "$ollama_url/api/tags" >/dev/null 2>&1; then
    return 0
  fi
  if [[ "$ollama_url" == *"127.0.0.1"* || "$ollama_url" == *"localhost"* ]]; then
    if [[ -d "/Applications/Ollama.app" ]]; then
      echo "Ollama isn't running — starting Ollama in background..."
      open -g -a Ollama 2>/dev/null || true
    elif command -v ollama >/dev/null 2>&1; then
      echo "Ollama isn't running — starting 'ollama serve' in background..."
      nohup ollama serve >/dev/null 2>&1 &
    else
      return 0
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
      if curl -fsS --max-time 1 "$ollama_url/api/tags" >/dev/null 2>&1; then
        echo "Ollama is ready."
        return 0
      fi
      sleep 0.5
    done
  fi
}

if [[ "$MODE" != "doctor" ]]; then
  ensure_ollama_running
fi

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
    exec "$PY_BIN" -m moxa_persona.moxa_desktop "${DESKTOP_ARGS[@]}" ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  serve)
    exec "$MOXA_BIN" serve ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
  doctor)
    exec "$MOXA_BIN" doctor ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
    ;;
esac
