# Hardware and models

What it takes to run this, with measured numbers from the reference setup.
It handles a handful of calls a day; the cost is mostly memory kept loaded so
calls get an instant answer, not compute.

## The reference setup

| Role | Hardware | Runs |
|---|---|---|
| Server | Cloud VM: 2 vCPUs, 16 GB RAM, public IP | Asterisk, AVR core, the screener, speech routers, Vosk, Piper, ntfy, nginx |
| Speech GPU | NVIDIA RTX 3090 (24 GB) | Whisper (speech-to-text), Chatterbox (cloned voice) |
| LLM GPU | AMD Radeon AI PRO R9700 (32 GB) | Qwen4-35B-A3B, 4-bit |

The GPUs are in a home lab, connected to the server over WireGuard. The
3090 also runs unrelated work; the speech models just share it.

## Server

Measured on the reference server with everything idle between calls:

| Container | RAM |
|---|---|
| Vosk (fallback speech-to-text, model always loaded) | 315 MB |
| TTS router + Piper | 145 MB |
| AVR core | 125 MB |
| Screener | 60 MB |
| Asterisk | 55 MB |
| ntfy, call log, Whisper connector | about 40 MB each |
| **Total** | **about 820 MB** |

- **CPU** is near zero between calls. During a call, Piper and Vosk only work when the GPU box is unreachable.
- **Disk:** about 5 GB of Docker images, 130 MB of models, and recordings at about 2 MB per call minute (two 8 kHz WAV files: the mix and the caller-only track), kept 30 days by default.
- **Minimum:** 1–2 vCPUs and 2 GB of RAM should be enough. The reference VM is bigger because it runs other things.
- **Network:** a public IPv4 address, with UDP 5060 and 10000–10199 reachable from Telnyx. Latency to Telnyx matters more than bandwidth; a call is about 90 kbit/s each way.

## GPU memory

Each service keeps its model loaded so the first call of the day isn't slow:

| Service | GPU memory | Notes |
|---|---|---|
| faster-whisper, `large-v3-turbo` | 2.35 GB | `small` or `medium` fit in about 1 GB, slightly less accurate |
| Chatterbox-Turbo | 3.59 GB | Upstream has had a slow memory leak: restart it nightly |
| The LLM | depends on the model (see below) | |

So the speech side needs **about 6 GB** on top of whatever your LLM needs.
GPU load is near zero: a call costs a few seconds of transcription and
speech generation.

## NVIDIA vs AMD

- **Whisper and Chatterbox are NVIDIA (CUDA) in practice.** faster-whisper
  is built on CTranslate2, which officially supports only CUDA. Chatterbox is
  PyTorch and may run on AMD's ROCm, but that's untested here, and speech
  latency on a phone call is unforgiving.
- **The LLM is hardware-agnostic.** The screener only needs an HTTP
  endpoint (next section), so any GPU your LLM server supports will do. The
  reference setup runs it on an AMD card. Apple Silicon, or a hosted API
  behind a small proxy, would also work. A hosted API sends your callers'
  words to a third party, though.

## The LLM

### API requirement

The screener speaks **Ollama's native API**:

- `GET /api/tags`: health check at the start of every call (2-second limit). If it fails, that call uses the scripted fallback.
- `POST /api/chat` with:
  - `"format": <JSON schema>`: the reply must be `{"say": ..., "action": ...}`
  - `"think": false`: no hidden reasoning, which is too slow for a phone call
  - `"keep_alive": -1`: keep the model loaded
  - `"stream": false`

Ollama itself provides all of this. llama.cpp's `llama-server`, vLLM and
similar servers speak the OpenAI API instead, so you need a thin router or
proxy that translates. That's how the reference setup works: a small router
in front of the model servers.

### Which model

The prompts were developed on:

1. **Qwen 3.5 9B**: the first version. It handled message-taking and spam
   well, but it was too polite to telemarketers until the spam-word nudge was
   added.
2. **Qwen 3.8 27B, 4-bit**, until December 2026.
3. **Qwen4-35B-A3B, 4-bit (IQ4 quantization)**, today. It's a mixture-of-experts model: 35B parameters in total, about 3B active per word. That makes it fast for its size. On the R9700, a full screener reply takes **about 0.3 s**.

Rules of thumb:
- **Use structured output and turn thinking off.** A reasoning model that
  thinks before every reply adds seconds of silence on the line.
- **Test the tier rules on your model, and keep testing.** The 30-scenario
  test set passed in full on Qwen4-35B-A3B when the tiers were added. A rerun
  five days later on the same model failed one: the stranger hospital
  emergency was no longer put through. Rerun your test calls after any change
  to the prompt, the model or the model server.
- **Speed matters more than benchmark scores.** Anything over about 1.5 s
  per reply feels like a pause to the caller. On the reference setup, a dense
  27B model on the 3090 took 0.8–1.6 s per reply.

### One model, or a router with failover

- **Name one model** (`LLM_MODEL=qwen4-35b-a3b`): simplest. If that server
  goes down, calls switch to scripted mode: messages are still taken, but
  nobody is put through.
- **Use a router with a preferred model and a backup** (what the reference
  setup does): the reference router has a name, `qwen4-first`, that sends a
  request to Qwen4 whenever it has a free slot, and to Ternary Bonsai 2 27B
  only when Qwen4 is full or down. Transfers keep working through an outage.
- **Avoid a plain load-balancing "auto" name.** It spreads requests across
  backends even when the main one is idle. On the reference setup that sent
  about 1 in 8 requests to the slower backup model (0.8–1.6 s per reply
  instead of 0.3 s).

If your router reports which backend answered in an `X-LLM-Backend` response
header, the screener stores it per turn as `llm_backends` in the call record.

If you use a backup model, run your screening tests against it too: it
decides who gets through on those calls. In the reference tests Bonsai 2 27B
failed 2 of 27 scenarios, for example taking a message when a family member
said "I'm at the ER, but I'm fine."

## Running without a GPU

It works, with trade-offs:

| Missing | What happens |
|---|---|
| No Whisper | Vosk (CPU) transcribes everything. Noticeably less accurate, and the after-call re-transcription of hang-up messages is skipped. Set `WHISPER_HOST` empty. |
| No Chatterbox | Piper's stock voice (CPU, about 0.3 s). Set `CHATTERBOX_HOST` empty. |
| No LLM | Every call uses the scripted screener: spam keywords → hang up, otherwise "what's this regarding?" → message. No transfers. |

A CPU-only LLM is too slow for live conversation with anything big enough
to follow the rules.

## If the GPU box goes down

The server keeps answering calls (see the failure list in
[HOW-IT-WORKS.md](HOW-IT-WORKS.md)). One rough edge: if the GPU box stops
answering without refusing connections (a dead VPN, for example), each
caller sentence waits up to 6 s for Whisper before Vosk takes over. Each
reply also waits 1.5 s for Chatterbox before Piper. The call still works,
with long pauses.

Also check how your phone reaches the server. If the phone's VPN goes
through the same home network, your softphone loses its connection too, and
transfers go to voicemail.

## Running costs

| Item | Cost |
|---|---|
| Telnyx number | about $1/month each |
| Telnyx inbound calls | fractions of a cent per minute |
| Server | any small VM; a few dollars a month if dedicated |
| Carrier forwarding | usually free; check your plan |
| Power for the GPUs | whatever they idle at, since they mostly wait |
