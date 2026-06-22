"""
EAGLE TRANSLATOR Demo — Real-time speech translation pipeline.

Pipeline: mic capture → AssemblyAI Universal-Streaming (STT) → LLM (translate)
          → TTS provider → audio playback.

This script simulates what the EAGLE TRANSLATOR handheld device would do over the
network: the device has WiFi/cellular and a microphone, but no on-device
inference, so every model call is to a cloud API.

Usage:
    export ASSEMBLYAI_API_KEY=...
    export OPENAI_API_KEY=...            # used for translation
    export ELEVENLABS_API_KEY=...        # used for TTS
    python translator.py --target-lang es

Dependencies: see requirements.txt.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import queue
import signal
import sys
import threading
from dataclasses import dataclass
from typing import Optional

import pyaudio
import websockets
from openai import OpenAI

# AssemblyAI Universal-Streaming v3 endpoint. Raw PCM s16le @ 16kHz is the
# most reliable encoding for resource-constrained devices: no client-side
# encoder, no codec mismatch risk, predictable bandwidth (~256 kbps).
SAMPLE_RATE = 16_000
FRAMES_PER_BUFFER = 800  # 50 ms @ 16 kHz — small enough for low latency
ASSEMBLYAI_WS_URL = (
    "wss://streaming.assemblyai.com/v3/ws"
    f"?sample_rate={SAMPLE_RATE}"
    "&encoding=pcm_s16le"
    "&format_turns=true"
    # speech_model is required on v3/ws. universal-streaming-multilingual
    # handles English + any code-switching travellers naturally produce.
    # Other valid values: universal-streaming-english, whisper-rt,
    # alpha-english, u3-rt-pro, u3-rt-agent.
    "&speech_model=universal-streaming-multilingual"
)

# Domain word_boost example — EAGLE TRANSLATOR could ship per-deployment vocab here
# (product names, place names, customer-specific jargon) to lift WER on terms
# the base model has weak priors for.
WORD_BOOST = ["EAGLE TRANSLATOR", "Pocketalk", "AssemblyAI"]


@dataclass
class TranslationConfig:
    aai_key: str
    openai_key: str
    elevenlabs_key: Optional[str]
    source_lang: str  # ISO code, e.g. "en"
    target_lang: str  # ISO code, e.g. "es"


class TranslatorPipeline:
    """Glues mic → STT → translate → TTS → speaker into one event loop."""

    def __init__(self, cfg: TranslationConfig) -> None:
        self.cfg = cfg
        self.llm = OpenAI(api_key=cfg.openai_key)
        self.audio_in: queue.Queue[bytes] = queue.Queue()
        self.stop = threading.Event()
        self.pa = pyaudio.PyAudio()
        # Growing-partial buffer for end-of-utterance detection. See _receive_transcripts.
        self._current_partial = ""

    # ---- Audio capture (runs on its own thread; PyAudio is blocking) ----

    def _capture_audio(self) -> None:
        stream = self.pa.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=SAMPLE_RATE,
            input=True,
            frames_per_buffer=FRAMES_PER_BUFFER,
        )
        try:
            while not self.stop.is_set():
                self.audio_in.put(stream.read(FRAMES_PER_BUFFER, exception_on_overflow=False))
        finally:
            stream.stop_stream()
            stream.close()

    # ---- STT: stream audio to AssemblyAI, receive turn-level transcripts ----

    async def _stt_session(self) -> None:
        # Auth is the bare API key — no "Bearer " prefix for AssemblyAI.
        headers = {"Authorization": self.cfg.aai_key}

        async with websockets.connect(ASSEMBLYAI_WS_URL, additional_headers=headers) as ws:
            sender = asyncio.create_task(self._send_audio(ws))
            receiver = asyncio.create_task(self._receive_transcripts(ws))
            await asyncio.gather(sender, receiver)

    async def _send_audio(self, ws) -> None:
        loop = asyncio.get_running_loop()
        while not self.stop.is_set():
            # Pull from the blocking mic queue without blocking the event loop.
            chunk = await loop.run_in_executor(None, self.audio_in.get)
            await ws.send(chunk)
        # Graceful close — tells server to flush + emit final Turn + Termination.
        await ws.send('{"type":"Terminate"}')

    async def _receive_transcripts(self, ws) -> None:
        import json
        async for raw in ws:
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype == "Begin":
                print(f"[STT] session {msg['id']} started", file=sys.stderr)
            elif mtype == "Error":
                # Surface server-side validation/policy errors loudly.
                # Otherwise a 1008 close looks
                # like "connection dropped for no reason" when the server has
                # actually told us exactly what's wrong.
                print(
                    f"[STT SERVER ERROR] code={msg.get('error_code')} "
                    f"msg={msg.get('error')}",
                    file=sys.stderr,
                )
            elif mtype == "Turn":
                # End-of-utterance detection.
                #
                # In the current v3/ws API, turn_is_formatted=true means
                # "this transcript has formatting (caps, punctuation) applied",
                # *not* "this is the end of a turn". Formatted partials fire
                # continuously as the model gains confidence:
                #
                #     "The" → "The quick" → ... → "The quick brown fox."
                #
                # Treating every formatted partial as an utterance boundary
                # burns translate + TTS spend and produces nonsensical
                # mid-utterance speech. Instead we buffer the growing partial
                # and only fire translation when a *new* partial doesn't
                # extend the current one — that's our signal the previous
                # text was the final form of an utterance.
                if not (msg.get("turn_is_formatted") and msg.get("transcript")):
                    continue
                text = msg["transcript"]
                if self._current_partial and not text.startswith(self._current_partial):
                    asyncio.create_task(self._translate_and_speak(self._current_partial))
                self._current_partial = text
            elif mtype == "Termination":
                # Flush the trailing utterance so it doesn't get lost.
                if self._current_partial:
                    asyncio.create_task(self._translate_and_speak(self._current_partial))
                    self._current_partial = ""
                break

    # ---- Translation + TTS ----

    async def _translate_and_speak(self, text: str) -> None:
        translated = await self._translate(text)
        print(f"[{self.cfg.source_lang}] {text}")
        print(f"[{self.cfg.target_lang}] {translated}")
        if self.cfg.elevenlabs_key:
            await self._speak(translated)

    async def _translate(self, text: str) -> str:
        # LLM translation gives us context-aware code-switching handling
        # (the kind of mixed-language, e.g. English/Spanish, utterances
        # travelers naturally produce) without a dedicated NMT system.
        # Worth A/B'ing against DeepL in prod.
        loop = asyncio.get_running_loop()
        resp = await loop.run_in_executor(
            None,
            lambda: self.llm.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": (
                        f"Translate the user's message from "
                        f"{self.cfg.source_lang} to {self.cfg.target_lang}. "
                        "Reply with the translation only, no commentary."
                    )},
                    {"role": "user", "content": text},
                ],
                temperature=0.2,
            ),
        )
        return resp.choices[0].message.content.strip()

    async def _speak(self, text: str) -> None:
        import httpx
        # ElevenLabs streaming TTS — first audio byte typically <300 ms.
        # In a real device build we'd play this directly to the speaker via
        # a small ring buffer. Here we just write to a file for the demo.
        url = "https://api.elevenlabs.io/v1/text-to-speech/JBFqnCBsd6RMkjVDRZzb/stream"
        async with httpx.AsyncClient(timeout=30.0) as client:
            async with client.stream(
                "POST", url,
                headers={"xi-api-key": self.cfg.elevenlabs_key},
                json={"text": text, "model_id": "eleven_turbo_v2_5"},
            ) as r:
                with open("/tmp/eagle_translator_out.mp3", "wb") as f:
                    async for chunk in r.aiter_bytes():
                        f.write(chunk)
        print("[TTS] audio written to /tmp/eagle_translator_out.mp3")

    # ---- Lifecycle ----

    def run(self) -> None:
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        mic_thread = threading.Thread(target=self._capture_audio, daemon=True)
        mic_thread.start()
        try:
            asyncio.run(self._stt_session())
        finally:
            # Signal the mic thread to stop, then *wait* for it to finish
            # closing its PortAudio stream BEFORE we terminate the PortAudio
            # context. Calling pa.terminate() while the mic thread is in the
            # middle of stream.read() segfaults — found the hard way after a
            # WS connection error tripped this path.
            self.stop.set()
            mic_thread.join(timeout=2)
            self.pa.terminate()


def main() -> None:
    parser = argparse.ArgumentParser(description="EAGLE TRANSLATOR streaming translation demo")
    parser.add_argument("--source-lang", default="en")
    parser.add_argument("--target-lang", default="es")
    args = parser.parse_args()

    cfg = TranslationConfig(
        aai_key=os.environ["ASSEMBLYAI_API_KEY"],
        openai_key=os.environ["OPENAI_API_KEY"],
        elevenlabs_key=os.environ.get("ELEVENLABS_API_KEY"),
        source_lang=args.source_lang,
        target_lang=args.target_lang,
    )
    TranslatorPipeline(cfg).run()


if __name__ == "__main__":
    main()
