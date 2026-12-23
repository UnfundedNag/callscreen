# Setup

Allow an afternoon, plus however long your phone carrier takes. The order
matters: each step can be tested before you move on.

**Three machines are involved:**

| Machine | Runs | Needs |
|---|---|---|
| **Server** | Asterisk, AVR, the screener, speech routers, ntfy, nginx | Docker, a public IP, ports 5060/udp and 10000–10199/udp reachable by Telnyx |
| **GPU box(es)** | the LLM, Whisper, Chatterbox | Whisper and Chatterbox: NVIDIA, about 6 GB. The LLM: any GPU your model server supports, AMD included. One machine or several, reachable from the server over a private network. Sizing: [HARDWARE.md](HARDWARE.md) |
| **Your phone** | Linphone, the ntfy app, a VPN client | Reaches the server over the VPN |

The server and GPU box can be the same machine if it has a GPU and a
public IP. In that case, point the settings at `127.0.0.1` or the Docker
host address instead.

---

## 1. Private network

The server must reach the GPU box, and your phone must reach the server,
without going over the open internet. Ollama has no authentication, and
your softphone's SIP login shouldn't be exposed publicly.

Use **WireGuard** or **Tailscale**. Note the server's private address (for
example `10.99.0.1`) and the GPU box's (for example `10.99.0.2`). You'll
use them below.

## 2. GPU box

### The LLM

The simplest option is [Ollama](https://ollama.com/download), on NVIDIA,
AMD or Apple hardware:

```bash
ollama pull qwen3.5:9b        # small starting point; see docs/HARDWARE.md for larger models
```

Make Ollama listen on the private address (`OLLAMA_HOST=10.99.0.2:11434`
in its service environment), and firewall port 11434 to the private network:
Ollama has no authentication.

The screener talks to Ollama's **native** API (`/api/chat` with a JSON
schema and `think: false`), not the OpenAI-style `/v1` route. Qwen models
"think" before answering, and through `/v1` that reasoning can't be turned
off, which adds seconds of silence to every reply. With another server
(llama.cpp, vLLM…) you need a small proxy that speaks the Ollama API.
[HARDWARE.md](HARDWARE.md) covers the exact requirements and how to choose
a model.

Set `LLM_MODEL` to one specific model name, or to a router name that fails
over to a second model. [HARDWARE.md](HARDWARE.md) covers the trade-off.

### Whisper (speech-to-text)

Run a [Wyoming](https://github.com/rhasspy/wyoming) faster-whisper server on
port 10300, with a CUDA (NVIDIA) build and the `large-v3-turbo` model if you have the
VRAM (`small` or `medium` also work, with somewhat less accuracy). The
upstream project is
[wyoming-faster-whisper](https://github.com/rhasspy/wyoming-faster-whisper).
Set `WHISPER_HOST` in `.env` to the GPU box's private address.

If Whisper is down, the server's local Vosk model takes over, so calls still work.

### Chatterbox (the cloned voice), optional

The text-to-speech router talks to Chatterbox over the Wyoming protocol on
port 10200. The original setup used a community Wyoming wrapper around
Chatterbox-Turbo that streams audio as it's generated. Any Wyoming TTS
server that returns 16-bit PCM should work.

- Skip it and leave `CHATTERBOX_HOST` empty to use Piper's stock voice for everything.
- Upstream Chatterbox has had a GPU memory leak. Restarting the service nightly keeps it in check.

## 3. Server

```bash
git clone <this repo> /opt/callscreen && cd /opt/callscreen
cp .env.example .env && chmod 600 .env
$EDITOR .env                      # your name, private addresses, domain (see docs/CONFIGURATION.md)
scripts/fetch-models.sh           # Vosk + Piper models into models/ (~100 MB)
scripts/render-config.sh          # generates secrets, renders Asterisk config into asterisk/conf/
docker compose -p callscreen up -d --build
curl -s http://127.0.0.1:6002/health
```

`/health` should return `{"status":"ok",...}`. Then, once the `tts`
container has had about a minute to render the fixed lines:

```bash
scripts/render-sounds.sh          # greeting WAVs Asterisk plays before the AI joins
```

Re-run `render-sounds.sh` whenever you change `OWNER_NAME`, the business
name or the voice. It reads the cached audio, so make sure the `tts`
container is running first.

**Docker network:** the stack uses a fixed bridge subnet, `10.213.99.0/24`,
because Asterisk (on the host network) and the firewall refer to it. If that
range is taken on your server, change it in `docker-compose.yml`,
`asterisk/static/http.conf`, `asterisk/templates/manager.conf.tmpl`, and the
`AMI_HOST` / `ARI_URL` / `INTERNAL_NETS` values.

## 4. Telnyx

1. Sign up at [telnyx.com](https://telnyx.com), complete identity verification, and add $10 of credit.
   - **Trial accounts can only receive calls from numbers you've verified.**
   - **Trial calls from unverified numbers fail instantly** with a busy signal and leave no record on Telnyx's side. Upgrade before real use.
2. Buy a local number (about $1/month). Callers never see it, since your cell forwards to it, so the area code doesn't matter.
3. Create a **SIP connection** of type **IP address** (not credentials):
   - Authorized IP: your server's public IP, port 5060, UDP.
   - Codec: G.711 µ-law only (the stack uses `ulaw` end to end).
4. Assign the number to the connection.
5. Put the number in `.env` as `TELNYX_DID` (and the second number as
   `TELNYX_DID_BUSINESS` if you have one).

**Test:** call the Telnyx number directly from another phone. You should
hear the generic greeting and be able to talk to the screener.

**Where calls come from:** Telnyx sends calls from its US addresses
`192.76.120.14` and the `192.76.120.128/26` and `192.76.120.192/27` pools.
These are not the addresses `sip.telnyx.com` lists first. `TRUNK_MATCH` and
the firewall must include them.

## 5. Firewall

Only Telnyx should reach SIP and media on the public interface:

- 5060/udp from Telnyx signaling IPs
- 10000–10199/udp (RTP) from Telnyx media ranges
- both, plus nothing else, from your VPN

`config/examples/firewall-telnyx.sh` has UFW rules with Telnyx's ranges as
of 2026. Check them against [sip.telnyx.com](https://sip.telnyx.com/)
before applying. On a cloud VM, set the same rules in the provider's
security group too. `config/examples/fail2ban-callscreen.conf` adds a
fail2ban jail on Asterisk's security log as a second layer.

AMI (5038) and ARI (8088) listen only on the Docker bridge address and must
never be public.

## 6. Notifications (ntfy) and the public URL

1. Point a DNS name (for example `ntfy.example.com`) at the server.
2. Install `config/examples/nginx-ntfy.conf` as an nginx site, replacing the
   host name, then get a certificate with `certbot --nginx`.
   - It proxies ntfy and the call log.
   - It also proxies **exactly one** screener path, `POST /call/<uuid>/action`, for the buttons.
   - Never proxy anything else to port 6002: the screener trusts requests from the Docker bridge as internal.
3. Set `base-url` in `config/ntfy/server.yml`, then create users:

```bash
docker exec -it callscreen-ntfy-1 ntfy user add --role=admin you
docker exec -it callscreen-ntfy-1 ntfy user add screener
docker exec -it callscreen-ntfy-1 ntfy access screener callscreen write-only
docker exec -it callscreen-ntfy-1 ntfy token add screener     # -> NTFY_TOKEN in .env
```

4. Set `OPERATOR_BASE=https://ntfy.example.com` in `.env` and run
   `docker compose -p callscreen up -d`.

**Call log (optional):** `calllog` serves every call and recording at
`/calls/`. It refuses requests that don't carry a forward-auth username
header (`X-authentik-username`). The nginx example uses
[Authentik](https://goauthentik.io/). Any SSO proxy that sets that header
works. Then set `CALLLOG_BASE=https://ntfy.example.com/calls`.

## 7. Contacts

In Nextcloud, create a user (for example `screener`) and share your address
book with it read-only. Set the `CARDDAV_*` values. The book name is the last
part of the address book's DAV URL. Put your closest people in a group named
like `FAMILY_GROUPS` (default `FnF`). Then restart the screener and check
the logs:

```bash
docker compose -p callscreen restart screener
docker logs callscreen-screener-1 2>&1 | grep contacts     # "synced N numbers"
```

## 8. Your phone

**VPN:** connect the phone to the same WireGuard or Tailscale network, so it
can reach the server's private address.

**Linphone** (F-Droid or the app stores). Add a SIP account, skipping the
Linphone-account assistant:

| Setting | Value |
|---|---|
| Username | `owner` |
| Password | `SOFTPHONE_SIP_PASSWORD` from the server's `.env` |
| Domain / SIP server | the server's **private** VPN address |
| Transport | UDP, port 5060 |

Turn off battery optimization for Linphone (and allow it to run in the
background), or the registration lapses and transfers go to voicemail.
Check on the server:

```bash
docker exec callscreen-asterisk-1 asterisk -rx "pjsip show contacts"    # owner/... Avail
```

**ntfy app:** set the server to `https://ntfy.example.com`, log in as your
admin user, subscribe to `callscreen`, and turn off battery optimization.

## 9. Carrier forwarding

Forward your cell to the Telnyx number **only when you don't answer**, so
answered calls never touch the screener. On most GSM carriers, dial from the
phone:

| Code | Forwards when |
|---|---|
| `**004*+15555550100#` | all three below, in one code |
| `**67*+15555550100#` | busy or declined |
| `**61*+15555550100#` | not answered |
| `**62*+15555550100#` | phone off or unreachable |
| `##004#` | cancels all conditional forwarding |

Carriers differ:

- Some prepaid carriers and MVNOs don't support these codes at all. Their
  phone settings also fail with "network or SIM card error".
- **"Registration successful" doesn't prove calls will be forwarded.** On
  one major US carrier, forwarding was registered but not active on the
  line until support enabled it.

**Test every case:**
- Decline a call (busy).
- Ignore one (no answer).
- Turn on airplane mode, then call from another phone (unreachable).

Each one should reach the screener.

### Send unknown callers straight to the screener

This is the setting that stops spam: **turn on your phone's option to send
calls from numbers that aren't in your contacts straight to voicemail.** Your
phone never rings for them; the carrier forwards them to the screener (as a
declined or unanswered call), and robocallers that wait in silence for a
person get nothing back. Saved contacts still ring your phone as usual, and
reach the screener only when you don't pick up.

- **iPhone:** Settings → Apps → Phone → Silence Unknown Callers.
- **Android:** the name and place vary by phone and dialer app. Look for an
  option that silences, declines or sends to voicemail calls from numbers
  not in your contacts.

Test it: call from a number that isn't saved. Your phone shouldn't ring, and
the screener should answer.

## 10. Final checks

```bash
scripts/status.sh
```

- Call from a number that isn't in your contacts. Make a spam pitch ("calling about your car's extended warranty"). The call should end within one exchange, with no notification.
- Call again and leave a normal message. You should get a summary notification.
- Call from a saved contact and say it's urgent. Linphone should ring.
- During a call, tap **Take call**. You'll hear "One moment, I'm connecting you", and Linphone rings.
- Stop AVR (`docker stop callscreen-avr-core-1`) and call. You should get plain voicemail and a notification with the recording. Start it again afterwards.
