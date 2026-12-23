"""AVR TTS connector: Chatterbox (GPU box, streaming) with Piper fallback.

Contract (mirrors avr-tts-kokoro): POST /text-to-speech-stream {text} ->
raw LINEAR16 8kHz mono LE in 320-byte (20ms) chunks.

Ladder per request:
  1. cache hit (fixed lines: greeting, connect, message-mode...) -> instant
  2. Chatterbox-Turbo over a private network, Wyoming protocol (true streaming,
     ~1.1s to first audio on the 3090) -> resample 22050->8k on the fly
  3. any failure/deadline miss -> local Piper (~0.2s, robotic but reliable)

Only Chatterbox renders are cached (a Piper fallback must not poison the
cache with the wrong voice). Cache persists on disk across restarts.
"""

import asyncio
import audioop  # deprecated in 3.12, removed in 3.13 -- image pins 3.11
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from piper import PiperVoice
from pydantic import BaseModel

VOICE_PATH = os.environ.get("PIPER_VOICE", "/models/en_US-lessac-medium.onnx")
CB_HOST = os.environ.get("CHATTERBOX_HOST", "")
CB_PORT = int(os.environ.get("CHATTERBOX_PORT", "10200"))
CB_VOICE = os.environ.get("CHATTERBOX_VOICE", "default")
CB_FIRST_CHUNK_DEADLINE = float(os.environ.get("CB_DEADLINE", "3.0"))
CB_GAIN = float(os.environ.get("CB_GAIN", "2.5"))  # chatterbox is ~12dB quieter than piper
CACHE_DIR = os.environ.get("TTS_CACHE_DIR", "/cache")
CANNED_FILE = os.environ.get("CANNED_FILE", "/config/canned-lines.txt")
_OWNER = os.environ.get("OWNER_NAME", "Alex")
_PRON = (os.environ.get("OWNER_PRONOUNS", "he/him/his").split("/") + ["", "", ""])[:3]


def personalize(text):
    """Fill {owner} {he} {him} {his} {business} the same way the screener does."""
    for k, v in (("{owner}", _OWNER), ("{he}", _PRON[0]), ("{him}", _PRON[1]),
                 ("{his}", _PRON[2]),
                 ("{business}", os.environ.get("BUSINESS_NAME") or _OWNER)):
        text = text.replace(k, v)
    return text
CHUNK = 320  # 20ms of 8kHz 16-bit mono

piper_voice = PiperVoice.load(VOICE_PATH)
PIPER_RATE = piper_voice.config.sample_rate

@asynccontextmanager
async def lifespan(_app):
    # Replaces @app.on_event("startup"), which starlette 1.0 dropped (2026-10-07).
    await prewarm()
    yield


app = FastAPI(lifespan=lifespan)
os.makedirs(CACHE_DIR, exist_ok=True)


def cache_path(text):
    key = hashlib.sha1(f"{CB_VOICE}|{text}".encode()).hexdigest()
    return os.path.join(CACHE_DIR, key + ".pcm")


# ------------------------------------------------------------- wyoming client

async def wyoming_synthesize(text):
    """Yield raw PCM chunks (chatterbox native rate) as they generate."""
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(CB_HOST, CB_PORT), timeout=1.5
    )
    try:
        data = json.dumps(
            {"text": text, "voice": {"name": CB_VOICE}}
        ).encode()
        hdr = json.dumps(
            {"type": "synthesize", "version": "1.0", "data_length": len(data)}
        ).encode()
        writer.write(hdr + b"\n" + data)
        await writer.drain()

        rate = 22050
        deadline = CB_FIRST_CHUNK_DEADLINE
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=deadline)
            if not line:
                return
            head = json.loads(line)
            dlen = head.get("data_length") or 0
            plen = head.get("payload_length") or 0
            edata = json.loads(await reader.readexactly(dlen)) if dlen \
                else head.get("data") or {}
            payload = await reader.readexactly(plen) if plen else b""
            etype = head["type"]
            if etype == "audio-start":
                rate = edata.get("rate", rate)
                yield ("rate", rate)
            elif etype == "audio-chunk":
                deadline = 5.0  # mid-stream stalls get a looser leash
                yield ("pcm", payload)
            elif etype in ("audio-stop", "error"):
                if etype == "error":
                    raise RuntimeError(f"chatterbox error: {edata}")
                return
    finally:
        writer.close()


async def chatterbox_8k(text):
    """Chatterbox -> resampled 8kHz PCM chunks. Raises on any failure."""
    state = None
    rate = 22050
    async for kind, val in wyoming_synthesize(text):
        if kind == "rate":
            rate = val
            continue
        usable = len(val) - (len(val) % 2)
        out, state = audioop.ratecv(val[:usable], 2, 1, rate, 8000, state)
        if out:
            yield audioop.mul(out, 2, CB_GAIN) if CB_GAIN != 1.0 else out


PHRASE_WORDS = 9   # Chatterbox renders a whole input before sending any audio
                   # (~0.17 s per word), so long lines miss the first-chunk
                   # deadline and fall back to Piper. Short phrases keep the
                   # first audio near 1.5 s and render faster than they play.


def split_phrases(text):
    """Sentences, then clauses, merged back up to ~PHRASE_WORDS words."""
    parts = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        parts += [c for c in re.split(r"(?<=[,;:])\s+", sentence) if c]
    phrases, cur = [], []
    for part in parts:
        words = part.split()
        while len(words) > PHRASE_WORDS + 3:          # very long clause: cut it
            if cur:
                phrases.append(" ".join(cur)); cur = []
            phrases.append(" ".join(words[:PHRASE_WORDS])); words = words[PHRASE_WORDS:]
        if cur and len(cur) + len(words) > PHRASE_WORDS:
            phrases.append(" ".join(cur)); cur = []
        cur += words
    if cur:
        phrases.append(" ".join(cur))
    return phrases or [text]


async def chatterbox_phrases_8k(phrases):
    """chatterbox_8k over each phrase in turn. Raises on any failure; the
    caller knows how many phrases finished from the ("done", n) markers."""
    for i, phrase in enumerate(phrases):
        async for out in chatterbox_8k(phrase):
            yield out
        yield ("done", i + 1)


def piper_8k(text):
    state = None
    for raw in piper_voice.synthesize_stream_raw(text):
        usable = len(raw) - (len(raw) % 2)
        out, state = audioop.ratecv(raw[:usable], 2, 1, PIPER_RATE, 8000, state)
        if out:
            yield out


# ------------------------------------------------------------------ endpoints

class TTSRequest(BaseModel):
    text: str = ""


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "chatterbox": bool(CB_HOST),
        "piper_fallback": VOICE_PATH,
        "cached_lines": len(os.listdir(CACHE_DIR)),
    }


@app.post("/text-to-speech-stream")
async def text_to_speech_stream(req: TTSRequest):
    text = req.text.strip()
    if not text:
        # The screener answers background chatter with a blank reply (2026-10-07).
        # Return 100 ms of silence rather than an error so the call carries on.
        async def silence():
            yield b"\x00" * 1600
        return StreamingResponse(silence(), media_type="audio/l16",
                                 headers={"Cache-Control": "no-cache", "X-TTS-Engine": "silence"})

    def respond(gen, engine):
        # X-TTS-Engine lets callers (the screener's greeting renderer) refuse
        # to permanently cache a piper-voiced fallback as a greeting file
        return StreamingResponse(
            gen,
            media_type="audio/l16",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                     "X-TTS-Engine": engine},
        )

    # 1. cache
    cpath = cache_path(text)
    if os.path.exists(cpath):
        with open(cpath, "rb") as fh:
            pcm = fh.read()

        def from_cache():
            for i in range(0, len(pcm), CHUNK):
                yield pcm[i:i + CHUNK]
        return respond(from_cache(), "chatterbox")

    # 2. chatterbox streaming - probe the FIRST chunk before committing to
    # this engine, so a connect failure/deadline miss can still fall back
    if CB_HOST:
        phrases = split_phrases(text)
        agen = chatterbox_phrases_8k(phrases)
        try:
            first = await agen.__anext__()
            while isinstance(first, tuple):   # a phrase that produced no audio
                first = await agen.__anext__()
        except StopAsyncIteration:
            first = None
        except Exception as exc:
            print(f"[tts] chatterbox failed ({exc!r}), falling back to piper",
                  flush=True)
            first = ...  # sentinel: go to piper
        if first is not ...:
            async def cb_stream():
                outbuf = rendered = b""
                finished = 0
                try:
                    if first:
                        rendered = outbuf = first
                    async for out in agen:
                        if isinstance(out, tuple):
                            finished = out[1]
                            continue
                        rendered += out
                        outbuf += out
                        while len(outbuf) >= CHUNK:
                            yield outbuf[:CHUNK]
                            outbuf = outbuf[CHUNK:]
                    if outbuf:
                        yield outbuf
                    tmp = cpath + ".tmp"
                    with open(tmp, "wb") as fh:
                        fh.write(rendered)
                    os.replace(tmp, cpath)
                except Exception as exc:
                    # Mid-answer failure: finish the remaining phrases in Piper
                    # (never cached) rather than cutting the answer off.
                    rest = " ".join(phrases[finished:])   # the phrase that failed, onward
                    print(f"[tts] chatterbox failed after {finished}/{len(phrases)} phrases "
                          f"({exc!r}); piper for the rest", flush=True)
                    if outbuf:
                        yield outbuf
                    for out in piper_8k(rest) if rest else ():
                        yield out
            print(f"[tts] chatterbox: {len(phrases)} phrase(s), {len(text.split())} words", flush=True)
            return respond(cb_stream(), "chatterbox")

    # 3. piper fallback (never cached - wrong voice must not poison caches)
    def piper_stream():
        outbuf = b""
        for out in piper_8k(text):
            outbuf += out
            while len(outbuf) >= CHUNK:
                yield outbuf[:CHUNK]
                outbuf = outbuf[CHUNK:]
        if outbuf:
            yield outbuf
    return respond(piper_stream(), "piper")


async def prewarm():
    """Render the canned lines through chatterbox into the cache, retrying
    in the background until the GPU box answers."""
    try:
        with open(CANNED_FILE) as fh:
            lines = [personalize(l.strip()) for l in fh if l.strip() and not l.startswith("#")]
    except OSError:
        lines = []

    async def warm():
        remaining = [l for l in lines if not os.path.exists(cache_path(l))]
        while remaining and CB_HOST:
            for text in list(remaining):
                try:
                    pcm = b""
                    async for out in chatterbox_8k(text):
                        pcm += out
                    tmp = cache_path(text) + ".tmp"
                    with open(tmp, "wb") as fh:
                        fh.write(pcm)
                    os.replace(tmp, cache_path(text))
                    remaining.remove(text)
                    print(f"[tts] prewarmed: {text[:50]}", flush=True)
                except Exception as exc:
                    print(f"[tts] prewarm failed ({exc!r}); retrying in 60s",
                          flush=True)
                    break
            else:
                break
            await asyncio.sleep(60)

    asyncio.get_event_loop().create_task(warm())
