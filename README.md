# AI Call Screener

> **A snapshot, shared as-is.** This is a personal project, published to go
> with a Medium article about it. It isn't maintained for general use, and issues
> and pull requests aren't monitored. Fork it and make it yours.

A self-hosted AI receptionist for your own phone number. When you don't pick
up, your carrier forwards the call here. A local AI model talks to the caller,
works out who they are and what they want, and then does one of four things:

- **takes a message**, which reaches your phone as a notification with a transcript and the recording
- **hangs up on spam** (warranty, "final notice", SEO pitches…) without bothering you at all
- **puts the call through** to a softphone app on your phone, when the caller qualifies
- **lets you decide**: a live notification shows the conversation as it happens, with **Take call** and **Hang up** buttons

Everything except the phone number runs on hardware you control: the AI
model, speech recognition, and the cloned voice it speaks with.

It's a personal project, shared as a working reference rather than a
product. Expect to adapt it.

## What callers experience

| Caller | What happens |
|---|---|
| Family and close friends (a contact group you choose) | Greeted by name. Put through if anything has gone wrong today, even if they play it down. |
| Any other saved contact | Greeted by name. Put through if they ask for you, say it's urgent, or are stuck waiting on you. Otherwise a message. |
| Unknown numbers | Asked who they are and why they're calling. Almost never put through (only a real emergency involving your family or home). |
| Spam and robocalls | Declined politely in the first exchange. No notification. Ever. |
| Allowlisted numbers | Ring your softphone straight away, no AI. |

Callers are never told that getting through is possible. The screener
doesn't offer it, and a code filter removes the offer if the model slips.

Other features: per-group greeting scripts with time of day and job titles
("Good morning, Doctor Rivera"); an away mode with its own greetings; an
optional second "business" number with its own rules; and a web call log
with every recording. Every screened call starts with "This call is
recorded."

## How it works

```mermaid
flowchart LR
    C[Caller] --> CAR[Your carrier<br/>forwards on no answer]
    CAR --> TX[Telnyx number]
    TX -->|SIP| AST[Asterisk]
    AST -->|AudioSocket| AVR[AVR core]
    AVR --> ASR[Speech-to-text<br/>Whisper, Vosk fallback]
    AVR --> SCR[Screener<br/>decides what to say and do]
    AVR --> TTS[Text-to-speech<br/>cloned voice, Piper fallback]
    SCR --> LLM[(Local LLM<br/>Ollama)]
    SCR --> CDV[(Your contacts<br/>CardDAV)]
    SCR --> NT[ntfy<br/>notifications]
    SCR -->|transfer| AST
    AST -->|rings| LP[Linphone on your phone<br/>over a VPN]
    NT --> PH[ntfy app on your phone]
```

The call path, step by step, is in [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md).

## Built from

Most of the heavy lifting is existing open-source software. This repository
is the part that connects them and makes the decisions.

| Piece | Project | License |
|---|---|---|
| Phone system | [Asterisk](https://www.asterisk.org/), via the [Agent Voice Response](https://github.com/agentvoiceresponse) image | GPLv2 |
| Audio bridge between the call and the AI | [AVR core](https://github.com/agentvoiceresponse/avr-core) | MIT |
| Speech-to-text | [faster-whisper](https://github.com/SYSTRAN/faster-whisper), with [Vosk](https://alphacephei.com/vosk/) as a local fallback | MIT / Apache 2.0 |
| AI model | any model behind an [Ollama](https://ollama.com/)-compatible API with structured output. Started on Qwen 3.5 9B; now Qwen4-35B-A3B (4-bit, IQ4R-V4) via a homelab LLM router, falling back to Ternary Bonsai 2 27B only when Qwen4 is full or down | varies |
| Cloned voice | [Chatterbox](https://github.com/resemble-ai/chatterbox) (Resemble AI), served over the [Wyoming protocol](https://github.com/rhasspy/wyoming) | MIT |
| Fallback voice | [Piper](https://github.com/rhasspy/piper) | MIT |
| Notifications | [ntfy](https://ntfy.sh/) | Apache 2.0 / GPLv2 |
| Softphone | [Linphone](https://www.linphone.org/) | GPLv3 |
| Phone number | [Telnyx](https://telnyx.com/) (paid service, about $1/month per number plus usage) | n/a |

What this repository adds:

- **`screener/`**: the brain. Caller tiers from your contacts, the AI conversation (structured `{say, action}` replies), spam detection, transfer and hang-up control, live notifications with Take call / Hang up buttons, re-transcription of messages left at hang-up, away mode, and the call log web page.
- **`tts-piper/`**: a speech router. Cached audio first (about 10 ms), then your cloned voice (about 0.7 s), then Piper. Fallback audio is never cached, so a GPU outage can't leave the wrong voice stuck in the cache.
- **`asr-whisper/`**: connects AVR to a Whisper server, falling back to Vosk one utterance at a time.
- **`asterisk/`**: the dialplan. It answers late so greetings never clip, records both sides plus a caller-only track, and falls back to plain voicemail if anything is down.

## What you need

- A Linux server with a **public IP** for SIP (a small cloud VM is fine: the AI does not run here).
- **GPUs for the AI**, on a machine the server can reach over a private network:
  - **Speech (Whisper and Chatterbox):** an NVIDIA card with about 6 GB free. The reference setup uses an RTX 3090.
  - **The LLM:** any hardware your model server supports, AMD included. The reference setup runs Qwen4-35B-A3B on a 32 GB AMD Radeon AI PRO R9700.
  - Both can share one card if it has the memory. Without GPUs, everything still works, but with a worse voice, rougher transcripts and no AI decisions. See [docs/HARDWARE.md](docs/HARDWARE.md).
- A **Telnyx** account and a phone number.
- A **carrier that supports conditional call forwarding** to an outside number, and a phone setting that sends callers not in your contacts straight to voicemail (this is what keeps spam off your phone).
- **Nextcloud** (or another CardDAV server, with a small change to `screener/contacts.py`) for your contacts and groups.
- A **domain name** for notifications and the Take call button.
- **WireGuard or Tailscale** between your phone and the server, so your softphone never registers over the open internet.

## Documentation

| Doc | What's in it |
|---|---|
| [docs/HARDWARE.md](docs/HARDWARE.md) | Server and GPU sizing with measured numbers, NVIDIA vs AMD, choosing and serving the LLM, running without a GPU, costs |
| [docs/SETUP.md](docs/SETUP.md) | Step by step: GPU services, server, Telnyx, firewall, notifications, phone, carrier forwarding, testing |
| [docs/HOW-IT-WORKS.md](docs/HOW-IT-WORKS.md) | The call path, how decisions are made, safety filters, what happens when something fails |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every setting and config file: greetings, tiers, prompt, away mode, allowlist |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Status checks, logs, recordings, updates, and the gotchas we hit |

## Repository layout

```
docker-compose.yml     all services
.env.example           every setting, copy to .env
screener/              the brain (app.py), contacts sync, call log
tts-piper/             text-to-speech router
asr-whisper/           speech-to-text connector
asr-vosk/, avr-core/   upstream images plus security updates
asterisk/              dialplan and config templates
config/                prompt, greetings, allowlist, lists (all re-read live)
config/examples/       nginx, firewall, fail2ban and cron examples for the host
scripts/               config rendering, model download, sound rendering, status
docs/                  everything above
```

## Limits worth knowing

- **Caller ID can be faked.** Anyone who spoofs a family member's number gets family treatment, including any away-message details. Keep sensitive information out of greetings.
- **The AI can be talked into things.** The rules are strict and there are code-level filters, but a convincing liar with an "emergency" may still get put through. The worst case is that your phone rings.
- **Your carrier decides what gets forwarded.** Conditional forwarding behaves differently across carriers and plans. Test every case (busy, no answer, phone off) before you rely on it.
- **Publishing the prompt publishes the rules.** If you run this, consider changing `config/screening-prompt.txt` from the sample.

## Before you run this

- **Recording laws.** The screener records every call. US federal law and
  most states need only one party's consent, but Florida, California and
  several others generally need everyone's, as do many countries. With
  voicemail, the greeting and beep tell people they're being recorded;
  someone chatting with a bot may not realise. So every screened call starts
  with "This call is recorded." (`data/sounds/recorded.wav`). Keep it, or
  remove `MixMonitor` from the dialplan, which also turns off the call log
  and the after-call transcription. This isn't legal advice.
- **Caller ID can be faked.** Don't let the bot give out phone numbers,
  addresses or other private information because the caller ID matches a
  contact: anyone who knows one friend's number could collect the rest. This
  project only uses caller ID to decide whose call is worth putting through
  to you, and every such call notifies you first. It never uses caller ID to
  give out data, and a guard in the code drops any reply containing a phone
  number the caller didn't say first.
- **Cloned voices.** Only clone your own voice, or one you have permission to use.
- **Emergencies.** This sits in front of your personal number. Calls you
  miss go to an AI, so make sure the people who might need you urgently are
  in your family group, and test that they actually get through.

## Aside: letting your carrier host the AI

Telnyx (and similar carriers) sell hosted voice AI agents: speech-to-text, a
cloned or stock voice, turn-taking and an LLM, all running next to their phone
network, with call transfers and webhook "tools" that can call your own code.
At the time of writing that's roughly $0.05–0.06 a minute on top of normal
call charges; check the carrier's current pricing. The reference setup takes
about 110–190 billed minutes a month, so that's around $6–11 a month, less
than the GPU share this project uses (about 6 GB of an RTX 3090) would cost
if you bought hardware just for it.

Why this project doesn't: every call's audio, transcript and contact lookup
would be processed by the carrier instead of your own hardware, the custom
rules here (tiers, guards, the notification buttons, the call log) would have
to be rebuilt as webhook tools, and you'd be tied to one carrier. In exchange
you'd get no GPU to run, no homelab outages, and possibly better voices. If
you already have a GPU running other models, self-hosting costs almost
nothing extra; if you don't, the hosted route is cheaper and simpler.

## License

MIT, see [LICENSE](LICENSE). Upstream projects keep their own licenses.
