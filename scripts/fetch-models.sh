#!/usr/bin/env bash
# Download the local STT/TTS models (gitignored): Vosk small-en + Piper voice.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p models/piper

if [ ! -d models/vosk ]; then
  echo "fetching vosk-model-small-en-us-0.15 (~40MB)..."
  curl -fsSL -o /tmp/vosk.zip https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip
  unzip -q /tmp/vosk.zip -d models/
  mv models/vosk-model-small-en-us-0.15 models/vosk
  rm /tmp/vosk.zip
fi

V=models/piper/en_US-lessac-medium.onnx
B=https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/lessac/medium
[ -f "$V" ] || curl -fsSL -o "$V" "$B/en_US-lessac-medium.onnx"
[ -f "$V.json" ] || curl -fsSL -o "$V.json" "$B/en_US-lessac-medium.onnx.json"

echo "models ready:"; du -sh models/*
