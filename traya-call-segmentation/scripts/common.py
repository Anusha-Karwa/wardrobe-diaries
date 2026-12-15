"""Shared helpers: manifest reading, transcript normalisation, output writers."""
from __future__ import annotations

import csv
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------- manifest

# Header keywords for the "Pre-Sales calls - Convin recording links" sheet (and similar exports).
COLUMN_KEYS = {
    "call_id": ["convin call id", "call id", "call_id"],
    "recording_url": ["recording url", "recording_url", "audio url", "m4a"],
    "coach": ["coach"],
    "order_id": ["order id", "lead"],
    "call_date": ["call date"],
    "sheet_score": ["sheet score", "score"],
    "convin_page": ["convin call page", "call page", "form link"],
    "duration": ["duration"],
}

def _match(header: str, keys: list[str]) -> bool:
    h = header.strip().lower()
    return any(k in h for k in keys)

def read_manifest(path: str | Path) -> list[dict]:
    """Read a CSV/XLSX export of the recordings sheet. Returns one dict per call with normalised keys."""
    path = Path(path)
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl  # optional dependency

        ws = openpyxl.load_workbook(path, read_only=True, data_only=True).active
        rows = [[("" if c is None else str(c)) for c in r] for r in ws.iter_rows(values_only=True)]
    else:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
    header, body = rows[0], rows[1:]
    colmap: dict[str, int] = {}
    for key, kws in COLUMN_KEYS.items():
        for i, h in enumerate(header):
            if i not in colmap.values() and _match(h, kws):
                colmap[key] = i
                break
    if "recording_url" not in colmap and "convin_page" not in colmap:
        raise SystemExit(f"No recording URL column found in {path}. Headers: {header}")
    out = []
    for r in body:
        rec = {k: (r[i].strip() if i < len(r) else "") for k, i in colmap.items()}
        if not rec.get("call_id"):
            m = re.search(r"/(?:call|meeting)/(\d+)", rec.get("recording_url", "") + rec.get("convin_page", ""))
            rec["call_id"] = m.group(1) if m else ""
        if rec.get("call_id") or rec.get("recording_url"):
            out.append(rec)
    return out

def signed_url_expiry(url: str) -> datetime | None:
    """Return the expiry time of an S3/R2 presigned URL, or None if it is not presigned."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    try:
        start = datetime.strptime(q["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return start + timedelta(seconds=int(q["X-Amz-Expires"][0]))
    except (KeyError, ValueError):
        return None

def url_is_expired(url: str) -> bool:
    exp = signed_url_expiry(url)
    return bool(exp and exp <= datetime.now(timezone.utc) + timedelta(minutes=5))

# ------------------------------------------------------- transcript schema
# Normalised transcript: {"call_id", "source", "language", "duration_s",
#                         "segments": [{"id", "start", "end", "asr_speaker", "text"}]}

def normalise_leadvision(d: dict, call_id: str | None = None) -> dict:
    """Traya's existing 'Transcripts JSON' files (LeadVision Speech)."""
    segs = d["transcript"]["segments"]
    return {
        "call_id": call_id or str(d.get("call_id", "")),
        "source": "leadvision:" + d.get("metadata", {}).get("model", ""),
        "language": d.get("language"),
        "duration_s": d.get("audio_duration_seconds"),
        "segments": [
            {
                "id": i + 1,
                "start": float(s.get("start_time", 0)),
                "end": float(s.get("end_time", 0)),
                "asr_speaker": str(s.get("speaker_role", s.get("speaker", ""))),
                "text": " ".join(str(s.get("text", "")).split()),
            }
            for i, s in enumerate(segs)
            if str(s.get("text", "")).strip()
        ],
    }

def normalise_any(d: dict, call_id: str | None = None) -> dict:
    """Accept a normalised transcript, a LeadVision file, a Deepgram or AssemblyAI response."""
    if "segments" in d and d["segments"] and "asr_speaker" in d["segments"][0]:
        return d
    if "transcript" in d and isinstance(d["transcript"], dict) and "segments" in d["transcript"]:
        return normalise_leadvision(d, call_id)
    if "results" in d and "utterances" in d.get("results", {}):  # Deepgram
        from transcribe import deepgram_to_segments

        return {"call_id": call_id or "", "source": "deepgram", "language": None,
                "duration_s": d.get("metadata", {}).get("duration"), "segments": deepgram_to_segments(d)}
    if "utterances" in d:  # AssemblyAI
        from transcribe import assemblyai_to_segments

        return {"call_id": call_id or "", "source": "assemblyai", "language": d.get("language_code"),
                "duration_s": d.get("audio_duration"), "segments": assemblyai_to_segments(d)}
    raise ValueError("Unrecognised transcript format")

# ---------------------------------------------------------------- writers

def mmss(t: float) -> str:
    t = int(round(t))
    h, m, s = t // 3600, (t % 3600) // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

def write_segmented(result: dict, outdir: Path) -> None:
    """Write segmented.json, segmented.csv (one row per turn) and segmented.txt (readable)."""
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "segmented.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    turns = result["turns"]
    with open(outdir / "segmented.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["call_id", "turn", "start", "end", "section", "role", "text", "confidence", "asr_speaker",
                    "source_segment_ids", "was_split"])
        for t in turns:
            w.writerow([result["call_id"], t["turn"], mmss(t["start"]), mmss(t["end"]), t.get("section", ""),
                        t["role"], t["text"],
                        t["confidence"], t["asr_speaker"], ";".join(map(str, t["segment_ids"])), t["was_split"]])
    lines = [f"Call {result['call_id']} | coach: {result['meta'].get('coach') or '?'} | "
             f"labelled by {result['labeller']} | prompt {result['prompt_version']}", ""]
    section = None
    for t in turns:
        if t.get("section") and t["section"] != section:
            section = t["section"]
            lines += ([] if lines[-1] == "" else [""]) + [f"=== {section} ==="]
        flag = "" if t["confidence"] == "high" else f"  [{t['confidence']}]"
        lines.append(f"[{mmss(t['start'])}] {t['role']}: {t['text']}{flag}")
    (outdir / "segmented.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

REVIEW_COLS = ["call_id", "turn", "start", "end", "section", "predicted_role", "confidence", "text",
               "auditor_role", "auditor_comment"]

def write_review(res: dict, path: Path) -> None:
    """Per-turn sheet for the auditor: leave auditor_role blank or 'ok' if right, else write the correct role."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(REVIEW_COLS)
        for t in res["turns"]:
            w.writerow([res["call_id"], t["turn"], mmss(t["start"]), mmss(t["end"]), t.get("section", ""),
                        t["role"], t["confidence"],
                        t["text"], "", ""])

def retry(fn, tries=3, wait=5):
    for i in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(wait * (i + 1))
