'use strict';
/**
 * Whisper ASR connector for AVR (2026-10-07). Drop-in replacement for the Vosk
 * connector: POST /speech-to-text-stream with a streamed body of raw 8 kHz
 * 16-bit mono PCM; each recognized utterance is written to the response as text.
 *
 * Utterances are cut with a simple energy VAD (speech, then ~700 ms of silence)
 * and sent to faster-whisper large-v3-turbo on a GPU box over the Wyoming
 * protocol. The same audio is also streamed to the old Vosk connector; its text
 * is used only for utterances where Whisper fails, so a GPU-box outage degrades
 * accuracy instead of making calls deaf. No dependencies.
 */
const http = require('http');
const net = require('net');

const PORT = parseInt(process.env.PORT || '6010', 10);
const WYOMING_HOST = process.env.WYOMING_HOST || 'whisper';
const WYOMING_PORT = parseInt(process.env.WYOMING_PORT || '10300', 10);
const VOSK_URL = process.env.VOSK_URL || '';           // fallback, e.g. http://asr-vosk:6010/speech-to-text-stream
const RATE = 8000;
const FRAME = 160;                                     // 20 ms of 8 kHz samples
const END_SILENCE_MS = parseInt(process.env.END_SILENCE_MS || '700', 10);
const MIN_SPEECH_MS = 250;
const MAX_UTTERANCE_MS = 15000;
const PREROLL_FRAMES = 10;                             // keep 200 ms before speech starts
const WHISPER_TIMEOUT_MS = 6000;

// Whisper invents these from line noise or silence.
const HALLUCINATIONS = /^(thank you\.?|thanks( for watching)?\.?|you\.?|bye\.?|\.+|okay\.?|so\.?|uh\.?|um\.?|next speaker\.?)$/i;

function rms(buf, off) {
  let sum = 0;
  for (let i = 0; i < FRAME; i++) {
    const s = buf.readInt16LE(off + i * 2);
    sum += s * s;
  }
  return Math.sqrt(sum / FRAME);
}

// ---- Wyoming client: one connection per utterance ----
function wyomingTranscribe(pcm) {
  return new Promise((resolve, reject) => {
    const sock = net.createConnection({ host: WYOMING_HOST, port: WYOMING_PORT });
    let buf = Buffer.alloc(0);
    let done = false;
    const finish = (err, text) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      sock.destroy();
      err ? reject(err) : resolve(text);
    };
    const timer = setTimeout(() => finish(new Error('whisper timeout')), WHISPER_TIMEOUT_MS);
    const send = (type, data, payload) => {
      const body = Buffer.from(JSON.stringify(data || {}));
      const hdr = { type, data_length: body.length };
      if (payload) hdr.payload_length = payload.length;
      sock.write(Buffer.concat([Buffer.from(JSON.stringify(hdr) + '\n'), body, payload || Buffer.alloc(0)]));
    };
    sock.on('connect', () => {
      const fmt = { rate: RATE, width: 2, channels: 1 };
      send('transcribe', { language: 'en' });
      send('audio-start', fmt);
      for (let i = 0; i < pcm.length; i += 3200) send('audio-chunk', fmt, pcm.subarray(i, i + 3200));
      send('audio-stop', {});
    });
    sock.on('data', chunk => {
      buf = Buffer.concat([buf, chunk]);
      for (;;) {
        const nl = buf.indexOf(10);
        if (nl < 0) return;
        const hdr = JSON.parse(buf.subarray(0, nl).toString());
        const dl = hdr.data_length || 0, pl = hdr.payload_length || 0;
        if (buf.length < nl + 1 + dl + pl) return;
        const data = dl ? JSON.parse(buf.subarray(nl + 1, nl + 1 + dl).toString()) : (hdr.data || {});
        buf = buf.subarray(nl + 1 + dl + pl);
        if (hdr.type === 'transcript') return finish(null, (data.text || '').trim());
      }
    });
    sock.on('error', err => finish(err));
    sock.on('close', () => finish(new Error('whisper closed without a transcript')));
  });
}

function handleStream(req, res) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', Connection: 'keep-alive' });
  const id = Math.random().toString(36).slice(2, 8);

  // Vosk in parallel, for fallback text only.
  const voskText = [];
  let vosk = null;
  if (VOSK_URL) {
    vosk = http.request(VOSK_URL, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' } }, vres => {
      vres.on('data', d => { const t = d.toString().trim(); if (t) voskText.push(t); });
    });
    vosk.on('error', err => { console.error(`[${id}] vosk fallback unavailable: ${err.message}`); vosk = null; });
  }

  let pending = Buffer.alloc(0);           // incoming bytes not yet framed
  const preroll = [];
  let speech = [];                         // frames of the current utterance
  let inSpeech = false, voiced = 0, silent = 0;
  let noise = 300;                         // adaptive noise floor (RMS)
  let queue = Promise.resolve();           // keep utterances in order

  const emit = (pcm, why) => {
    queue = queue.then(async () => {
      const fallbackFrom = voskText.length;
      try {
        const t0 = Date.now();
        const text = await wyomingTranscribe(pcm);
        voskText.splice(0, voskText.length);          // Whisper won; drop Vosk's version
        if (!text || HALLUCINATIONS.test(text)) {
          console.log(`[${id}] whisper ${Date.now() - t0}ms (${why}): dropped "${text}"`);
          return;
        }
        console.log(`[${id}] whisper ${Date.now() - t0}ms (${why}): ${text}`);
        if (!res.writableEnded) res.write(text);
      } catch (err) {
        // wait briefly for Vosk to finish the same utterance, then use whatever it has
        await new Promise(r => setTimeout(r, 600));
        const text = voskText.splice(0, voskText.length).join(' ').trim();
        console.error(`[${id}] whisper failed (${err.message}); vosk fallback: "${text}" (from ${fallbackFrom})`);
        if (text && !res.writableEnded) res.write(text);
      }
    });
  };

  const flush = why => {
    const ms = speech.length * 20;
    if (inSpeech && ms - silent * 20 >= MIN_SPEECH_MS) emit(Buffer.concat(speech), why);
    speech = []; inSpeech = false; voiced = 0; silent = 0;
  };

  req.on('data', chunk => {
    if (vosk) vosk.write(chunk);
    pending = Buffer.concat([pending, chunk]);
    const usable = pending.length - (pending.length % (FRAME * 2));
    for (let off = 0; off < usable; off += FRAME * 2) {
      const frame = pending.subarray(off, off + FRAME * 2);
      const level = rms(pending, off);
      const threshold = Math.max(400, noise * 2.5);
      const loud = level > threshold;
      if (!inSpeech) {
        noise = loud ? noise : noise * 0.95 + level * 0.05;
        preroll.push(frame);
        if (preroll.length > PREROLL_FRAMES) preroll.shift();
        voiced = loud ? voiced + 1 : 0;
        if (voiced >= 3) { inSpeech = true; speech = preroll.splice(0); silent = 0; }
      } else {
        speech.push(frame);
        silent = loud ? 0 : silent + 1;
        if (silent * 20 >= END_SILENCE_MS) flush('pause');
        else if (speech.length * 20 >= MAX_UTTERANCE_MS) flush('max length');
      }
    }
    pending = pending.subarray(usable);
  });
  req.on('end', () => {
    flush('stream end');
    if (vosk) vosk.end();
    queue.then(() => res.end());
  });
  req.on('error', err => { console.error(`[${id}] audio stream error: ${err.message}`); if (vosk) vosk.destroy(); });
}

http.createServer((req, res) => {
  if (req.method === 'GET' && req.url === '/health') { res.writeHead(200); return res.end('ok'); }
  if (req.method === 'POST' && req.url === '/speech-to-text-stream') return handleStream(req, res);
  res.writeHead(404); res.end();
}).listen(PORT, () => console.log(`Whisper ASR connector on ${PORT} -> ${WYOMING_HOST}:${WYOMING_PORT}; vosk fallback ${VOSK_URL || 'off'}`));
