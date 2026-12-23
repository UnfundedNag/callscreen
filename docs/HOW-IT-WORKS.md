# How it works

## The path of one call

1. **Someone calls your cell and you don't answer.** Your carrier's
   conditional call forwarding (busy, no answer, unreachable) sends the call
   to your Telnyx number. Calls you answer never touch any of this.
2. **Telnyx sends the call to your server over SIP.** Asterisk accepts calls
   only from Telnyx's signaling IPs (`TRUNK_MATCH`), and the host firewall
   should allow only those IPs as well.
3. **Asterisk asks the screener who this is.** Before answering, the
   dialplan calls `POST /call-start` with the caller ID and the dialed
   number. The screener looks the number up in your contacts and replies
   with one of:
   - `allow`: the number is on the allowlist. Ring your softphone straight away.
   - `dyn/<hash>`: a saved contact. Play their personal greeting (rendered once in your cloned voice, then cached).
   - `greet-generic` / `greet-business` / `greet-contact`: a stock greeting.
   - anything else, or no reply: the screener is down. Go to plain voicemail.

   While a new personal greeting is being rendered (1–2 seconds the first
   time), the caller hears normal ringing, never silence.
4. **Asterisk answers, plays the greeting and starts recording.** It
   records a mix of both sides (for the call log) and a separate
   caller-only track (for re-transcription later).
5. **The conversation runs through AVR.** Asterisk streams the audio to AVR
   core over AudioSocket. AVR sends the caller's speech to the
   speech-to-text service, passes the text to the screener
   (`POST /prompt-stream`), and speaks the screener's reply through the
   text-to-speech service. Live speech-to-text is Whisper on the GPU box;
   if Whisper fails on an utterance, Vosk on the server handles that one.
6. **The screener decides, every turn.** It sends the conversation to the
   LLM with instructions for this caller's tier, and the model must reply
   with JSON: `{"say": "...", "action": "continue | take_message | hangup_spam | transfer"}`.
   Code then checks the decision (see "Safety filters" below).
7. **The call ends in one of four ways:**
   - **Message:** the screener invites a message, waits for it, and says goodbye.
   - **Spam:** one polite decline sentence, then the screener hangs up through Asterisk's ARI.
   - **Transfer:** once the "connecting you" line has been spoken, the screener moves the call (AMI Redirect) to the `to-owner` dialplan context, which rings your softphone for 25 seconds. No answer means the caller goes to voicemail.
   - **You take over:** you tap **Take call** in the notification. The caller hears "One moment, I'm connecting you" and your softphone rings.
8. **After the call:** the screener re-transcribes the caller-only
   recording with Whisper. Live speech-to-text loses whatever a caller
   says just before hanging up, which is exactly how people leave
   voicemail-style messages. If the recording contains more than the live
   transcript, the recording wins. Then it saves a JSON record and sends a
   summary notification with a link to the recording.

## Who gets through

Each caller's instructions contain **only their own tier's rules**. In
testing, putting all the rules in one shared prompt made the model apply
stranger rules to contacts.

| Tier | Decided by | Put through when |
|---|---|---|
| Family and close friends | contact is in a group listed in `FAMILY_GROUPS` | anything has gone wrong today (car trouble, sick, at the hospital, locked out, problem at the house), even if played down, or any reason a contact qualifies |
| Saved contacts | caller ID matches any contact | they ask for you, refuse the assistant, say it's urgent, or are stuck waiting on you right now |
| Business line | call came in on `TELNYX_DID_BUSINESS` | an existing client with an urgent production problem |
| Strangers | everyone else | only an official (hospital, police, fire) reporting an emergency with your family or home, happening now. Add your own cases in `STRANGER_CONTEXT` |

Contacts are greeted by name and are never asked who they are. Strangers
get two questions at most (who, and why) before the screener acts.

## Safety filters (code, not prompt)

The model is good but not reliable, so the screener enforces the
important rules in code:

- **Spam never notifies you.** Once a call is classified as spam, no
  notification goes out, and none that was waiting goes out either.
- **Spam words nudge the model.** A regex (`SPAM_WORDS`: warranty, IRS,
  solar, Medicare…) adds an instruction to decline in the same turn,
  because small models are too polite to telemarketers.
- **Saved contacts are never hung up on as spam.** That action is
  downgraded to taking a message.
- **Alert systems are never put through.** Contacts listed in
  `config/automated-callers.txt`, and any recording that announces itself
  as an automated or emergency message, are always taken as a message.
- **No offers to connect.** If the reply isn't a transfer, any sentence
  offering to connect the caller or "try to reach" you is removed before
  it's spoken.
- **No phone numbers out.** Any reply containing a phone number the caller
  didn't say first is replaced with "I can't give out phone numbers". Caller
  ID is easy to fake, so it never unlocks information, only a better chance
  of being put through.
- **Turn limit.** After six caller turns the screener wraps up with a message.

## Notifications

Notifications go to your own ntfy server, so call details never leave
your infrastructure.

- **First exchange:** a high-priority "Live:" notification with the
  caller's name or number, what they said, and **Take call** /
  **Hang up** buttons. The buttons POST to a public HTTPS URL with a
  per-call token. They work from any network, and only that exact path is
  exposed.
- **Later exchanges:** one quiet "So far:" notification that updates in
  place (ntfy `sequence_id`) rather than buzzing again.
- **End of call:** a summary with the classification, the message
  transcript, and a "Play recording" link to the call log.
- **Voicemail fallback:** if the screener is down, Asterisk itself pushes
  the voicemail recording as an attachment.

After the screener says goodbye to a saved contact, the line stays open for
20 seconds (`CONTACT_HANGUP_GRACE`), so you still have time to tap Take
call. Taking the call cancels the pending hang-up.

## When something fails

Every rung ends with the caller able to leave a message and you getting a
notification:

1. **LLM unreachable:** a scripted screener (fixed questions, keyword spam
   detection) runs that call. The screener checks the LLM at call start and
   switches mid-call if it fails.
2. **Chatterbox unreachable:** Piper speaks instead (a different voice).
3. **Whisper unreachable:** Vosk transcribes.
4. **Screener down:** `/call-start` fails, so the call goes to plain voicemail.
5. **AVR down:** the AudioSocket connection fails. The dialplan uses
   `TryExec` so the call survives and goes to voicemail.
6. **You don't answer a transfer:** voicemail after 25 seconds.
7. **Never forwards back to your cell.** Your cell forwards here, so that
   would be a loop.

## Latency

Measured on the reference setup ([HARDWARE.md](HARDWARE.md)):

| Step | Time |
|---|---|
| Full LLM reply (Qwen4-35B-A3B 4-bit on an AMD R9700, `think: false`) | about 0.3 s |
| First LLM token, earlier setup (Qwen 3.5 9B on the RTX 3090) | 0.4–0.5 s |
| Chatterbox first audio (streaming over Wyoming) | about 0.7 s |
| Cached line (greetings, fixed phrases) | about 10 ms |
| Piper fallback first audio | about 0.2–0.3 s |
