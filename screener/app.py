"""Call screener - the decision brain between AVR and the LLM.

Sits at AVR's LLM seam (POST /prompt-stream), so it sees every transcript
turn and chooses every response. Two modes per call:

- llm:      a local model (e.g. qwen) via the Ollama native API, structured JSON
            {say, action} per turn. Probed at call start, 2s timeout.
- scripted: terse state machine, fully local. Used when the LLM is
            unreachable at call start or fails mid-call (for the remainder
            of that call only).

Actions: continue | take_message | hangup_spam | transfer (AMI Redirect
into the dialplan, which rings your softphone).

Spam rule (hard): once a call is classified spam, no ntfy push of any kind,
including retroactively suppressing the summary. Log only.

Other endpoints: /call-start (dialplan CURL hook: caller id + channel ids),
/avr-webhook (AVR core lifecycle events), /health.
"""

import asyncio
import difflib
import hashlib
import json
import os
import random
import re
import secrets
import time
import wave
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
import ipaddress

# 2026-11-06 audit: the same uvicorn is published on 127.0.0.1 (dialplan hook) and on the
# WireGuard address (ntfy operator buttons). Only /call/{uuid}/action is meant for WG peers;
# the dialplan/avr-core/cron routes must only accept the docker bridge + loopback.
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_INTERNAL_NETS = [ipaddress.ip_network(n) for n in
                  os.environ.get("INTERNAL_NETS", "127.0.0.0/8,10.213.99.0/24").split(",")]


def _internal_only(request):
    """None if the caller is on an internal network, else a 403 response."""
    host = (request.client.host if request.client else "") or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is None or not any(ip in n for n in _INTERNAL_NETS):
        print(f"[auth] refused {request.url.path} from {host}", flush=True)
        return PlainTextResponse("forbidden", status_code=403)
    return None


def _clean_channel(v):
    """AMI is a line protocol: never let CR/LF from a form field reach the socket."""
    return re.sub(r"[\r\n\x00]", "", v)[:200] if v else v
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

import contacts

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("LLM_MODEL", "qwen3.5:9b")
NTFY = os.environ.get("NTFY_TOPIC_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")
ARI_URL = os.environ.get("ARI_URL", "")  # e.g. http://10.213.99.1:8088
ARI_USER = os.environ.get("ARI_USER", "screener")
ARI_PASS = os.environ.get("ARI_SECRET", "")
AMI_HOST = os.environ.get("AMI_HOST", "10.213.99.1")
AMI_PORT = int(os.environ.get("AMI_PORT", "5038"))
AMI_USERNAME = os.environ.get("AMI_USER", "avr")
AMI_PASS = os.environ.get("AMI_SECRET", "")
CALLS_DIR = os.environ.get("CALLS_DIR", "/data/calls")
PROMPT_FILE = os.environ.get("PROMPT_FILE", "/config/screening-prompt.txt")
ALLOWLIST_FILE = os.environ.get("ALLOWLIST_FILE", "/config/allowlist.txt")
MAX_TURNS = int(os.environ.get("MAX_TURNS", "6"))
IDLE_FINALIZE_SECS = 600
# Public HTTPS base for the Take call / Hang up buttons, as reached from your phone
OPERATOR_BASE = os.environ.get("OPERATOR_BASE", "")
# Call log (calllog.py behind an SSO proxy): summary pushes link to the call's page
CALLLOG_BASE = os.environ.get("CALLLOG_BASE", "")
TTS_URL = os.environ.get("TTS_URL", "http://tts:6011/text-to-speech-stream")
SOUNDS_DIR = os.environ.get("SOUNDS_DIR", "/data/sounds")
GREETINGS_FILE = os.environ.get("GREETINGS_FILE", "/config/greetings.json")
# Who this screener works for. Used in every prompt and spoken line, and in
# config files as {owner}, {he}, {him}, {his} and {business}.
OWNER = os.environ.get("OWNER_NAME", "Alex")
HE, HIM, HIS = (os.environ.get("OWNER_PRONOUNS", "he/him/his").split("/") + ["", "", ""])[:3]
BUSINESS_NAME = os.environ.get("BUSINESS_NAME", "")
BUSINESS_DESCRIPTION = os.environ.get("BUSINESS_DESCRIPTION", "a small consultancy")


def personalize(text):
    """Fill {owner} {he} {him} {his} {business} in text from config files."""
    for k, v in (("{owner}", OWNER), ("{he}", HE), ("{him}", HIM),
                 ("{his}", HIS), ("{business}", BUSINESS_NAME or OWNER)):
        text = text.replace(k, v)
    return text


LOCAL_TZ = ZoneInfo(os.environ.get("LOCAL_TZ", "America/New_York"))
# Batch transcription of the caller-only recording at call end (2026-10-09):
# the live ASR loses whatever the caller says right before hanging up (the
# stream-end utterance is transcribed after AVR has closed the call), which
# is exactly how people leave voicemail-style messages.
WHISPER_HOST = os.environ.get("WHISPER_HOST", "")  # empty = no batch transcription
WHISPER_PORT = int(os.environ.get("WHISPER_PORT", "10300"))
# Whisper invents these from line noise or silence.
HALLUCINATIONS = re.compile(
    r"^(thank you|thanks( for watching)?|you|bye|okay|so|uh|um|next speaker"
    r"|please subscribe)[.!]*$|^[.\s]*$",
    re.I,
)

GREETING = f"Hi, you've reached {OWNER}'s assistant. Who's calling, and what's this about?"
GREETING_CONTACT = (f"Hey! {OWNER} couldn't pick up. I can pass along a message "
                    f"for {HIM}. Go ahead.")
GREETING_BUSINESS = (f"Thanks for calling {BUSINESS_NAME or OWNER}. {OWNER} can't pick "
                     f"up right now. Who's calling, and what can we help you with?")
DID_BUSINESS = os.environ.get("DID_BUSINESS", "")

BUSINESS_CONTEXT = f"""
LINE CONTEXT: This call came in on the BUSINESS line of {BUSINESS_NAME or OWNER},
{OWNER}'s business ({BUSINESS_DESCRIPTION}). You are the company's
assistant, professional and warm. This line receives heavy telemarketer and
robocall spam (SEO, web design, business listings, loans, insurance, lead
generation): decline those and use hangup_spam in the SAME turn, firmly and
politely. For genuine callers (prospective or existing clients): collect their name, organization, and what they need, then
take_message. Never discuss pricing or make commitments. Only an existing
client with an urgent production issue warrants transfer.
"""

LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "action": {
            "type": "string",
            "enum": ["continue", "take_message", "hangup_spam", "transfer"],
        },
    },
    "required": ["say", "action"],
}

SPAM_WORDS = re.compile(
    r"warrant(y|ies)|\birs\b|internal revenue|social security|solar|final notice"
    r"|auto insurance|medicare|student loan|debt (relief|consolidat)"
    r"|free (cruise|vacation)|google (listing|business)|seo services"
    r"|extended vehicle|lower your (rate|interest)|crypto opportunity",
    re.I,
)

LINE_MESSAGE_MODE = (
    f"{OWNER} can't take this call right now. Please leave a message after this "
    f"and {HE}'ll get the transcript right away."
)
LINE_WANTED_UNAVAILABLE = (
    f"{OWNER} isn't available to connect right now, but {HE}'ll see this "
    "immediately. Please leave a short message."
)
LINE_SPAM_GOODBYE = "No thank you. Please remove this number from your list. Goodbye."
LINE_WRAP_UP = "Got it, I'll pass that along right away. Goodbye."
LINE_CONNECTING = "One moment while I connect you."
@asynccontextmanager
async def lifespan(_app):
    # Replaces @app.on_event("startup"), which starlette 1.0 dropped (2026-10-07).
    await start_contacts_sync()
    await start_sweeper()
    yield


app = FastAPI(lifespan=lifespan)
CALLS: dict = {}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_call(uuid):
    return {
        "uuid": uuid,
        "caller": "unknown",
        "caller_name": "",
        "line": "personal",    # personal | business (by dialed DID)
        "contact_name": None,  # display name when caller ID matches a contact
        "contact": None,       # full contact dict (first/last/title/groups)
        "greeting_text": None, # what the dialplan greeting actually said
        "channel": None,       # PJSIP/trunk-XXXXXXXX (AMI name)
        "channel_id": None,    # uniqueid (ARI id)
        "started": now_iso(),
        "last_activity": time.time(),
        "turns": [],           # {role: caller|assistant, text, t}
        "mode": "llm",
        "classification": "screening",
        "spam": False,
        "allowlisted": False,
        "message_mode": False,
        "announced": False,    # a high-prio push already went out (transfer/allowlist)
        "transferring": False, # exactly-once guard: operator take vs bot transfer
        "token": secrets.token_urlsafe(16),  # per-call operator action auth
        "wrap_next": False,    # next reply ends the call
        "degradations": [],
        "done": False,
    }


def read_allowlist():
    try:
        with open(ALLOWLIST_FILE) as f:
            return {
                re.sub(r"\D", "", ln)[-10:]
                for ln in f
                if ln.strip() and not ln.startswith("#")
            }
    except OSError:
        return set()


PRIORITY_NUM = {"low": 2, "default": 3, "high": 4}


async def ntfy_push(title, body, priority="default", tags="", actions=None,
                    click=None, sequence=None):
    if not NTFY:
        return
    parts = urlsplit(NTFY)
    payload = {
        "topic": parts.path.lstrip("/"),
        "title": title,
        "message": body,
        "priority": PRIORITY_NUM.get(priority, 3),
        "tags": [t for t in tags.split(",") if t],
    }
    if actions:
        payload["actions"] = actions
    if click:
        payload["click"] = click
    if sequence:
        payload["sequence_id"] = sequence  # same id = update that notification in place
    headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.post(f"{parts.scheme}://{parts.netloc}", json=payload,
                             headers=headers)
        # One line per push so Loki shows what went out (2026-10-12).
        print(f"[ntfy] push topic={payload['topic']} prio={payload['priority']} "
              f"buttons={len(actions or [])} status={r.status_code} title={title!r}",
              flush=True)
    except Exception as exc:
        print(f"[ntfy] push failed title={title!r}: {exc}", flush=True)


def operator_actions(call):
    """Take/Hangup buttons for a live screening push. The ntfy app fires
    these as HTTP POSTs directly from the notification, to OPERATOR_BASE
    (public via nginx, which passes only this exact path)."""
    if not OPERATOR_BASE or call["done"]:
        return None
    base = f"{OPERATOR_BASE}/call/{call['uuid']}/action?token={call['token']}"
    return [
        {"action": "http", "label": "Take call", "method": "POST",
         "url": f"{base}&action=take", "clear": True},
        {"action": "http", "label": "Hang up", "method": "POST",
         "url": f"{base}&action=hangup", "clear": True},
    ]


def caller_label(call):
    prefix = "[Biz] " if call["line"] == "business" else ""
    if call["contact_name"]:
        return f"{prefix}{call['contact_name']} ({call['caller']})"
    return prefix + call["caller"]


async def live_push(call):
    """Live transcript push, once per exchange. Never for spam calls.
    The first one is loud and stays put with its buttons; later ones are quiet
    and all update a single "so far" notification."""
    if call["spam"] or call["transferring"] or call["done"]:
        return
    first = not call.get("live_pushed")
    call["live_pushed"] = True
    turns = call["turns"][-2:] if first else call["turns"]
    body = "\n".join(f"{'Caller' if t['role'] == 'caller' else 'Bot'}: {t['text']}"
                     for t in turns)
    loud = "default" if is_automated(call) else "high"
    await ntfy_push(
        f"Live: {caller_label(call)}" if first else f"So far: {caller_label(call)}",
        body[-3000:],
        priority=loud if first else "low",
        tags="speech_balloon",
        actions=operator_actions(call),
        sequence=None if first else f"live-{call['uuid']}",
    )


async def ari_hangup(call):
    if not (ARI_URL and call["channel_id"]):
        print(f"[ari] no channel id for {call['uuid']}, cannot hang up", flush=True)
        return
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.delete(
                f"{ARI_URL}/ari/channels/{call['channel_id']}",
                auth=(ARI_USER, ARI_PASS),
            )
            print(f"[ari] hangup {call['uuid']} -> {r.status_code}", flush=True)
    except Exception as exc:
        print(f"[ari] hangup failed for {call['uuid']}: {exc}", flush=True)


async def ami_redirect(call, context="to-owner", exten="s"):
    """Yank the caller's channel out of the AVR conversation into the
    dialplan (AMI Redirect - same mechanism avr-ami uses). ARI cannot do
    this for non-Stasis channels; AMI can."""
    if not call["channel"]:
        print(f"[ami] no channel name for {call['uuid']}, cannot redirect", flush=True)
        return False
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(AMI_HOST, AMI_PORT), timeout=3
        )
        await reader.readline()  # banner
        writer.write(
            f"Action: Login\r\nUsername: {AMI_USERNAME}\r\n"
            f"Secret: {AMI_PASS}\r\n\r\n"
            f"Action: Redirect\r\nChannel: {call['channel']}\r\n"
            f"Context: {context}\r\nExten: {exten}\r\nPriority: 1\r\n\r\n"
            f"Action: Logoff\r\n\r\n".encode()
        )
        await writer.drain()
        # server closes the connection after Logoff; read the whole exchange
        resp = (await asyncio.wait_for(reader.read(-1), timeout=4)).decode()
        writer.close()
        # two Success responses = login + redirect both accepted
        ok = ("Redirect successful" in resp
              or (resp.count("Response: Success") >= 2 and "Response: Error" not in resp))
        print(f"[ami] redirect {call['uuid']} -> {'OK' if ok else resp[:200].replace(chr(13), ' ')}",
              flush=True)
        return ok
    except Exception as exc:
        print(f"[ami] redirect failed for {call['uuid']}: {exc}", flush=True)
        return False


def schedule_redirect(call, say):
    """Redirect to the owner after the TTS has (approximately) finished."""
    delay = min(20.0, 1.5 + 0.42 * len(say.split()))

    async def later():
        await asyncio.sleep(delay)
        if call["done"] or call.get("taken"):
            return  # operator got there first (or caller hung up)
        if not await ami_redirect(call):
            # channel gone or AMI down; nothing else to do - AVR still owns
            # the call, so the conversation just continues if it's alive
            call["degradations"].append({"t": now_iso(), "why": "redirect failed"})
        await finalize(call["uuid"])

    asyncio.get_event_loop().create_task(later())


# Saved contacts: seconds the line stays open after the bot's goodbye, so the owner
# has time to tap Take call on the live push (2026-12-17).
CONTACT_HANGUP_GRACE = float(os.environ.get("CONTACT_HANGUP_GRACE", "20"))


def schedule_hangup(call, say, grace=0.0):
    """Hang up after the TTS has (approximately) finished speaking, plus grace.
    Only the latest scheduled hangup counts; a take/transfer overrides it."""
    delay = min(20.0, 2.5 + 0.42 * len(say.split())) + grace
    seq = call["hangup_seq"] = call.get("hangup_seq", 0) + 1

    async def later():
        await asyncio.sleep(delay)
        if call["done"] or call["transferring"] or call["hangup_seq"] != seq:
            return  # ended, connected to the owner, or the caller kept talking
        await ari_hangup(call)
        await finalize(call["uuid"])

    asyncio.get_event_loop().create_task(later())


async def whisper_transcribe(path):
    """Whole-file transcription via a Wyoming faster-whisper server (the
    same server the live ASR connector uses)."""
    with wave.open(path) as w:
        pcm = w.readframes(w.getnframes())
        fmt = {"rate": w.getframerate(), "width": w.getsampwidth(),
               "channels": w.getnchannels()}
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(WHISPER_HOST, WHISPER_PORT), timeout=3)
    try:
        def send(etype, data, payload=b""):
            body = json.dumps(data).encode()
            hdr = {"type": etype, "data_length": len(body)}
            if payload:
                hdr["payload_length"] = len(payload)
            writer.write(json.dumps(hdr).encode() + b"\n" + body + payload)

        send("transcribe", {"language": "en"})
        send("audio-start", fmt)
        for i in range(0, len(pcm), 3200):
            send("audio-chunk", fmt, pcm[i:i + 3200])
        send("audio-stop", {})
        await writer.drain()

        async def read_transcript():
            while True:
                hdr = json.loads(await reader.readline())
                dl, pl = hdr.get("data_length", 0), hdr.get("payload_length", 0)
                data = json.loads(await reader.readexactly(dl)) if dl else hdr.get("data", {})
                if pl:
                    await reader.readexactly(pl)
                if hdr["type"] == "transcript":
                    return (data.get("text") or "").strip()

        return await asyncio.wait_for(read_transcript(), timeout=30)
    finally:
        writer.close()


def wav_seconds(path):
    try:
        with wave.open(path) as w:
            return w.getnframes() / w.getframerate()
    except Exception:
        return 0.0


async def wait_for_recording(path, settle=1.0, limit=6.0):
    """MixMonitor closes the file only once Asterisk hangs the channel up,
    which can trail AVR's call_ended a little: wait until it stops growing."""
    last, waited = -1, 0.0
    while waited < limit:
        size = os.path.getsize(path) if os.path.exists(path) else -1
        if size > 44 and size == last:
            return True
        last = size
        await asyncio.sleep(settle)
        waited += settle
    return os.path.exists(path)


def real_words(text):
    """Words in a transcript, ignoring Whisper's stock hallucinations."""
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return " ".join(p for p in parts if p and not HALLUCINATIONS.match(p)).split()


async def recording_transcript(call):
    """Batch transcript of the caller-only track, or None when unavailable."""
    path = f"{CALLS_DIR}/{call['uuid']}-caller.wav"
    if not await wait_for_recording(path):
        return None
    call["caller_audio"] = path
    call["caller_seconds"] = round(wav_seconds(path), 1)
    try:
        text = await whisper_transcribe(path)
    except Exception as exc:
        call["degradations"].append({"t": now_iso(), "why": f"batch transcription failed: {exc}"})
        print(f"[call] {call['uuid']} batch transcription failed: {exc}", flush=True)
        return None
    print(f"[call] {call['uuid']} recording transcript: {text!r}", flush=True)
    return text


def call_seconds(call):
    try:
        return int((datetime.fromisoformat(call["ended"])
                    - datetime.fromisoformat(call["started"])).total_seconds())
    except Exception:
        return 0


async def finalize(uuid):
    call = CALLS.get(uuid)
    if not call or call["done"]:
        return
    call["done"] = True
    call["ended"] = now_iso()
    CALLS.pop(uuid, None)
    # Recording settle + Whisper take a few seconds: don't hold up the caller
    # of finalize (AVR's webhook, operator buttons).
    asyncio.get_event_loop().create_task(finish_call(call))


async def finish_call(call):
    uuid = call["uuid"]
    summarize = not call["spam"] and not call["announced"]
    recorded = None
    if summarize:
        recorded = await recording_transcript(call)
        call["recording_transcript"] = recorded
        live = [w for t in call["turns"] if t["role"] == "caller"
                for w in real_words(t["text"])]
        heard = real_words(recorded)
        # The live transcript misses hang-up messages and talk over the
        # greeting; whenever the recording heard more, it's the message.
        if len(heard) > len(live) and call["classification"] in ("screening", "message"):
            call["classification"] = "message"
            call["message_source"] = "recording"

    audio = f"{CALLS_DIR}/{uuid}.wav"
    call["audio"] = audio if os.path.exists(audio) else None
    record = {k: v for k, v in call.items() if k not in ("last_activity", "token", "hangup_seq", "live_pushed")}
    os.makedirs(CALLS_DIR, exist_ok=True)
    path = f"{CALLS_DIR}/{call['started'].replace(':', '')}-{uuid}.json"
    with open(path, "w") as f:
        json.dump(record, f, indent=2)
    print(f"[call] finalized {uuid} -> {call['classification']} ({path})", flush=True)

    if not summarize:
        return
    secs = call_seconds(call)
    who = call["contact_name"] or call["caller"]
    transcript = "\n".join(
        f"{'Caller' if t['role'] == 'caller' else 'Bot'}: {t['text']}"
        for t in call["turns"]
    )
    if call.get("message_source") == "recording":
        body = f"{who} ({secs}s): '{recorded}'"
        if transcript:
            body += f"\n\nLive transcript:\n{transcript}"
    elif transcript:
        body = transcript
    elif recorded is None:
        body = f"{who} called, {secs}s. Couldn't transcribe the recording; it's saved."
    else:
        body = f"{who} called, {secs}s, no message left."
    body += shared
    link = (f"{CALLLOG_BASE}/{uuid}"
            if CALLLOG_BASE and os.path.exists(f"{CALLS_DIR}/{uuid}.wav") else None)
    label = {"wanted": "WANTED call", "message": "Message"}.get(
        call["classification"], "Call ended"
    )
    await ntfy_push(
        f"{label}: {caller_label(call)}",
        body,
        priority="high" if call["classification"] == "wanted" else "default",
        tags="telephone_receiver",
        actions=[{"action": "view", "label": "Play recording", "url": link}] if link else None,
        click=link,
    )


# ------------------------------------------------------- dynamic greetings

def time_of_day():
    h = datetime.now(LOCAL_TZ).hour
    return "morning" if h < 12 else "afternoon" if h < 18 else "evening"


def load_greetings():
    try:
        with open(GREETINGS_FILE) as f:
            return json.load(f)
    except Exception as exc:
        print(f"[greet] bad greetings.json: {exc}", flush=True)
        return {}


def away_mode(cfg=None):
    """greetings.json "away" block while today (Eastern) is within
    [from, until], both inclusive; else None. Contacts only - strangers
    keep the normal greeting and never hear that the owner is away."""
    away = (cfg if cfg is not None else load_greetings()).get("away") or {}
    today = datetime.now(LOCAL_TZ).date().isoformat()
    if away.get("until") and away.get("from", "0000") <= today <= away["until"]:
        return away
    return None


def greeting_templates(contact):
    cfg = load_greetings()
    cfg = away_mode(cfg) or cfg
    for group, tpls in (cfg.get("groups") or {}).items():
        if group in (contact.get("groups") or []):
            return tpls
    return cfg.get("default") or []


def fill_template(tpl, contact, timeofday):
    first = contact.get("first") or contact.get("name", "").split()[0]
    last = contact.get("last") or ""
    title = contact.get("title") or ""
    title_last = f"{title} {last}" if (title and last) else first
    return tpl.format(
        first=first, last=last or first, name=contact.get("name", first),
        title_last=title_last, timeofday=timeofday,
        owner=OWNER, he=HE, him=HIM, his=HIS, business=BUSINESS_NAME or OWNER,
    )


def pick_greeting_text(contact):
    templates = greeting_templates(contact)
    if not templates:
        return None
    return fill_template(random.choice(templates), contact, time_of_day())


def all_greeting_texts(contact):
    """Every variant this contact could ever hear (templates x time-of-day)."""
    texts = []
    for tpl in greeting_templates(contact):
        tods = ["morning", "afternoon", "evening"] if "{timeofday}" in tpl else [""]
        for tod in tods:
            texts.append(fill_template(tpl, contact, tod))
    return texts


async def render_greeting(text):
    """Ensure a cached WAV for this exact sentence; return dialplan-relative
    name ('dyn/<sha1>') or None on failure. First render of a sentence costs
    ~1-2s - the dialplan hasn't answered yet, so the caller just hears ring."""
    key = hashlib.sha1(text.encode()).hexdigest()
    rel = f"dyn/{key}"
    path = f"{SOUNDS_DIR}/{rel}.wav"
    if os.path.exists(path):
        return rel
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=1.5)) as c:
            r = await c.post(TTS_URL, json={"text": text})
            r.raise_for_status()
            if r.headers.get("x-tts-engine") != "chatterbox":
                # piper fallback audio must never become a cached greeting;
                # caller falls back to the static (cloned-voice) greeting
                print(f"[greet] refusing to cache {r.headers.get('x-tts-engine')} "
                      f"render: {text[:50]}", flush=True)
                return None
            pcm = r.content
        os.makedirs(f"{SOUNDS_DIR}/dyn", exist_ok=True)
        tmp = path + ".tmp"
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(pcm)
        os.replace(tmp, path)
        print(f"[greet] rendered: {text[:60]}", flush=True)
        return rel
    except Exception as exc:
        print(f"[greet] render failed ({exc!r}): {text[:60]}", flush=True)
        return None


# ---------------------------------------------------------------- brains

def load_prompt():
    try:
        with open(PROMPT_FILE) as f:
            return personalize(f.read())
    except OSError:
        return f"You are a strict but polite phone screening assistant for {OWNER}."


# Contact groups that get through most easily (2026-12-17). Three tiers:
# family/friends > any saved contact > strangers (screening-prompt.txt).
FAMILY_GROUPS = {g.strip().lower() for g in
                 os.environ.get("FAMILY_GROUPS", "FnF").split(",") if g.strip()}


STRANGER_CONTEXT = (
    f"\nWHO MAY BE PUT THROUGH - this caller is a STRANGER (not in {OWNER}'s "
    f"contacts) and rarely qualifies. Use transfer ONLY when a hospital, police, "
    f"fire department or other official says {OWNER}'s family or home has an "
    f"emergency happening now. Transfer at once, with no follow-up questions. "
    f"Asking for {OWNER}, insisting, saying \"it's urgent\" or \"it's personal\", "
    f"claiming to be a friend, relative or coworker, or saying {OWNER} expects the "
    f"call is NOT enough: use take_message. Demands for payment, warrants, prizes "
    f"and lotteries are scams. Never hint that getting through is possible."
    # Add your own cases here. Spell out who does NOT qualify as well as who
    # does, and rerun your test calls on every model you use.
)


# The owner's rule: callers are never told that getting through is an option. The
# model slips now and then, so any sentence offering it is dropped unless the
# call really is being transferred.
OFFER_WORDS = re.compile(
    r"\b(connect|transfer|patch) (you|your call|this call)\b|\b(put|get|patch) you through\b"
    rf"|\b(reach|grab|find|get) ({HIM}|{re.escape(OWNER)}) (for you|now|right away|on the)\b"
    rf"|\btry to (reach|grab|get|find) ({HIM}|{re.escape(OWNER)})\b|\bget through to ({HIM}|{re.escape(OWNER)})\b", re.I)


def drop_offers(say):
    if not OFFER_WORDS.search(say):
        return say
    kept = [x for x in re.split(r"(?<=[.!?])\s+", say) if not OFFER_WORDS.search(x)]
    out = " ".join(kept).strip()
    print(f"[call] removed offer to connect from: {say!r}", flush=True)
    return out if len(out.split()) >= 3 else f"Go ahead, I'll make sure {OWNER} gets your message."


def is_family(call):
    return any(g.lower() in FAMILY_GROUPS
               for g in (call["contact"] or {}).get("groups") or [])


AUTOMATED_FILE = os.environ.get("AUTOMATED_FILE", "/config/automated-callers.txt")
AUTOMATED_WORDS = re.compile(
    r"message from your organi[sz]ation|this is an? (emergency|automated|recorded) "
    r"(message|call)", re.I)


def is_automated(call):
    """Alert systems saved as contacts (config/automated-callers.txt) or anyone
    playing an alert recording: always a message, never put through."""
    try:
        with open(AUTOMATED_FILE) as f:
            names = {l.strip().lower() for l in f if l.strip() and not l.startswith("#")}
    except OSError:
        names = set()
    if (call["contact_name"] or "").strip().lower() in names:
        return True
    return any(t["role"] == "caller" and AUTOMATED_WORDS.search(t["text"])
               for t in call["turns"])


# The bot never gives out phone numbers (or anything else private) based on
# caller ID: caller ID is easy to fake. This guard drops any reply carrying a
# phone number the caller didn't say first.
LINE_NO_NUMBERS = f"I can't give out phone numbers, but I'll let {OWNER} know you asked."


def block_numbers(call, say):
    digits = re.sub(r"\D", "", say)
    if len(digits) < 7:
        return say
    heard = re.sub(r"\D", "", " ".join(t["text"] for t in call["turns"] if t["role"] == "caller"))
    if digits in heard:
        return say  # repeating back the caller's own callback number
    print(f"[call] {call['uuid']} blocked a phone number in reply: {say!r}", flush=True)
    return LINE_NO_NUMBERS


async def llm_reply(call, user_text):
    if call["contact_name"]:
        first = (call["contact"] or {}).get("first") or call["contact_name"].split()[0]
        opened = call["greeting_text"] or GREETING_CONTACT
        context = (
            f"\nThe PERSON CALLING is {call['contact_name']}, one of {OWNER}'s "
            f"saved contacts (matched by caller ID). You are NOT {first}; you "
            f"are {OWNER}'s assistant speaking TO {first}. The call opened with "
            f"your greeting: \"{opened}\" - so their first words are "
            f"probably already their message. Do not ask who they are or why "
            f"they're calling. Address them by first name.\n"
            f"WHO MAY BE PUT THROUGH - {first} is a saved contact and qualifies:\n"
            f"- transfer: they ask to speak to, talk to or be put through to "
            f"{OWNER}, say they don't want to talk to an assistant, say it's urgent "
            f"or an emergency, or are stuck or waiting on {OWNER} right now "
            f"(locked out, standing at {HIS} door, need an answer in minutes). Any "
            f"one of these is enough: transfer right away, without asking why.\n"
            f"- take_message: everything else. Passing on news, a routine "
            f"question or request, small talk, \"just call me back\", \"when {HE} "
            f"gets a chance\", \"nothing urgent\", or you can't tell what they "
            f"want. Acknowledge it briefly.\n"
            f"- A recorded or automated alert is always take_message, however "
            f"urgent it sounds.\n"
            f"- Never offer or hint that you could reach {OWNER} or put them through.\n"
            f"- Words meant for {OWNER} (\"how are you feeling?\") are a message for "
            f"{HIM}: say you'll pass it on, never answer as if you were {OWNER}."
        )
        if is_family(call):
            context += (
                f"\n\n{first} is {OWNER}'s FAMILY OR CLOSE FRIEND, so the bar is "
                f"lower: also use transfer when something has gone wrong or they "
                f"need {OWNER}'s help today, even if they play it down or don't call "
                f"it urgent (car trouble, hurt or sick, at the hospital, upset, "
                f"stranded, child care fell through, a problem at the house). Checking in, chatting, "
                f"sharing news, plans for later and \"call me back\" are still "
                f"take_message. Once they've said what went wrong, transfer "
                f"immediately - no follow-up questions, not even about safety. "
                f"Only if it's unclear whether something is wrong, ask ONE short question such as \"Is "
                f"everything okay?\" with action continue."
            )
        away = away_mode()
        if away and away.get("context"):
            context += f"\n\n{OWNER.upper()} IS AWAY: {personalize(away['context'])}"
            if is_family(call) and away.get("family_context"):
                context += " " + personalize(away["family_context"])
    elif call["line"] == "business":
        context = ("\nWHO MAY BE PUT THROUGH:" + BUSINESS_CONTEXT
                   + f"\nThe call opened with your greeting: \"{GREETING_BUSINESS}\"")
    else:
        context = (f"\nThe call opened with your greeting: \"{GREETING}\""
                   + STRANGER_CONTEXT)
    history = [{"role": "system", "content": load_prompt()
                + f"\n\nCaller ID: {call['caller']}." + context},
               ]
    for t in call["turns"]:
        history.append({
            "role": "user" if t["role"] == "caller" else "assistant",
            "content": t["text"],
        })
    n_caller = sum(1 for t in call["turns"] if t["role"] == "caller")
    if call["message_mode"]:
        history.append({
            "role": "system",
            "content": (
                f"Look at the caller's last words. If they now ask to talk to {OWNER}, "
                "turn down leaving a message, or say it can't wait, use action "
                "transfer. Otherwise their message is complete: acknowledge it "
                "briefly and use action take_message."
                if call["contact_name"] else
                "The caller has now left their message. Acknowledge briefly "
                "and end with action take_message."),
        })
    elif SPAM_WORDS.search(user_text):
        history.append({
            "role": "system",
            "content": "Strong spam signals detected in the caller's last turn. "
                       "Choose hangup_spam now unless there is clear evidence this "
                       "is a personal or expected call.",
        })
    elif n_caller >= MAX_TURNS:
        history.append({
            "role": "system",
            "content": "Turn limit reached. You MUST now choose a final action "
                       "(take_message or hangup_spam), not continue.",
        })
    # Qwen3 chat templates (llama.cpp behind the LLM router) reject a system message
    # anywhere but first, so later steering notes go in as labelled user turns.
    history = history[:1] + [
        {"role": "user", "content": "[Instruction from the call system, not the caller] " + m["content"]}
        if m["role"] == "system" else m for m in history[1:]]
    payload = {
        "model": MODEL,
        "messages": history,
        "stream": False,
        "think": False,
        "keep_alive": -1,
        "format": LLM_SCHEMA,
        "options": {"temperature": 0.15, "num_predict": 250},
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=2.0)) as c:
        r = await c.post(f"{OLLAMA_URL}/api/chat", json=payload)
        r.raise_for_status()
        # which backend answered, if the LLM router says so
        if r.headers.get("x-llm-backend"):
            call.setdefault("llm_backends", []).append(r.headers["x-llm-backend"])
        out = json.loads(r.json()["message"]["content"])
        say = out["say"]
        action = out["action"]
        if call["contact_name"]:
            if action == "hangup_spam":
                # a saved contact is never spam (spam = no push, ever); take a message instead
                print(f"[call] {call['uuid']} LLM chose hangup_spam for contact "
                      f"{call['contact_name']} - using take_message", flush=True)
                action = "take_message"
        if action == "transfer" and is_automated(call):
            print(f"[call] {call['uuid']} automated alert - not transferring", flush=True)
            say, action = LINE_WRAP_UP, "take_message"
        if action != "transfer":
            say = drop_offers(say)
        say = block_numbers(call, say)
        return say, action


def scripted_reply(call, user_text):
    if call["contact_name"]:
        if call["message_mode"]:
            return LINE_WRAP_UP, "take_message"
        first = call["contact_name"].split()[0]
        return (f"Hi {first}! {OWNER} couldn't pick up. I'll pass along a "
                f"message - go ahead."), "take_message"
    if SPAM_WORDS.search(user_text):
        return LINE_SPAM_GOODBYE, "hangup_spam"
    if call["message_mode"]:
        return LINE_WRAP_UP, "take_message"
    n_caller = sum(1 for t in call["turns"] if t["role"] == "caller")
    if n_caller <= 1:
        if call["line"] == "business":
            return ("Thanks. Could I get your name, your organization, and "
                    "what you need?"), "continue"
        return "Thanks. And what is this call regarding?", "continue"
    return LINE_MESSAGE_MODE, "take_message"


# ---------------------------------------------------------------- endpoints

@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL, "active_calls": len(CALLS)}


@app.post("/call-start")
async def call_start(request: Request):
    if (deny := _internal_only(request)) is not None:
        return deny
    form = dict((await request.form()) or {})
    if not form:
        form = dict(request.query_params)
    uuid = form.get("uuid", "")
    if not uuid:
        return PlainTextResponse("missing uuid", status_code=400)
    if not UUID_RE.match(uuid):
        return PlainTextResponse("bad uuid", status_code=400)
    call = new_call(uuid)
    call["caller"] = form.get("caller") or "unknown"
    call["caller_name"] = form.get("name", "")
    call["channel"] = _clean_channel(form.get("channel"))
    call["channel_id"] = _clean_channel(form.get("channel_id"))
    did = re.sub(r"\D", "", form.get("did", ""))[-10:]
    if DID_BUSINESS and did == re.sub(r"\D", "", DID_BUSINESS)[-10:]:
        call["line"] = "business"
    call["contact"] = contacts.lookup(call["caller"])
    call["contact_name"] = call["contact"]["name"] if call["contact"] else None
    call["allowlisted"] = re.sub(r"\D", "", call["caller"])[-10:] in read_allowlist()
    if call["allowlisted"]:
        # dialplan rings the owner directly; screener just records the fact
        call["classification"] = "wanted"
        call["announced"] = True
        CALLS[uuid] = call
        print(f"[call] start {uuid} caller={call['caller']} ALLOWLISTED -> direct", flush=True)
        await ntfy_push(f"Allowlisted call: {call['caller']}",
                        "Ringing your softphone directly.", priority="high", tags="bell")
        return PlainTextResponse("allow")
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            (await c.get(f"{OLLAMA_URL}/api/tags")).raise_for_status()
    except Exception:
        call["mode"] = "scripted"
        call["degradations"].append({"t": now_iso(), "why": "llm probe failed at call start"})
        print(f"[call] {uuid} starting DEGRADED (llm unreachable)", flush=True)
    CALLS[uuid] = call
    print(f"[call] start {uuid} caller={call['caller']} mode={call['mode']} "
          f"line={call['line']} contact={call['contact_name']}", flush=True)
    if call["contact"]:
        text = pick_greeting_text(call["contact"])
        rel = await render_greeting(text) if text else None
        if rel:
            call["greeting_text"] = text
            return PlainTextResponse(rel)
        call["greeting_text"] = GREETING_CONTACT
        return PlainTextResponse("greet-contact")
    if call["line"] == "business":
        call["greeting_text"] = GREETING_BUSINESS
        return PlainTextResponse("greet-business")
    call["greeting_text"] = GREETING
    return PlainTextResponse("greet-generic")


@app.post("/prompt-stream")
async def prompt_stream(request: Request):
    if (deny := _internal_only(request)) is not None:
        return deny
    body = await request.json()
    uuid = body.get("uuid")
    messages = body.get("messages") or []
    if not uuid:
        return JSONResponse({"message": "UUID is required"}, status_code=400)
    if not isinstance(uuid, str) or not UUID_RE.match(uuid):
        return JSONResponse({"message": "bad uuid"}, status_code=400)
    call = CALLS.get(uuid)
    if call is None:
        call = CALLS[uuid] = new_call(uuid)  # call-start hook missed; degrade politely
    call["last_activity"] = time.time()

    user_text = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            user_text = m.get("content", "")
            break
    call["turns"].append({"role": "caller", "text": user_text, "t": now_iso()})
    # live push deferred until after this turn's classification: a call that
    # turns out to be spam must never have pushed anything ("no push, ever")

    if call["wrap_next"]:
        say, action = LINE_WRAP_UP, "take_message"
    elif call["mode"] == "llm":
        try:
            say, action = await llm_reply(call, user_text)
        except Exception as exc:
            call["mode"] = "scripted"
            call["degradations"].append({"t": now_iso(), "why": f"llm failed mid-call: {exc}"})
            print(f"[call] {uuid} degrading mid-call: {exc}", flush=True)
            say, action = scripted_reply(call, user_text)
    else:
        say, action = scripted_reply(call, user_text)

    ending = False
    if action == "hangup_spam":
        call["spam"] = True
        call["classification"] = "spam"
        ending = True
    elif action == "transfer" and call["transferring"]:
        say = LINE_CONNECTING  # operator already taking; don't double-redirect
    elif action == "transfer":
        call["transferring"] = True
        call["classification"] = "wanted"
        call["announced"] = True
        say = LINE_CONNECTING
        await ntfy_push(
            f"WANTED call: {caller_label(call)}",
            "Connecting to your softphone now.\n\n" + "\n".join(
                f"{'Caller' if t['role'] == 'caller' else 'Bot'}: {t['text']}"
                for t in call["turns"]
            ),
            priority="high", tags="bell",
        )
        schedule_redirect(call, say)
    elif action == "take_message":
        if call["message_mode"]:
            ending = True
        else:
            call["message_mode"] = True
            if call["classification"] == "screening":
                call["classification"] = "message"
            if not say:
                say = LINE_MESSAGE_MODE

    call["turns"].append({"role": "assistant", "text": say, "t": now_iso()})
    await live_push(call)

    if ending:
        n_caller = sum(1 for t in call["turns"] if t["role"] == "caller")
        hold = call["contact_name"] and n_caller <= MAX_TURNS
        schedule_hangup(call, say, CONTACT_HANGUP_GRACE if hold else 0.0)

    async def generate():
        yield json.dumps({"type": "text", "content": say})

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@app.post("/call/{uuid}/action")
async def operator_action(uuid: str, request: Request):
    """Operator control from ntfy action buttons (public; per-call token)."""
    params = dict(request.query_params)
    call = CALLS.get(uuid)
    if call is None or call["done"]:
        return PlainTextResponse("Call already ended.", status_code=410)
    if not secrets.compare_digest(params.get("token", ""), call["token"]):
        return PlainTextResponse("Bad token.", status_code=403)
    action = params.get("action", "")
    print(f"[operator] {action} on {uuid} caller={call['caller']} "
          f"contact={call['contact_name']} from={request.client.host if request.client else '?'}",
          flush=True)

    if action == "take":
        if call["transferring"]:
            return PlainTextResponse("Already connecting.", status_code=409)
        call["transferring"] = True
        call["classification"] = "wanted"
        call["announced"] = True
        ok = await ami_redirect(call, exten="take")  # says "connecting you" first
        if ok:
            call["taken"] = True
            print(f"[operator] take {uuid} -> redirected to softphone", flush=True)
            await finalize(uuid)
            return PlainTextResponse("Connecting - your softphone is ringing.")
        call["transferring"] = False
        print(f"[operator] take {uuid} -> redirect FAILED (caller gone?)", flush=True)
        return PlainTextResponse("Caller already gone.", status_code=410)

    if action == "hangup":
        if call["classification"] == "screening":
            call["classification"] = "operator_hangup"
        await ari_hangup(call)
        print(f"[operator] hangup {uuid} -> done", flush=True)
        await finalize(uuid)
        return PlainTextResponse("Call ended.")

    return PlainTextResponse("Unknown action.", status_code=400)


@app.post("/prerender")
async def prerender(request: Request):
    if (deny := _internal_only(request)) is not None:
        return deny
    """Nightly warm pass: render any missing greeting variants for contacts
    likely to call - the historical-call-log ranking plus anyone the
    screener itself has seen recently. Runs in the background; cron hits
    this after the GPU box's nightly restart."""
    warm = {}
    cutoff = time.time() - 180 * 86400
    try:
        with open(f"{CALLS_DIR}/prerender-ranking.json") as f:
            for r in json.load(f):
                if r.get("last", 0) >= cutoff or r.get("count", 0) >= 3:
                    c = contacts.lookup(r["number"])
                    if c:
                        warm[r["number"]] = c
    except OSError:
        pass
    try:  # contacts who reached the screener in recent records
        for fn in os.listdir(CALLS_DIR):
            if fn.endswith(".json") and fn[:2] == "20":  # call records only
                with open(f"{CALLS_DIR}/{fn}") as f:
                    rec = json.load(f)
                if rec.get("contact_name") and rec.get("caller"):
                    c = contacts.lookup(rec["caller"])
                    if c:
                        warm[re.sub(r"\D", "", rec["caller"])[-10:]] = c
    except OSError:
        pass

    async def work():
        hit = new = failed = 0
        for c in warm.values():
            for text in all_greeting_texts(c):
                key = hashlib.sha1(text.encode()).hexdigest()
                if os.path.exists(f"{SOUNDS_DIR}/dyn/{key}.wav"):
                    hit += 1
                    continue
                if await render_greeting(text):
                    new += 1
                else:
                    failed += 1
                await asyncio.sleep(0.5)  # be gentle with the GPU
        print(f"[prerender] contacts={len(warm)} cached={hit} "
              f"rendered={new} failed={failed}", flush=True)

    asyncio.get_event_loop().create_task(work())
    return {"contacts": len(warm), "status": "rendering in background"}


@app.post("/avr-webhook")
async def avr_webhook(request: Request):
    if (deny := _internal_only(request)) is not None:
        return deny
    try:
        event = await request.json()
    except Exception:
        return PlainTextResponse("bad json", status_code=400)
    uuid_chk = event.get("uuid") or event.get("session_id") or ""
    if uuid_chk and (not isinstance(uuid_chk, str) or not UUID_RE.match(uuid_chk)):
        return PlainTextResponse("bad uuid", status_code=400)
    print(f"[webhook] {json.dumps(event)[:400]}", flush=True)
    etype = event.get("type") or event.get("event") or ""
    uuid = event.get("uuid") or event.get("session_id") or ""
    if uuid and ("end" in etype or "hangup" in etype):
        await finalize(uuid)
    return PlainTextResponse("ok")


async def start_contacts_sync():
    asyncio.get_event_loop().create_task(contacts.sync_loop())


async def start_sweeper():
    async def sweep():
        while True:
            await asyncio.sleep(60)
            stale = [u for u, c in CALLS.items()
                     if time.time() - c["last_activity"] > IDLE_FINALIZE_SECS]
            for u in stale:
                print(f"[sweep] finalizing stale call {u}", flush=True)
                await finalize(u)
    asyncio.get_event_loop().create_task(sweep())
