# Operations

## Day to day

```bash
scripts/status.sh                                  # services, GPU services, softphone, last 10 calls, disk
docker logs -f callscreen-screener-1               # every decision, per call
docker logs -f callscreen-asterisk-1               # SIP and dialplan
docker exec callscreen-asterisk-1 asterisk -rx "core show channels"   # calls in progress
```

The screener log prints one line per event, prefixed with the call ID:
start (tier, mode), each turn's action, transfers, hang-ups, notifications,
and any fallback ("starting DEGRADED", "removed offer to connect").

## Where things are kept

| Path | Contents | Retention |
|---|---|---|
| `data/calls/<id>.json` | one record per call: caller, contact, tier, turns, decision, message text | kept (small) |
| `data/calls/<id>.wav`, `<id>-caller.wav` | both sides mixed, and caller only | 30 days (cron) |
| `data/vm/` | voicemail-fallback recordings | 30 days (cron) |
| `data/tts-cache/` | rendered fixed lines | until the voice changes |
| `data/sounds/` | greetings Asterisk plays (`dyn/` = per contact) | until the voice changes |
| `data/calls/contacts-cache.json` | last good contact sync | replaced hourly |
| `data/log/security` | Asterisk security events (for fail2ban) | rotate with logrotate |

Install the cron examples from `config/examples/` into `/etc/cron.d/`. One
prunes recordings after 30 days; the other renders greetings nightly.
Container logs are capped at 10 MB × 3 per service.

## Updating

Images are pinned in `docker-compose.yml`. Asterisk, AVR core and Vosk are
built from the upstream images plus distribution security updates. To pick
up new fixes:

```bash
docker compose -p callscreen build --pull asterisk avr-core asr-vosk
docker compose -p callscreen up -d
```

When you bump an upstream version, read its release notes for changes to
AudioSocket or the connector APIs. Then call the number once, and stop
`avr-core` to check that the voicemail fallback still works.

## Gotchas we hit

These cost real time; they're here so they don't cost yours.

**Asterisk and Docker**
- **Single-file bind mounts pin the file.** Most editors replace a file
  rather than rewrite it, and the container keeps seeing the old one. For
  `extensions.conf`, write in place (for example `cat new > extensions.conf`),
  then `asterisk -rx "dialplan reload"`. For the other mounted configs,
  recreate the container: `docker compose -p callscreen up -d --force-recreate asterisk`.
  Recreating drops the softphone's registration until it re-registers (up to a minute).
- **`AudioSocket()` that can't connect kills the call** without running
  the rest of the dialplan. Wrap it in `TryExec()`, or the voicemail
  fallback never runs.
- **The AVR Asterisk image has no CA certificates,** so HTTPS from inside it
  fails (curl exit 77). The compose file mounts the host's `/etc/ssl/certs`.
- **The AVR Asterisk image's voicemail module is disabled,** so the fallback uses `Record()`.

**Speech and AI**
- **Live speech-to-text loses the last thing a caller says before hanging up.**
  AVR closes the call before the final utterance is transcribed. That's why
  the screener re-transcribes the caller-only recording after every call.
- **Whisper invents words from silence** ("Thank you.", "Next speaker.").
  Both the live and batch paths filter these.
- **Small models are too polite to telemarketers.** Without the spam-word
  nudge they ask follow-up questions instead of ending the call.
- **One shared prompt for all tiers leaks.** Stranger rules made contacts
  fail. Each tier's rules now go only to that tier's callers.
- **Models offer things you didn't ask for.** For example, "Want me to take a
  message or connect you?" The offer filter catches these in code.

**Services**
- **Nextcloud (some configurations) returns empty bodies over HTTP/2.**
  `contacts.py` uses httpx, which defaults to HTTP/1.1. Keep it that way.
- **Chatterbox output is about 12 dB quieter than Piper.** `CB_GAIN` evens it out.
- **Never cache fallback audio.** If the GPU box blips while a greeting is
  first rendered, a cached Piper version would play to that contact forever.
  The text-to-speech router marks which engine produced audio, and only
  Chatterbox audio is cached.

**Telnyx**
- **API filters use brackets** (`filter[...]`). Use `curl -g`, or curl
  silently drops them.
- **Trial accounts:** see the Telnyx section of [SETUP.md](SETUP.md).

**Network and phone**
- **Buttons need a public HTTPS path.** The phone's network may not reach
  the server's private address over TCP even when SIP over UDP works. That's
  why the Take call / Hang up buttons go through nginx, not the VPN.
- **Android "block connections without VPN" with a split-tunnel VPN**
  (such as Tailscale) blocks everything outside the VPN. Turn it off if you
  use it.

## Removing it

```bash
docker compose -p callscreen down -v
rm -f /etc/cron.d/callscreen-*            # if installed
# remove the nginx site, fail2ban jail and firewall rules you added
# Telnyx: release the number and delete the connection
# Carrier: dial ##004# to cancel forwarding
rm -rf /opt/callscreen
```
