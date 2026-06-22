# EAGLE TRANSLATOR

EAGLE TRANSLATOR is a production STT → translate → TTS pipeline for a handheld
translation device. Speech is captured on-device, streamed to AssemblyAI
Universal-Streaming for transcription, translated by an LLM, and spoken back
through a streaming TTS provider.

The implementation and its supporting docs live in [translator/](translator/):

```
.
└── translator/
    ├── README.md                 ← build plan, decisions, accuracy work
    ├── production_readiness.md    ← ephemeral tokens, reconnect, playback, observability, ordering
    ├── smoke_test.py              ← end-to-end verification: STT + translate, no mic
    ├── python/translator.py       ← reference pipeline in Python
    └── typescript/translator.ts   ← same pipeline in TypeScript
```

---

## Overview

The reference pipeline (mic → STT → translate → TTS) is implemented twice —
Python and TypeScript — so both stacks have a native starting point.

The build plan in [translator/README.md](translator/README.md) covers:

- Core decisions: **transport** (raw PCM vs. on-device encode), **translation
  provider** (LLM vs. NMT, per language pair), **TTS provider**, and the **auth
  model** (ephemeral tokens, non-negotiable for a fielded consumer device).
- **STT accuracy as an ongoing project** — a `word_boost` seed list built from
  existing transcripts, a telemetry loop on the fleet, and a quarterly WER
  benchmark on the real distribution.
- Reference architecture and a ~1 s end-to-end latency budget (worth measuring
  on an actual device before tuning anything).

The production-readiness companion
[translator/production_readiness.md](translator/production_readiness.md) is the
doc the demo deliberately doesn't try to be — code sketches for ephemeral tokens
(~30 LOC), reconnect with audio replay (~60 LOC), real speaker playback
(~40 LOC), observability fields and alerts, a failure-modes matrix, and one
finding (translate/TTS ordering) that **only the live smoke test surfaced** —
not visible from code review.

A smoke test ([smoke_test.py](translator/smoke_test.py)) verifies the
STT + translate halves end-to-end against AssemblyAI and OpenAI live APIs; it
streams a WAV through the pipeline and prints both the source and target-language
text. No mic, no portaudio, no TTS — runs in <30 s.

---

## Notes on approach

- **Production-readiness work is in scope, not deferred.** The demo code stays
  minimal; the sketches in `production_readiness.md` (ephemeral tokens,
  reconnect, observability) are what shipping on real hardware actually needs.
- **Encoding-mismatch is a real failure mode to CI-test.** The pipeline
  recommends raw-PCM streaming for thin devices and treats an
  encoding/config drift after a firmware OTA as exactly the kind of thing a
  10-second smoke test on every build should catch before it becomes a P1.
