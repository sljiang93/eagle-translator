/**
 * EAGLE TRANSLATOR Demo — TypeScript counterpart of translator.py.
 *
 * Mirrors the Python pipeline so EAGLE TRANSLATOR's TS-leaning teams have a native
 * starting point: mic → AssemblyAI Universal-Streaming → LLM translate → TTS.
 *
 * Run with:
 *   ASSEMBLYAI_API_KEY=... OPENAI_API_KEY=... ELEVENLABS_API_KEY=... \
 *   ts-node translator.ts --target es
 *
 * Mic capture uses `mic` (sox/arecord wrapper) so this runs cross-platform
 * without binding to a Node native module. On the actual device, swap that
 * out for the device SDK's audio capture.
 */

import WebSocket from "ws";
import OpenAI from "openai";
import mic from "mic";
import { writeFileSync } from "fs";

const SAMPLE_RATE = 16_000;
const ASSEMBLYAI_WS_URL =
  `wss://streaming.assemblyai.com/v3/ws` +
  `?sample_rate=${SAMPLE_RATE}` +
  `&encoding=pcm_s16le` +
  `&format_turns=true` +
  // speech_model is required on v3/ws. universal-streaming-multilingual
  // handles English + any code-switching travellers naturally produce.
  `&speech_model=universal-streaming-multilingual`;

interface Config {
  aaiKey: string;
  openaiKey: string;
  elevenLabsKey?: string;
  sourceLang: string;
  targetLang: string;
}

interface TurnMessage {
  type: "Turn";
  transcript: string;
  turn_is_formatted: boolean;
}

class Translator {
  private ws?: WebSocket;
  private llm: OpenAI;
  private micInstance?: ReturnType<typeof mic>;
  // Growing-partial buffer for end-of-utterance detection. See onMessage.
  private currentPartial = "";

  constructor(private cfg: Config) {
    this.llm = new OpenAI({ apiKey: cfg.openaiKey });
  }

  async run(): Promise<void> {
    this.ws = new WebSocket(ASSEMBLYAI_WS_URL, {
      headers: { Authorization: this.cfg.aaiKey },
    });

    this.ws.on("open", () => {
      console.error("[STT] socket open, starting mic");
      this.startMic();
    });

    this.ws.on("message", (raw) => this.onMessage(raw.toString()));
    this.ws.on("close", (code, reason) =>
      console.error(`[STT] closed code=${code} reason=${reason.toString()}`)
    );
    this.ws.on("error", (err) => console.error("[STT] error:", err.message));

    process.on("SIGINT", () => this.shutdown());
  }

  private startMic(): void {
    this.micInstance = mic({
      rate: String(SAMPLE_RATE),
      channels: "1",
      bitwidth: "16",
      encoding: "signed-integer",
      endian: "little",
    });

    const stream = this.micInstance.getAudioStream();
    stream.on("data", (chunk: Buffer) => {
      if (this.ws?.readyState === WebSocket.OPEN) {
        // Stream raw PCM directly — no codec, no encoding mismatch risk.
        this.ws.send(chunk);
      }
    });
    this.micInstance.start();
  }

  private async onMessage(raw: string): Promise<void> {
    const msg = JSON.parse(raw);
    if (msg.type === "Begin") {
      console.error(`[STT] session ${msg.id} started`);
    } else if (msg.type === "Turn") {
      // End-of-utterance detection.
      //
      // In current v3/ws, turn_is_formatted=true just means "formatted text"
      // (caps + punctuation applied) — it does NOT mean end-of-turn. Formatted
      // partials fire continuously as the model gains confidence. Translating
      // each one burns OpenAI tokens and (with TTS) causes mid-utterance speech.
      // Instead we buffer the growing partial and fire translate only when a
      // new partial doesn't extend the current one — that's the actual signal
      // that the previous text was the final form of an utterance.
      const turn = msg as TurnMessage;
      if (!(turn.turn_is_formatted && turn.transcript)) return;
      const text = turn.transcript;
      if (this.currentPartial && !text.startsWith(this.currentPartial)) {
        await this.translateAndSpeak(this.currentPartial);
      }
      this.currentPartial = text;
    } else if (msg.type === "Termination") {
      // Flush the trailing utterance so it doesn't get lost.
      if (this.currentPartial) {
        await this.translateAndSpeak(this.currentPartial);
        this.currentPartial = "";
      }
      console.error("[STT] termination ack");
    }
  }

  private async translateAndSpeak(text: string): Promise<void> {
    const translated = await this.translate(text);
    console.log(`[${this.cfg.sourceLang}] ${text}`);
    console.log(`[${this.cfg.targetLang}] ${translated}`);
    if (this.cfg.elevenLabsKey) await this.speak(translated);
  }

  private async translate(text: string): Promise<string> {
    // LLM-based translation handles code-switching (e.g. mixed English/Spanish)
    // better than fixed-pair NMT in our experience — but it's worth A/B-testing
    // against DeepL or NLLB for the customer's specific domain.
    const resp = await this.llm.chat.completions.create({
      model: "gpt-4o-mini",
      temperature: 0.2,
      messages: [
        {
          role: "system",
          content:
            `Translate the user's message from ${this.cfg.sourceLang} ` +
            `to ${this.cfg.targetLang}. Reply with the translation only, ` +
            `no commentary.`,
        },
        { role: "user", content: text },
      ],
    });
    return resp.choices[0].message.content?.trim() ?? "";
  }

  private async speak(text: string): Promise<void> {
    const r = await fetch(
      "https://api.elevenlabs.io/v1/text-to-speech/JBFqnCBsd6RMkjVDRZzb/stream",
      {
        method: "POST",
        headers: {
          "xi-api-key": this.cfg.elevenLabsKey!,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ text, model_id: "eleven_turbo_v2_5" }),
      }
    );
    const buf = Buffer.from(await r.arrayBuffer());
    writeFileSync("/tmp/eagle_translator_out.mp3", buf);
    console.error("[TTS] audio written to /tmp/eagle_translator_out.mp3");
  }

  private shutdown(): void {
    console.error("\n[main] shutting down");
    this.micInstance?.stop();
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ type: "Terminate" }));
      this.ws.close();
    }
    process.exit(0);
  }
}

function parseArgs(): Config {
  const args = process.argv.slice(2);
  const get = (flag: string, dflt: string) => {
    const i = args.indexOf(flag);
    return i >= 0 ? args[i + 1] : dflt;
  };
  return {
    aaiKey: process.env.ASSEMBLYAI_API_KEY!,
    openaiKey: process.env.OPENAI_API_KEY!,
    elevenLabsKey: process.env.ELEVENLABS_API_KEY,
    sourceLang: get("--source", "en"),
    targetLang: get("--target", "es"),
  };
}

new Translator(parseArgs()).run().catch((e) => {
  console.error(e);
  process.exit(1);
});
