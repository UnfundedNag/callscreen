#!/usr/bin/env bash
# Convert cached Chatterbox renders of the two greeting lines into WAV files
# Asterisk can Playback() from the dialplan (instant, before AVR engages).
# Lines must exist in config/canned-lines.txt and be prewarmed in
# data/tts-cache (run after the tts service has finished prewarming).
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env 2>/dev/null; set +a
mkdir -p data/sounds

python3 - <<'EOF'
import hashlib, wave, sys, os

owner = os.environ.get("OWNER_NAME", "Alex")
he, him, his = (os.environ.get("OWNER_PRONOUNS", "he/him/his").split("/") + ["", "", ""])[:3]
business = os.environ.get("BUSINESS_NAME") or owner
LINES = {
    "greet-generic": f"Hi, you've reached {owner}'s assistant. Who's calling, and what's this about?",
    "greet-contact": f"Hey! {owner} couldn't pick up. I can pass along a message for {him}. Go ahead.",
    "connecting": f"One moment, I'm connecting you to {owner}.",
    "recorded": "This call is recorded.",
    "greet-business": f"Thanks for calling {business}. {owner} can't pick up right now. Who's calling, and what can we help you with?",
}
voice = os.environ.get("CHATTERBOX_VOICE", "default")
missing = False
for name, text in LINES.items():
    key = hashlib.sha1(f"{voice}|{text}".encode()).hexdigest()
    src = f"data/tts-cache/{key}.pcm"
    if not os.path.exists(src):
        print(f"MISSING cache for {name}: {src} (is the line prewarmed?)")
        missing = True
        continue
    pcm = open(src, "rb").read()
    with wave.open(f"data/sounds/{name}.wav", "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(pcm)
    print(f"data/sounds/{name}.wav ({len(pcm)/16000:.1f}s)")
sys.exit(1 if missing else 0)
EOF
