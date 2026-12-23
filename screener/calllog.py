"""Call log - every screened call (spam included) with its recording.

Separate service from the screener (2026-10-09): listens on loopback only and
mounts the recordings read-only. Host nginx serves it at
https://<your ntfy host>/calls/ behind Authentik forward auth; requests that
didn't come through that login (no X-authentik-username header, which nginx
always overwrites) get 401.

Recordings are the MixMonitor mix (caller + greeting + bot), served as MP3.
Retention is the host prune cron: wavs older than 30 days are deleted, and
calls drop off this page with them.
"""

import html
import json
import os
import re
import wave
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import lameenc
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

CALLS_DIR = os.environ.get("CALLS_DIR", "/data/calls")
VM_DIR = os.environ.get("VM_DIR", "/data/vm")
LOCAL_TZ = ZoneInfo(os.environ.get("LOCAL_TZ", "America/New_York"))
ALLOWED_USERS = {u for u in os.environ.get("ALLOWED_USERS", "").split(",") if u}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
VM_RE = re.compile(r"^\d{8}-\d{6}-\+?\d*$")

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def require_login(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)
    user = request.headers.get("x-authentik-username", "")
    if not user or (ALLOWED_USERS and user not in ALLOWED_USERS):
        return Response("Login required.", status_code=401)
    return await call_next(request)


@app.get("/health")
async def health():
    return {"status": "ok"}


def wav_seconds(path):
    try:
        with wave.open(path) as w:
            return w.getnframes() / w.getframerate()
    except Exception:
        return 0.0


def local_time(iso):
    try:
        return datetime.fromisoformat(iso).astimezone(LOCAL_TZ)
    except Exception:
        return None


def load_calls():
    """Screened calls (JSON records) plus voicemail-fallback recordings,
    newest first. Only entries whose recording still exists."""
    out = []
    for fn in os.listdir(CALLS_DIR):
        if not (fn.endswith(".json") and fn[:2] == "20"):
            continue
        try:
            with open(f"{CALLS_DIR}/{fn}") as f:
                rec = json.load(f)
        except Exception:
            continue
        wav = f"{CALLS_DIR}/{rec.get('uuid')}.wav"
        if not os.path.exists(wav):
            continue
        rec["_id"] = rec["uuid"]
        rec["_when"] = local_time(rec.get("started", ""))
        rec["_secs"] = wav_seconds(wav)
        out.append(rec)
    try:
        vms = os.listdir(VM_DIR)
    except OSError:
        vms = []
    for fn in vms:
        stem = fn[:-4]
        if not (fn.endswith(".wav") and VM_RE.match(stem)):
            continue
        when = datetime.strptime(stem[:15], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
        out.append({
            "_id": f"vm-{stem}", "_when": when.astimezone(LOCAL_TZ),
            "_secs": wav_seconds(f"{VM_DIR}/{fn}"),
            "caller": stem[16:] or "unknown", "classification": "voicemail",
            "line": "", "turns": [],
        })
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    out.sort(key=lambda r: r["_when"] or epoch, reverse=True)
    return out


def wav_path(call_id):
    if UUID_RE.match(call_id):
        return f"{CALLS_DIR}/{call_id}.wav"
    if call_id.startswith("vm-") and VM_RE.match(call_id[3:]):
        return f"{VM_DIR}/{call_id[3:]}.wav"
    return None


def who(rec):
    name = rec.get("contact_name")
    num = rec.get("caller", "unknown")
    return f"{name} ({num})" if name else num


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{title}</title><style>
:root{{--bg:#fafaf9;--fg:#1c1917;--muted:#78716c;--card:#fff;--line:#e7e5e4;--spam:#b91c1c;--msg:#1d4ed8;--want:#15803d}}
@media (prefers-color-scheme:dark){{:root{{--bg:#1c1917;--fg:#f5f5f4;--muted:#a8a29e;--card:#292524;--line:#44403c;--spam:#f87171;--msg:#93c5fd;--want:#86efac}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}}
main{{max-width:720px;margin:0 auto;padding:16px}}
h1{{font-size:20px;margin:4px 0 16px}}a{{color:inherit}}
.call{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin:0 0 10px}}
.top{{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap}}
.who{{font-weight:600}}.meta{{color:var(--muted);font-size:13px}}
.tag{{font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.03em}}
.spam{{color:var(--spam)}}.message,.voicemail{{color:var(--msg)}}.wanted{{color:var(--want)}}
audio{{width:100%;margin-top:8px}}
.turns p{{margin:6px 0}}.turns b{{color:var(--muted);font-weight:600}}
.rec{{margin-top:10px;padding-top:8px;border-top:1px solid var(--line)}}
</style></head><body><main>{body}</main></body></html>"""


def card(rec, full=False):
    e = html.escape
    cls = rec.get("classification", "")
    when = rec["_when"].strftime("%a %b %-d, %-I:%M %p") if rec["_when"] else "?"
    line = " · business line" if rec.get("line") == "business" else ""
    head = (f'<div class="top"><span class="who">{e(who(rec))}</span>'
            f'<span class="tag {e(cls)}">{e(cls)}</span></div>'
            f'<div class="meta">{e(when)} · {int(rec["_secs"])}s{line}</div>')
    if not full:
        return (f'<a class="call" style="display:block;text-decoration:none" '
                f'href="{e(rec["_id"])}">{head}</a>')
    turns = "".join(
        f'<p><b>{"Caller" if t.get("role") == "caller" else "Bot"}:</b> {e(t.get("text", ""))}</p>'
        for t in rec.get("turns") or []
    )
    rec_text = rec.get("recording_transcript")
    rec_html = (f'<div class="rec"><b>Recording transcript:</b> {e(rec_text)}</div>'
                if rec_text else "")
    return (f'<div class="call">{head}'
            f'<audio controls preload="metadata" src="{e(rec["_id"])}.mp3"></audio>'
            f'<div class="turns">{turns}</div>{rec_html}</div>')


@app.get("/calls/", response_class=HTMLResponse)
async def index():
    calls = load_calls()
    body = "<h1>Calls</h1>" + ("".join(card(r) for r in calls)
                               or "<p>No recorded calls in the last 30 days.</p>")
    return PAGE.format(title="Call log", body=body)


@app.get("/calls/{call_id}.mp3")
async def audio(call_id: str):
    path = wav_path(call_id)
    if not path or not os.path.exists(path):
        raise HTTPException(404)
    with wave.open(path) as w:
        rate, channels = w.getframerate(), w.getnchannels()
        pcm = w.readframes(w.getnframes())
    enc = lameenc.Encoder()
    enc.set_bit_rate(32)
    enc.set_in_sample_rate(rate)
    enc.set_channels(channels)
    enc.set_quality(5)
    mp3 = bytes(enc.encode(pcm) + enc.flush())
    return Response(mp3, media_type="audio/mpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


@app.get("/calls/{call_id}", response_class=HTMLResponse)
async def one(call_id: str):
    if not wav_path(call_id):
        raise HTTPException(404)
    rec = next((r for r in load_calls() if r["_id"] == call_id), None)
    if rec is None:
        raise HTTPException(404)
    body = '<p><a href="./">← All calls</a></p>' + card(rec, full=True)
    return PAGE.format(title="Call", body=body)
