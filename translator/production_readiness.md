# Production-readiness — what the demo skips

The demo in `python/` and `typescript/` shows the happy path. Shipping this on a handheld device used in spotty cell coverage by non-technical end-users needs more. The sketches below are the four things I'd insist on before EAGLE TRANSLATOR flips this on for real customers.

---

## 1. Ephemeral tokens

The demo uses `ASSEMBLYAI_API_KEY` directly. **Never do this on a fielded device.** Anyone who jailbreaks one unit gets a long-lived key to your entire account.

Pattern: a tiny EAGLE TRANSLATOR backend mints short-lived tokens; the device asks for one before each session.

```python
# eagle_translator backend (Flask/FastAPI/whatever) — runs in EAGLE TRANSLATOR's cloud, NOT on device
import httpx, os

ASSEMBLYAI_MASTER_KEY = os.environ["ASSEMBLYAI_API_KEY"]

async def issue_streaming_token(device_id: str) -> dict:
    # Optional: enforce device_id allowlist, rate-limit per device, etc.
    async with httpx.AsyncClient() as c:
        r = await c.post(
            "https://streaming.assemblyai.com/v3/token",
            headers={"Authorization": ASSEMBLYAI_MASTER_KEY},
            params={"expires_in_seconds": 60},
        )
        r.raise_for_status()
        return r.json()  # {"token": "...", "expires_at": ...}
```

```python
# device-side translator.py change — connect with the ephemeral token, not the master key
async def _stt_session(self) -> None:
    token = await self._fetch_token_from_backend()      # short-lived, ~60s TTL
    url = f"{ASSEMBLYAI_WS_URL}&token={token}"          # token goes on URL, not header
    async with websockets.connect(url) as ws:
        ...
```

Why this matters specifically for EAGLE TRANSLATOR:
- Firmware extraction is realistic for a consumer device — assume the master key would leak.
- A 60s token leak via packet capture is bounded: an attacker can finish that one conversation, nothing more.
- Lets EAGLE TRANSLATOR rotate their master key without touching firmware.
- Per-device throttling and revocation become possible.

---

## 2. Reconnect with audio replay

WS connections drop on cell handoff. They drop on session auto-expire (4 h). They drop on transient backbone glitches. ~0.1–0.3% of streams will drop on you at scale. The demo just dies; production has to resume.

```python
# device-side — keep a short ring buffer of the most recent audio so we can replay
# enough on reconnect that the next utterance isn't truncated.

from collections import deque
REPLAY_MS = 500          # replay last 500 ms of audio on reconnect
REPLAY_BYTES = REPLAY_MS * SAMPLE_RATE * 2 // 1000   # 2 bytes/sample at 16-bit

class TranslatorPipeline:
    def __init__(self, cfg):
        ...
        self.replay_buf = deque(maxlen=REPLAY_BYTES)

    async def _send_audio(self, ws):
        loop = asyncio.get_running_loop()
        while not self.stop.is_set():
            chunk = await loop.run_in_executor(None, self.audio_in.get)
            self.replay_buf.extend(chunk)
            await ws.send(chunk)

    async def run_with_reconnect(self):
        backoff = 1.0
        while not self.stop.is_set():
            try:
                await self._stt_session(initial_replay=bytes(self.replay_buf))
                backoff = 1.0                  # successful session — reset backoff
            except (ConnectionClosed, OSError) as e:
                print(f"[STT] disconnected ({e}); retrying in {backoff:.1f}s")
                await asyncio.sleep(backoff + random.uniform(0, 0.3))   # jitter
                backoff = min(backoff * 2, 30.0)
```

Why this matters specifically for EAGLE TRANSLATOR:
- Mid-conversation drops will be a top user complaint if not handled.
- On the device, this is the difference between "magical" and "useless on the subway".
- The replay window should be small (~500 ms) so reconnect doesn't double-transcribe full utterances.

---

## 3. Real speaker playback

Demo writes TTS audio to `/tmp/eagle_translator_out.mp3`. Device needs to play it through the speaker as bytes arrive, not after-the-fact.

```python
# device-side — stream TTS into ffplay (or, on real firmware, the audio driver)
import subprocess

async def _speak(self, text: str) -> None:
    proc = subprocess.Popen(
        ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-i", "pipe:0"],
        stdin=subprocess.PIPE,
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        async with client.stream(
            "POST",
            f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE_ID}/stream",
            headers={"xi-api-key": self.cfg.elevenlabs_key},
            json={
                "text": text,
                "model_id": "eleven_turbo_v2_5",
                "output_format": "mp3_22050_32",   # small, low-latency
            },
        ) as r:
            async for chunk in r.aiter_bytes():
                proc.stdin.write(chunk)
                proc.stdin.flush()
    proc.stdin.close()
    proc.wait()
```

On the real device this is one syscall to the audio driver per chunk. The shape is the same: don't buffer, stream.

---

## 4. Observability — what to log

Per session, the device should record:

| Field                            | Why                                                                 |
|----------------------------------|---------------------------------------------------------------------|
| `session_id`                     | We can correlate to AssemblyAI server-side logs if escalation hits.|
| `language_pair`                  | Aggregate to know what to optimize.                                |
| `t0`, `audio_duration_seconds`   | Detect users who give up mid-utterance.                            |
| End-to-end latency p50/p95       | Regression alarm.                                                  |
| Per-turn STT confidence          | If consistently low, model needs `word_boost` or a different config.|
| `repeat_pressed` flag            | The single most valuable signal we have for "model got it wrong".  |
| Network type (wifi/4g/5g) + RSSI | Distinguish "model issue" from "their cell tower is bad".          |

These get batched and shipped to EAGLE TRANSLATOR's backend; periodically (monthly) EAGLE TRANSLATOR sends us an aggregate extract so we can deliver the quarterly accuracy review described in the main README.

Alerts EAGLE TRANSLATOR should run on this:
- Sudden drop in average STT confidence → either model regression or fleet-wide audio chain issue.
- Spike in repeat-press rate per language pair → a hint to retune turn-detection or refresh the `word_boost` list.
- P95 latency exceeding ~1.5 s → AAI region routing or TTS provider is degraded; failover plan should kick in.

---

## 5. Failure modes — what happens when…

| Failure                                  | Demo behavior         | What production needs                                                                  |
|------------------------------------------|-----------------------|----------------------------------------------------------------------------------------|
| Network drops mid-utterance              | Process dies          | Reconnect with replay (§ 2). Buffer mic locally so audio after reconnect isn't lost.   |
| AAI returns no transcript for a turn     | Silently nothing      | Surface a soft "I didn't catch that" UX, don't fire TTS on empty text.                |
| TTS provider is slow / down              | Demo blocks           | Per-session timeout (~5s). On timeout, fall back to displaying text translation only. |
| Translation provider returns nonsense    | Spoken to user        | Confidence-of-translation heuristic (length sanity, language detector on output).     |
| User holds button after speaker stops    | Records silence       | Use STT turn-detection signal, not a hold-to-talk UI.                                  |
| Battery is critically low                | N/A                   | Device firmware should prefer text-only mode (skip TTS) to extend battery.            |
| Encoding-config drift after firmware OTA | Empty transcripts     | Smoke test on every firmware build: 10 s of known audio → expected transcript.        |

That last row is a failure mode we've seen hit production elsewhere — a client declaring `encoding=opus` in the URL while sending raw PCM, so transcripts come back empty and it looks like an outage. The cost of catching it pre-ship is one CI test; the cost of catching it post-ship is a P1 escalation.

---

## 6. Ordering guarantee for the translate/TTS chain

**Found during live smoke testing**, not in code review. The reference `translator.py` spawns translation tasks concurrently:

```python
asyncio.create_task(self._translate_and_speak(msg["transcript"]))
```

That's fine for throughput, but means if utterance 1 → translate takes 600 ms and utterance 2 → translate takes 200 ms, **TTS plays utterance 2 before utterance 1**. The user hears the wrong order. Subtle, and easy to miss in a quick demo where translations all happen at similar latencies.

Two reasonable fixes; pick one before fielding:

```python
# (a) Strict serialization — simplest, costs a little throughput. Good default
# for a translator device: you want speech-out to follow speech-in order.
async def _translate_and_speak(self, text: str) -> None:
    async with self._tts_lock:                        # one at a time, in arrival order
        translated = await self._translate(text)
        await self._speak(translated)
```

```python
# (b) Sequence-number-gated playback — translate in parallel, gate playback in
# order. Lower added latency than (a) when later utterances would normally have
# to wait on slower earlier ones. Worth it only if you measure (a) too slow.
async def _translate_and_speak(self, text: str, seq: int) -> None:
    translated = await self._translate(text)
    while self._next_to_speak != seq:
        await self._next_speak_event.wait()
    await self._speak(translated)
    self._next_to_speak += 1
    self._next_speak_event.set()
    self._next_speak_event.clear()
```

For EAGLE TRANSLATOR specifically I'd ship (a). The user is already waiting on STT end-of-turn detection (~300 ms); a serialized translate/TTS chain doesn't meaningfully slow perceived latency for back-to-back utterances in a normal conversation, and (b) is more code to test.

This is the kind of finding the demo doesn't surface but a smoke test does — even one as small as ours.

---

## 7. End-of-utterance detection vs. `turn_is_formatted`

**Found by running `translator.py` live with a microphone.** My initial code (and an earlier version of the design doc) assumed `turn_is_formatted=true` on a `Turn` message meant "this is the end of an utterance". It doesn't — at least not in the current v3/ws API. `turn_is_formatted=true` means "this transcript has formatting applied (capitalization + punctuation)" and fires on every growing partial as the model gains confidence:

```
[en] Hello,
[en] Hello, hello,
[en] Hello, hello, hello.
[en] 1,
[en] 1, 2,
[en] 1, 2, 3, 4,
[en] 1, 2, 3, 4, 5.
[en] 1, 2, 3, 4, 5. I am going to
[en] 1, 2, 3, 4, 5. I am going to the park.
```

Triggering a translation (and, in production, a TTS call) on every one of those is wasteful at best and broken at worst — the device would start speaking translations of half-formed sentences. Burned a few cents of OpenAI tokens during the live run before I noticed.

### The fix

Don't gate on `turn_is_formatted`. Instead, buffer the growing partial and detect end-of-utterance by **prefix invariance** — when a new partial doesn't start with the previous one, the previous one was the final form of an utterance:

```python
# In _receive_transcripts:
if not (msg.get("turn_is_formatted") and msg.get("transcript")):
    continue
text = msg["transcript"]
if self._current_partial and not text.startswith(self._current_partial):
    # New utterance just started — flush the previous one for translation.
    asyncio.create_task(self._translate_and_speak(self._current_partial))
self._current_partial = text

# On Termination, flush the trailing partial so it doesn't get lost.
```

`translator.py` and `translator.ts` both have this fix now. The smoke test had it from the start (which is how it produced clean output) — the production code didn't, because I wrote it from my earlier mental model of the API rather than from observed behavior.

### What this implies for EAGLE TRANSLATOR

- **Production code paths must validate against observed API behavior, not API documentation alone.** What `turn_is_formatted` *means* has clearly shifted between versions of the streaming product; whatever assumptions EAGLE TRANSLATOR hardcodes will rot.
- **If AssemblyAI ships an explicit `end_of_turn=true` field or equivalent in a future API version, switch to it** — the prefix-check is a pragmatic fallback, not the ideal contract. (Worth raising with the streaming team as a customer-friendly API addition.)
- **Add a contract test that captures the live message stream** for a known input phrase and asserts on the utterance count. Same idea as a CI smoke test on the URL params — different surface, same goal: pin observable behavior so API drift becomes a test failure, not a production escalation.
