"""
EAGLE TRANSLATOR smoke test — proves the STT + translate pipeline works end-to-end
without needing a microphone or audio permissions.

Pipeline exercised:
    WAV file  →  AssemblyAI Universal-Streaming  →  formatted turn transcripts
              →  OpenAI translation              →  printed translation

TTS is intentionally omitted — that leg is wired up in translator.py for the
real device build. Keeping this script focused on the parts we can verify
deterministically against the live APIs.

Run from this directory:
    export ASSEMBLYAI_API_KEY='<your key>'
    export OPENAI_API_KEY='<your key>'
    python3 smoke_test.py --target-lang es
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import wave
from pathlib import Path

import websockets
from openai import AsyncOpenAI

SAMPLE_RATE = 16_000
CHUNK_MS = 50
CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_MS // 1000  # 2 bytes/sample @ 16-bit

WAV_PATH = Path("/tmp/eagle_translator_smoke.wav")
# Two utterances so we exercise the end-of-utterance detection twice — the
# kind of thing EAGLE TRANSLATOR's traveler users actually say.
PHRASE = (
    "Hello, where is the nearest train station? "
    "I would like to buy a ticket to the city center."
)

ASSEMBLYAI_WS_URL = (
    "wss://streaming.assemblyai.com/v3/ws"
    f"?sample_rate={SAMPLE_RATE}"
    "&encoding=pcm_s16le"
    "&format_turns=true"
    # Multilingual model — EAGLE TRANSLATOR's English source is routed
    # through this too, and it handles the code-switching travelers produce
    # if the device supports more than English.
    "&speech_model=universal-streaming-multilingual"
)


def ensure_test_wav() -> None:
    """Generate a 16 kHz mono 16-bit PCM WAV via macOS `say` + `afconvert`."""
    if WAV_PATH.exists() and WAV_PATH.stat().st_size > 1000:
        return
    aiff = "/tmp/eagle_translator_smoke.aiff"
    subprocess.run(["say", "-o", aiff, PHRASE], check=True)
    subprocess.run(
        [
            "afconvert", aiff, str(WAV_PATH),
            "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
        ],
        check=True,
    )
    print(f"[setup] wrote {WAV_PATH}")


def read_pcm_bytes(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SAMPLE_RATE
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        return w.readframes(w.getnframes())


async def translate(llm: AsyncOpenAI, text: str, source: str, target: str) -> str:
    resp = await llm.chat.completions.create(
        model="gpt-4o-mini",
        temperature=0.2,
        messages=[
            {"role": "system", "content": (
                f"Translate the user's message from {source} to {target}. "
                "Reply with the translation only, no commentary."
            )},
            {"role": "user", "content": text},
        ],
    )
    return resp.choices[0].message.content.strip()


async def run(source_lang: str, target_lang: str) -> None:
    aai_key = os.environ.get("ASSEMBLYAI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    if not aai_key:
        print("ASSEMBLYAI_API_KEY not set — export it in this shell and rerun.")
        sys.exit(1)

    llm = AsyncOpenAI(api_key=openai_key) if openai_key else None
    if not llm:
        print("[warn] OPENAI_API_KEY not set — running STT-only. Translation will be skipped.")

    ensure_test_wav()
    pcm = read_pcm_bytes(WAV_PATH)

    print(f"\n=== Streaming WAV → AssemblyAI → OpenAI ({source_lang}→{target_lang}) ===")
    print(f"URL: {ASSEMBLYAI_WS_URL}\n")

    # State for end-of-utterance detection. The streaming API emits formatted
    # partials that grow as the model gains confidence ("The" → "The quick"
    # → ... → "The quick brown fox jumps over the lazy dog."). We detect
    # end-of-utterance by watching for a transcript that doesn't start with
    # the previous one — that's our signal the previous text was final.
    current_partial = ""
    finals: list[str] = []
    translate_tasks: list[asyncio.Task[None]] = []

    async def handle_final(text: str) -> None:
        print(f"  [{source_lang}] {text}")
        if llm:
            translated = await translate(llm, text, source_lang, target_lang)
            print(f"  [{target_lang}] {translated}\n")
        else:
            print(f"  [{target_lang}] (translation skipped — OPENAI_API_KEY not set)\n")

    async with websockets.connect(ASSEMBLYAI_WS_URL, additional_headers={"Authorization": aai_key}) as ws:

        async def sender() -> None:
            try:
                for i in range(0, len(pcm), CHUNK_BYTES):
                    await ws.send(pcm[i : i + CHUNK_BYTES])
                    await asyncio.sleep(CHUNK_MS / 1000)
                await ws.send(json.dumps({"type": "Terminate"}))
            except websockets.exceptions.ConnectionClosed:
                return

        async def receiver() -> None:
            nonlocal current_partial
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype == "Begin":
                        print(f"  [server] session began id={msg.get('id')}\n")
                    elif mtype == "Turn":
                        if not (msg.get("turn_is_formatted") and msg.get("transcript")):
                            continue
                        text = msg["transcript"]
                        if current_partial and not text.startswith(current_partial):
                            # New utterance — the previous partial was its final form.
                            finals.append(current_partial)
                            translate_tasks.append(asyncio.create_task(handle_final(current_partial)))
                        current_partial = text
                    elif mtype == "Termination":
                        # Flush the last in-flight partial as the final of utterance N.
                        if current_partial and current_partial not in finals:
                            finals.append(current_partial)
                            translate_tasks.append(asyncio.create_task(handle_final(current_partial)))
                        return
                    elif mtype == "Error":
                        print(f"  [server ERROR] {raw}")
                        return
            except websockets.exceptions.ConnectionClosed:
                return

        await asyncio.wait_for(asyncio.gather(sender(), receiver()), timeout=60)

    # Wait for any in-flight OpenAI calls to finish before we exit.
    if translate_tasks:
        await asyncio.gather(*translate_tasks)

    print(f"=== done: {len(finals)} utterance(s) transcribed and translated ===")


def main() -> None:
    p = argparse.ArgumentParser(description="EAGLE TRANSLATOR end-to-end smoke test")
    p.add_argument("--source-lang", default="en")
    p.add_argument("--target-lang", default="es")
    args = p.parse_args()
    asyncio.run(run(args.source_lang, args.target_lang))


if __name__ == "__main__":
    main()
