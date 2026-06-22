# EAGLE TRANSLATOR — End-to-end build plan

**Audience:** EAGLE TRANSLATOR engineering (existing AssemblyAI customer)
**Goal:** ship a production STT → translate → TTS pipeline on their handheld translator, with measurably better STT accuracy than what they ship today.

This isn't a sales doc — they're already on the platform. It's a working plan for what we'd build together, the decisions we'll need to make jointly, and the production-readiness work that comes after the happy-path demo.

---

## TL;DR

1. **Reference pipeline:** device streams raw 16 kHz PCM over WSS to AssemblyAI Universal-Streaming; final-turn transcripts feed an LLM-based translator; output goes to a streaming TTS provider; audio plays directly out the device speaker. Reference implementations are in [python/](python/) and [typescript/](typescript/).
2. **What we recommend deciding together this week:** transport (raw PCM vs. on-device encode), translation provider (LLM vs. NMT, per language pair), TTS provider, and the auth model (ephemeral tokens — not optional for a fielded device).
3. **STT-accuracy work is a joint project, not a config flip.** The biggest gains come from (a) a `word_boost` seed list co-built from EAGLE TRANSLATOR's existing transcripts, (b) a telemetry loop on their fleet so we can see where the model is hurting on their distribution, (c) a joint WER benchmark before launch and on a recurring cadence after.
4. **Production-readiness items** (ephemeral tokens, reconnect, real playback, observability) are sketched with code in [production_readiness.md](production_readiness.md). These aren't optional for a hardware device that has to work in spotty cell coverage.

---

## Pipeline

```
┌──────────────┐      WSS (PCM s16le)      ┌──────────────────────────┐
│  Device mic  │ ─────────────────────────▶│ AssemblyAI Universal-    │
│  (16 kHz)    │                            │ Streaming (STT)          │
└──────────────┘      Turn JSON              └──────────────────────────┘
                ◀───────────────────────────             │
                                                          ▼
                                            ┌──────────────────────────┐
                                            │ Translation (LLM or NMT) │
                                            └──────────────────────────┘
                                                          │
                                                          ▼
                                            ┌──────────────────────────┐
                                            │ Streaming TTS            │
                                            └──────────────────────────┘
                                                          │
                                                          ▼
                                                   Device speaker
```

End-to-end latency budget on a healthy LTE link:

| Stage             | Typical   | Notes                                                                |
|-------------------|-----------|----------------------------------------------------------------------|
| Mic → AAI         | 50–150 ms | RTT + jitter buffer.                                                |
| STT turn finalize | ~300 ms   | Universal-Streaming end-of-turn detection.                          |
| Translation       | 200–500 ms| LLM call. DeepL is faster but weaker on code-switched input.       |
| TTS first byte    | 150–400 ms| Streaming TTS first-chunk.                                          |
| **Speaker out**   | **~1.0 s**| After speaker stops talking. Worth benchmarking against Pocketalk. |

These are estimates. **First thing I'd want to do after this kicks off is run a real measurement on an EAGLE TRANSLATOR device** so we have a baseline before any tuning.

---

## Decisions we should make together

### 1. Transport: raw PCM vs. on-device encode

We recommend **raw PCM s16le** for v1 of the rollout.

| Trade-off          | Raw PCM s16le                                  | On-device Opus                                              |
|--------------------|------------------------------------------------|-------------------------------------------------------------|
| Bandwidth          | ~256 kbps                                      | ~32 kbps                                                    |
| CPU on device      | ~0                                             | non-trivial on a no-GPU handheld                            |
| Failure modes      | Predictable (you'll know if mic is broken)     | Codec-config mismatches → silent empty transcripts          |
| WER                | Reference quality                              | Slight degradation depending on bitrate                     |

If EAGLE TRANSLATOR's cell-coverage telemetry shows a meaningful chunk of users on sub-100 kbps connections, we can revisit and offer `pcm_mulaw` at 8 kHz (~64 kbps, small WER hit). What we'd **strongly** avoid is on-device Opus — the cost of getting it wrong is high (last week we burned a day unblocking another customer on exactly this — they'd declared `encoding=opus` in the URL but were sending PCM; transcripts came back empty and looked like an outage).

### 2. Translation provider

| Option         | When it wins                                                          | When it doesn't                            |
|----------------|-----------------------------------------------------------------------|--------------------------------------------|
| LLM (e.g. 4o-mini) | Code-switched input, idiomatic phrasing, lower-resource langs   | Higher latency, higher cost at scale       |
| DeepL          | Major language pairs at scale, ~100 ms faster                         | Mid-sentence English in non-English speech |
| NLLB-200       | Low-resource pairs, self-hosted if EAGLE TRANSLATOR ever wants control      | Operational overhead they likely don't want|

What I'd propose: **start with an LLM behind a thin interface in the device-side code, ship it, then A/B DeepL on the top 5 traffic language pairs over the first month**. Swap whichever wins per pair. The demo code already wraps translation behind a single method for exactly this reason.

### 3. TTS provider

This isn't an AssemblyAI product, but it directly affects the customer-perceived quality. ElevenLabs Turbo is what we'd default to (sub-300 ms first byte, streaming, broad language support). For languages it's weak on, Azure Neural TTS or Google Cloud TTS are the obvious backups. Worth a head-to-head on the languages EAGLE TRANSLATOR's user base actually uses, not a marketing-page comparison.

### 4. Auth model

**Ephemeral tokens, not embedded API keys.** A handheld device that ships to consumers will eventually be jailbroken; an embedded long-lived key is a key leak waiting to happen. Sketched in [production_readiness.md § 1](production_readiness.md#1-ephemeral-tokens).

---

## STT accuracy — a joint project

Knobs in roughly increasing order of joint effort:

1. **`word_boost` from their data.** They have a corpus of past transcripts. We can co-build a seed list of high-impact terms (POIs, common queries, mid-sentence English nouns leaking into target-language utterances) and pass them on the URL. **Action: I'd ask them to share a sample of their existing transcripts under our standard data terms; we deliver a starter `word_boost` list within a week.**
2. **Sample-rate discipline.** Stay at 16 kHz, signed 16-bit, little-endian, single channel. Their device firmware should resist the temptation to "upgrade" to 24 kHz — Universal-Streaming is trained at 16 kHz and higher rates just add bandwidth without WER benefit.
3. **Turn-detection tuning.** Default `end_of_turn_confidence_threshold` is 0.7. For travel/phrasebook usage (impatient users, short utterances) we'd lower it to ~0.5; for noisy environments (street, transit) we'd raise it. **Action: jointly pick a starting value per device profile, then iterate based on user "repeat" press rate.**
4. **Telemetry loop.** Their device emits a small telemetry event per turn: confidence score, audio length, user-pressed-repeat-yes/no. They aggregate, send us a monthly extract under our data terms. **We commit to delivering a quarterly accuracy review on their actual distribution** and prioritizing model improvements where it hurts them most.
5. **Joint WER benchmark.** Before launch and quarterly after, run a fixed evaluation set (their domain audio, with hand-corrected reference transcripts) and publish WER. Without this we're guessing.

The first three are configuration; (4) and (5) are why being an existing customer matters — those only work when there's an ongoing relationship.

---

## Production-readiness — sketches in code

See [production_readiness.md](production_readiness.md). Covers:

1. Ephemeral tokens (~30 LOC) — the device never sees the master key.
2. Reconnect with audio replay (~60 LOC) — survive cell handoffs without dropping a sentence.
3. Real speaker playback (~40 LOC) — pipe TTS bytes straight to the audio device, not a temp file.
4. Observability — what to log per session, what to alert on.
5. Failure modes — what happens when the network drops mid-utterance, when TTS provider is down, when STT returns nothing.

These are the things the demo skips and production needs.

---

## What I'd want from EAGLE TRANSLATOR to start

- A sample of recent transcripts (under our data terms) for the `word_boost` seed list.
- The current end-to-end latency they measure on-device (so we have a real baseline, not the table above).
- The languages and language-pair traffic mix they actually serve.
- Access to a dev unit, or a remote way to push a build to one, so we can iterate on the real audio chain.
- A point of contact on their side who owns the device firmware audio pipeline.

---

## Live verification

The pipeline has been smoke-tested against the live AssemblyAI and OpenAI APIs using [`smoke_test.py`](smoke_test.py), which streams a WAV file through STT → translation without needing a microphone:

```
=== Streaming WAV → AssemblyAI → OpenAI (en→es) ===
  [server] session began id=e20afc51-dce6-4592-bf43-276e0deaa2f0

  [en] Hello, where is the nearest train station.
  [en] I would like to buy a ticket to the city center.
  [es] Hola, ¿dónde está la estación de tren más cercana?
  [es] Me gustaría comprar un billete para el centro de la ciudad.

=== done: 2 utterance(s) transcribed and translated ===
```

What this confirms:

- STT works on the URL configuration the pipeline uses (`encoding=pcm_s16le`, `speech_model=universal-streaming-multilingual`).
- End-of-utterance detection cleanly separates the two sentences — translation fires twice, once per utterance, not 28× per partial.
- OpenAI translation is good enough out of the box for traveler-grade phrases, including idiomatic punctuation (e.g. the leading `¿`).

What it surfaced about the production code path: translation tasks are spawned concurrently, which means **TTS playback in `translator.py` could go out of order** if utterance 2's translation finishes before utterance 1's. Captured in [production_readiness.md § 6](production_readiness.md#6-ordering-guarantee-for-the-translatetts-chain).

A subsequent **live-mic run** of `translator.py` surfaced a second bug in my own production code: the `turn_is_formatted=true` field doesn't gate end-of-turn the way I assumed when I wrote it — in current v3/ws it just means "text has formatting applied" and fires on every growing partial as the model gains confidence. The naive trigger I wrote was burning OpenAI tokens on every partial of every utterance. Fixed by backporting the smoke test's prefix-based end-of-utterance detection into `translator.py` / `translator.ts`. Both the bug and the fix are captured in [production_readiness.md § 7](production_readiness.md#7-end-of-utterance-detection-vs-turn_is_formatted).

## Running the reference code

### Smoke test (no mic, no TTS — just STT + translate)
```bash
cd translator
export ASSEMBLYAI_API_KEY=...
export OPENAI_API_KEY=...
python3 -m pip install websockets openai
python3 smoke_test.py --target-lang es
```

### Full demo — Python (live mic + TTS)
```bash
cd python
pip install -r requirements.txt
export ASSEMBLYAI_API_KEY=...
export OPENAI_API_KEY=...
export ELEVENLABS_API_KEY=...    # optional; without it you get text-only output
python translator.py --source-lang en --target-lang es
```

### Full demo — TypeScript (live mic + TTS)
```bash
cd typescript
npm install
ASSEMBLYAI_API_KEY=... OPENAI_API_KEY=... ELEVENLABS_API_KEY=... \
  npx ts-node translator.ts --source en --target es
```

Speak into your mic. Ctrl-C to stop.
