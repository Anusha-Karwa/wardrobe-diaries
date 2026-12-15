"""Gemini helpers (OpenAI-compatible endpoint): audio transcription with speaker separation, and text
generation for labelling.

Key: env GEMINI_API_KEY, sent as "Authorization: Bearer <key>". In a Claude Code cloud session where the
key is saved as a network secret for generativelanguage.googleapis.com, leave GEMINI_API_KEY unset:
the proxy adds it.

Audio is cut into chunks (default 15 min) with ffmpeg, sent inline as mono 16 kHz mp3, and the
timestamps are shifted back onto the full recording.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
TIMEOUT = 900
DEFAULT_TRANSCRIBE_MODEL = "gemini-3.5-flash"
DEFAULT_LABEL_MODEL = "gemini-3.5-flash"
CHUNK_S = 15 * 60


def _headers() -> dict:
    # Placeholder when the key is injected by the proxy (cloud session network secret).
    return {"Authorization": f"Bearer {os.environ.get('GEMINI_API_KEY') or 'proxy-injected'}",
            "Content-Type": "application/json"}


def chat(model: str, content, system: str | None = None, json_out: bool = True) -> str:
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": content}]
    body = {"model": model, "messages": msgs, "temperature": 0}
    if json_out:
        body["response_format"] = {"type": "json_object"}
    r = requests.post(URL, headers=_headers(), json=body, timeout=TIMEOUT)
    if r.status_code >= 400:
        raise RuntimeError(f"Gemini {r.status_code}: {r.text[:600]}")
    ch = r.json()["choices"][0]
    if ch.get("finish_reason") == "length":
        print("  warning: Gemini output hit the token limit; text may be cut off", file=sys.stderr)
    text = ch["message"].get("content") or ""
    if not text:
        raise RuntimeError(f"Gemini returned no text: {str(r.json())[:400]}")
    return text


def call_gemini(system: str, user: str, model: str | None) -> str:
    """Text labeller with the same signature as call_claude_api / call_claude_cli."""
    return chat(model or DEFAULT_LABEL_MODEL, user, system=system)


TRANSCRIBE_PROMPT = """Transcribe this audio from an in-store Traya hair-loss consultation in India
(a Traya hair coach with a walk-in customer; sometimes a companion, receptionist or a phone call).

- Verbatim, every word, including short replies ("haan ji", "acha", "hmm okay"). Do not summarise,
  translate or clean up. Skip nothing, including the very end.
- Write Hindi and other Indian languages in Roman script (Hinglish as spoken: "aapko kab se hair fall
  ho raha hai"), English words in English.
- Start a new item at every change of speaker. Split long monologues at sentence ends, ~30 s max.
- speaker: S1, S2, S3... by voice, consistent through the audio (same voice = same label).
- start / end: timestamps from the start of THIS audio clip as "MM:SS" (e.g. "01:07").
- Mark unintelligible words as [inaudible].

Return ONLY JSON: {"utterances": [{"start": "00:03", "end": "00:07", "speaker": "S1", "text": "..."}]}"""


def _secs(t) -> float:
    if isinstance(t, (int, float)):
        return float(t)
    s = 0.0
    for x in str(t).strip().split(":"):
        s = s * 60 + float(x or 0)
    return s


def _duration(file: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", file],
                         capture_output=True, text=True, check=True).stdout
    return float(out.strip())


def gemini_transcribe(file: str, model: str | None = None, language: str | None = None,
                      chunk_s: int = CHUNK_S) -> dict:
    model = model or DEFAULT_TRANSCRIBE_MODEL
    dur = _duration(file)
    prompt = TRANSCRIBE_PROMPT + (f"\nMain language: {language}." if language else "")
    items, chunks = [], []
    with tempfile.TemporaryDirectory() as tmp:
        t0 = 0.0
        while t0 < dur - 0.5:
            mp3 = Path(tmp) / f"c{int(t0)}.mp3"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", str(t0), "-t", str(chunk_s),
                            "-i", file, "-ac", "1", "-ar", "16000", "-b:a", "32k", str(mp3)], check=True)
            b64 = base64.b64encode(mp3.read_bytes()).decode()
            print(f"  gemini ({model}): transcribing {t0/60:.0f}-{min(dur, t0+chunk_s)/60:.0f} min", file=sys.stderr)
            text = chat(model, [{"type": "text", "text": prompt},
                                {"type": "input_audio", "input_audio": {"data": b64, "format": "mp3"}}])
            m = re.search(r"\{.*\}", text, re.S)
            got = json.loads(m.group(0) if m else text).get("utterances", [])
            clip = min(chunk_s, dur - t0)
            last = max([_secs(u.get("end", 0)) for u in got] + [0.0])
            scale = clip / last if last > clip * 1.05 else 1.0  # timestamps overshot the clip: rescale
            if scale != 1.0:
                print(f"  warning: Gemini timestamps ran past the clip end; rescaled x{scale:.2f}", file=sys.stderr)
            for u in got:  # shift onto the full recording; speakers are per chunk (hint only)
                u["start"] = round(min(_secs(u.get("start", 0)) * scale, clip) + t0, 2)
                u["end"] = round(min(_secs(u.get("end", 0)) * scale, clip) + t0, 2)
                if t0:
                    u["speaker"] = f"{u.get('speaker', 'S?')}@{int(t0 // 60)}m"
            items += got
            chunks.append({"offset_s": t0, "utterances": len(got)})
            t0 += chunk_s
    return {"model": model, "duration": dur, "chunks": chunks, "utterances": items}


def gemini_to_segments(d: dict) -> list[dict]:
    out = []
    for u in d["utterances"]:
        text = " ".join(str(u.get("text", "")).split())
        if text:
            out.append({"id": len(out) + 1, "start": float(u["start"]), "end": float(u["end"]),
                        "asr_speaker": str(u.get("speaker") or "S?"), "text": text})
    return out
