"""Gemini helpers: audio transcription with speaker separation, and text generation for labelling.

Key: env GEMINI_API_KEY, sent in the x-goog-api-key header. In a Claude Code cloud session where the
key is saved as a network secret for generativelanguage.googleapis.com, leave GEMINI_API_KEY unset:
the proxy adds the key.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import time
from pathlib import Path

import requests

BASE = "https://generativelanguage.googleapis.com"
TIMEOUT = 900
DEFAULT_TRANSCRIBE_MODEL = "gemini-2.5-pro"
DEFAULT_LABEL_MODEL = "gemini-2.5-pro"


def _headers() -> dict:
    # Placeholder when the key is injected by a proxy (cloud session network secret).
    return {"x-goog-api-key": os.environ.get("GEMINI_API_KEY") or "proxy-injected"}


def _check(r: requests.Response) -> requests.Response:
    if r.status_code >= 400:
        raise RuntimeError(f"Gemini {r.status_code}: {r.text[:600]}")
    return r


def upload(path: str) -> dict:
    """Upload a file with the Files API (resumable) and wait until it is ACTIVE."""
    p = Path(path)
    mime = {".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
            ".opus": "audio/ogg", ".flac": "audio/flac", ".aac": "audio/aac", ".webm": "audio/webm"}.get(
        p.suffix.lower()) or mimetypes.guess_type(p.name)[0] or "audio/mp4"
    size = p.stat().st_size
    start = _check(requests.post(
        f"{BASE}/upload/v1beta/files", timeout=60,
        headers={**_headers(), "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                 "X-Goog-Upload-Header-Content-Length": str(size), "X-Goog-Upload-Header-Content-Type": mime,
                 "Content-Type": "application/json"},
        json={"file": {"display_name": p.name}}))
    url = start.headers["X-Goog-Upload-URL"]
    with open(p, "rb") as f:
        info = _check(requests.post(url, data=f, timeout=TIMEOUT, headers={
            **_headers(), "Content-Length": str(size), "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize"})).json()["file"]
    while info.get("state") == "PROCESSING":
        time.sleep(5)
        info = _check(requests.get(f"{BASE}/v1beta/{info['name']}", headers=_headers(), timeout=60)).json()
    if info.get("state") != "ACTIVE":
        raise RuntimeError(f"Gemini file upload failed: {info}")
    return info


def generate(model: str, parts: list[dict], system: str | None = None, json_out: bool = True,
             max_tokens: int = 65536) -> str:
    body: dict = {"contents": [{"role": "user", "parts": parts}],
                  "generationConfig": {"temperature": 0, "maxOutputTokens": max_tokens}}
    if json_out:
        body["generationConfig"]["responseMimeType"] = "application/json"
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    r = _check(requests.post(f"{BASE}/v1beta/models/{model}:generateContent", headers=_headers(),
                             json=body, timeout=TIMEOUT)).json()
    cand = (r.get("candidates") or [{}])[0]
    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
    if not text:
        raise RuntimeError(f"Gemini returned no text (finishReason={cand.get('finishReason')}): {str(r)[:400]}")
    if cand.get("finishReason") == "MAX_TOKENS":
        print("  warning: Gemini output hit the token limit; the end of the call may be missing", file=sys.stderr)
    return text


def call_gemini(system: str, user: str, model: str | None) -> str:
    """Text labeller with the same signature as call_claude_api / call_claude_cli."""
    return generate(model or DEFAULT_LABEL_MODEL, [{"text": user}], system=system)


TRANSCRIBE_PROMPT = """Transcribe this recording of an in-store Traya hair-loss consultation in India
(a Traya hair coach with a walk-in customer; sometimes a companion, receptionist or a phone call).

- Verbatim, every word, including short replies ("haan ji", "acha", "hmm okay"). Do not summarise,
  translate or clean up. Skip nothing, including the end of the recording.
- Write Hindi and other Indian languages in Roman script (Hinglish as spoken: "aapko kab se hair fall
  ho raha hai"), English words in English.
- Start a new item at every change of speaker. Split long monologues at sentence ends, ~30 s max.
- speaker: S1, S2, S3... by voice, consistent through the whole recording (same voice = same label).
- start / end: time from the start of the recording, "MM:SS" (or "H:MM:SS").
- Mark unintelligible words as [inaudible].

Return ONLY a JSON array: [{"start":"00:03","end":"00:07","speaker":"S1","text":"..."}, ...]"""


def _secs(t) -> float:
    if isinstance(t, (int, float)):
        return float(t)
    s = 0.0
    for x in str(t).strip().split(":"):
        s = s * 60 + float(x or 0)
    return s


def gemini_transcribe(file: str, model: str | None = None, language: str | None = None) -> dict:
    model = model or DEFAULT_TRANSCRIBE_MODEL
    print(f"  gemini: uploading {Path(file).name}", file=sys.stderr)
    f = upload(file)
    prompt = TRANSCRIBE_PROMPT + (f"\nMain language: {language}." if language else "")
    print(f"  gemini: transcribing with {model}", file=sys.stderr)
    text = generate(model, [{"file_data": {"mime_type": f["mimeType"], "file_uri": f["uri"]}},
                            {"text": prompt}])
    m = re.search(r"\[.*\]", text, re.S)
    items = json.loads(m.group(0) if m else text)
    try:  # free the uploaded audio (Files API deletes it after 48 h anyway)
        requests.delete(f"{BASE}/v1beta/{f['name']}", headers=_headers(), timeout=30)
    except requests.RequestException:
        pass
    return {"model": model, "file": f.get("name"), "utterances": items}


def gemini_to_segments(d: dict) -> list[dict]:
    out = []
    for u in d["utterances"]:
        text = " ".join(str(u.get("text", "")).split())
        if text:
            out.append({"id": len(out) + 1, "start": _secs(u.get("start", 0)), "end": _secs(u.get("end", 0)),
                        "asr_speaker": str(u.get("speaker") or "S?"), "text": text})
    return out
