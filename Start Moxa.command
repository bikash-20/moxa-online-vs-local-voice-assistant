#!/usr/bin/env bash
# Double-click on macOS Finder to launch Moxa (Online + Local Offline Fallback).
ROOT="$(cd "$(dirname "$0")" && pwd)"
exec "$ROOT/scripts/start-moxa.sh" --gui "$@"
