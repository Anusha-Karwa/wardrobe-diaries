"""Transcribe a Convin recording (signed R2 URL or local .m4a) with speaker diarization.

Providers (pick with --provider):
  gemini      Gemini (inline audio chunks, speaker-separated JSON). Env GEMINI_API_KEY or proxy. --gemini-model
  whisper     Local faster-whisper (no API key, no diarization). --whisper-model large-v3-turbo by default.
  deepgram    Deepgram nova-3, language=multi (Hindi-English code-switching), diarize. Env: DEEPGRAM_API_KEY
  assemblyai  AssemblyAI with speaker_labels + language detection.            Env: ASSEMBLYAI_API_KEY
  leadvision  Import a file from Traya's existing "Transcripts JSON" folder (no API call).

Usage:
  python transcribe.py --provider deepgram --url "<signed url>" --call-id 6373416 --out out/6373416
  python transcribe.py --provider deepgram --file recorded_media.m4a --call-id 6373416 --out out/6373416
  python transcribe.py --provider leadvision --file recorded_media_6_.json --call-id X --out out/X

Writes <out>/transcript_raw.json (provider response) and <out>/transcript.json (normalised).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from common import normalise_leadvision, retry, url_is_expired  # noqa: E402

TIMEOUT = 900  # long calls: 30–60 min audio


# ---------------------------------------------------------------- Deepgram

def deepgram_transcribe(url: str | None, file: str | None, language: str = "multi") -> dict:
    key = os.environ["DEEPGRAM_API_KEY"]
    params = {"model": "nova-3", "language": language, "diarize": "true", "utterances": "true",
              "punctuate": "true", "smart_format": "true"}
    headers = {"Authorization": f"Token {key}"}
    endpoint = "https://api.deepgram.com/v1/listen"
    if url:
        r = requests.post(endpoint, params=params, headers=headers, json={"url": url}, timeout=TIMEOUT)
    else:
        with open(file, "rb") as f:
            r = requests.post(endpoint, params=params, headers={**headers, "Content-Type": "audio/mp4"},
                              data=f, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def deepgram_to_segments(d: dict) -> list[dict]:
    return [{"id": i + 1, "start": float(u["start"]), "end": float(u["end"]),
             "asr_speaker": f"S{u.get('speaker', '?')}", "text": " ".join(u["transcript"].split())}
            for i, u in enumerate(d["results"].get("utterances", [])) if u["transcript"].strip()]


# -------------------------------------------------------------- AssemblyAI

def assemblyai_transcribe(url: str | None, file: str | None, language: str | None = None) -> dict:
    key = os.environ["ASSEMBLYAI_API_KEY"]
    base = "https://api.assemblyai.com/v2"
    h = {"authorization": key}
    if file:
        with open(file, "rb") as f:
            up = requests.post(f"{base}/upload", headers=h, data=f, timeout=TIMEOUT)
        up.raise_for_status()
        url = up.json()["upload_url"]
    body = {"audio_url": url, "speaker_labels": True}
    if language:
        body["language_code"] = language
    else:
        body["language_detection"] = True
    r = requests.post(f"{base}/transcript", headers=h, json=body, timeout=60)
    r.raise_for_status()
    tid = r.json()["id"]
    while True:
        s = requests.get(f"{base}/transcript/{tid}", headers=h, timeout=60).json()
        if s["status"] == "completed":
            return s
        if s["status"] == "error":
            raise RuntimeError(s.get("error"))
        time.sleep(10)


def assemblyai_to_segments(d: dict) -> list[dict]:
    return [{"id": i + 1, "start": u["start"] / 1000, "end": u["end"] / 1000,
             "asr_speaker": f"S{u.get('speaker', '?')}", "text": " ".join(u["text"].split())}
            for i, u in enumerate(d.get("utterances") or []) if u["text"].strip()]


# ------------------------------------------------------- Whisper (local, no key)

# Romanised Hinglish prompt: nudges Whisper to write Roman script (as the segmentation prompt expects)
# and to spell Traya vocabulary correctly. Override with --whisper-prompt.
WHISPER_PROMPT = ("Namaste, main Traya ki hair coach hoon. Aapko kab se hair fall ho raha hai? "
                  "Hair test, scalp, stage, root cause, Ayurveda, dermatology, nutrition, kit, Minoxidil, "
                  "Hair Ras, plan, order, EMI.")


def download(url: str, dest: Path) -> Path:
    with requests.get(url, stream=True, timeout=TIMEOUT) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return dest


def whisper_transcribe(file: str, language: str | None, model_name: str, prompt: str | None) -> dict:
    from faster_whisper import WhisperModel  # pip install faster-whisper

    import subprocess
    import numpy as np

    # Decode with ffmpeg (any format: m4a/mp3/wav/opus...) to 16 kHz mono; avoids PyAV version issues.
    pcm = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", file, "-f", "s16le", "-ac", "1",
                          "-ar", "16000", "-"], capture_output=True, check=True).stdout
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    model = WhisperModel(model_name, device="auto", compute_type="int8")
    seg_iter, info = model.transcribe(
        audio, language=language, vad_filter=True, beam_size=5,
        vad_parameters={"min_silence_duration_ms": 400},  # default 2 s merges turns and can drop whole lines
        initial_prompt=prompt if prompt is not None else WHISPER_PROMPT,
        condition_on_previous_text=False,  # avoids runaway repetition on long ambient recordings
    )
    segs = []
    for s in seg_iter:
        segs.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip(),
                     "avg_logprob": round(s.avg_logprob, 3), "no_speech_prob": round(s.no_speech_prob, 3)})
        if len(segs) % 50 == 0:
            print(f"  whisper: {len(segs)} segments, at {s.end/60:.1f} min", file=sys.stderr)
    return {"model": model_name, "language": info.language, "language_probability": info.language_probability,
            "duration": info.duration, "segments": segs}


def whisper_to_segments(d: dict) -> list[dict]:
    # Whisper has no diarization: every segment gets asr_speaker "S?" and roles come from content only.
    return [{"id": i + 1, "start": float(s["start"]), "end": float(s["end"]), "asr_speaker": "S?",
             "text": " ".join(s["text"].split())}
            for i, s in enumerate([s for s in d["segments"] if s["text"].strip()])]


# --------------------------------------------------------------------- main

def transcribe(provider: str, call_id: str, out: Path, url: str | None = None, file: str | None = None,
               language: str | None = None, whisper_model: str = "large-v3-turbo",
               whisper_prompt: str | None = None, gemini_model: str | None = None) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    if url and url_is_expired(url):
        raise SystemExit(f"[{call_id}] signed recording URL has expired. Re-open the Convin call page "
                         f"(https://trayahealth.convin.ai/call/{call_id}/stats) to get a fresh link, "
                         f"or download the .m4a and pass --file.")
    if provider in ("whisper", "gemini") and url and not file:  # these need the audio on disk
        file = str(download(url, out / "recorded_media.m4a"))
    if provider == "gemini":
        from gemini import gemini_to_segments, gemini_transcribe
        raw = retry(lambda: gemini_transcribe(file, gemini_model, language), tries=2, wait=10)
        norm = {"call_id": call_id, "source": f"gemini:{raw['model']}", "language": language,
                "duration_s": raw["duration"], "segments": gemini_to_segments(raw)}
    elif provider == "whisper":
        if url and not file:  # local model needs the audio on disk
            file = str(download(url, out / "recorded_media.m4a"))
        raw = whisper_transcribe(file, language, whisper_model, whisper_prompt)
        norm = {"call_id": call_id, "source": f"whisper:{whisper_model}", "language": raw["language"],
                "duration_s": raw["duration"], "segments": whisper_to_segments(raw)}
    elif provider == "leadvision":
        raw = json.loads(Path(file).read_text(encoding="utf-8"))
        norm = normalise_leadvision(raw, call_id)
    elif provider == "deepgram":
        raw = retry(lambda: deepgram_transcribe(url, file, language or "multi"))
        norm = {"call_id": call_id, "source": "deepgram:nova-3", "language": language or "multi",
                "duration_s": raw.get("metadata", {}).get("duration"), "segments": deepgram_to_segments(raw)}
    elif provider == "assemblyai":
        raw = retry(lambda: assemblyai_transcribe(url, file, language))
        norm = {"call_id": call_id, "source": "assemblyai", "language": raw.get("language_code"),
                "duration_s": raw.get("audio_duration"), "segments": assemblyai_to_segments(raw)}
    else:
        raise SystemExit(f"Unknown provider {provider}")
    (out / "transcript_raw.json").write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "transcript.json").write_text(json.dumps(norm, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[{call_id}] {len(norm['segments'])} segments, "
          f"{len({s['asr_speaker'] for s in norm['segments']})} ASR speakers -> {out/'transcript.json'}")
    return norm


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", required=True, choices=["gemini", "whisper", "deepgram", "assemblyai", "leadvision"])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--url")
    src.add_argument("--file")
    ap.add_argument("--call-id", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--language", help="Force a language code (e.g. hi, en, te). Default: auto / multi")
    ap.add_argument("--whisper-model", default="large-v3-turbo",
                    help="faster-whisper model: large-v3-turbo (default), large-v3, medium, small")
    ap.add_argument("--whisper-prompt", help="Override the Romanised-Hinglish initial prompt")
    ap.add_argument("--gemini-model", help="default gemini-3.5-flash")
    a = ap.parse_args()
    transcribe(a.provider, a.call_id, Path(a.out), a.url, a.file, a.language, a.whisper_model, a.whisper_prompt,
               a.gemini_model)
