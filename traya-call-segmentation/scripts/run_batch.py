"""End-to-end pipeline: recording(s) -> transcript -> Coach / Customer segmentation -> review sheet.

Input, one of:
  --audio  FILE_OR_DIR [...]   local recordings (.m4a/.mp3/.wav/...). Call ID = digits in the filename,
                               else the filename. A directory is scanned for audio files.
  --url    URL [...]           signed Convin recording URLs (call ID read from /meeting/<id>/)
  --manifest calls.csv         export of the "Pre-Sales calls - Convin recording links" sheet

Examples:
  python scripts/run_batch.py --audio recordings/ --out out                       # local Whisper + Claude CLI
  python scripts/run_batch.py --audio 6373416.m4a --out out --coach "Priyanka Rathod"
  python scripts/run_batch.py --manifest calls.csv --out out --provider deepgram  # needs DEEPGRAM_API_KEY

Per call writes out/<call_id>/{transcript_raw.json, transcript.json, segmented.json, segmented.csv,
segmented.txt, review.csv}. Also writes out/summary.csv, out/all_calls_segmented.csv and
out/review_all_calls.csv (the sheet the auditor fills in; score it with evaluate.py).
Skips calls that already have segmented.json unless --force.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import read_manifest, url_is_expired, write_review, write_segmented  # noqa: E402
from segment_roles import segment  # noqa: E402
from transcribe import transcribe  # noqa: E402

AUDIO_EXT = {".m4a", ".mp3", ".wav", ".ogg", ".opus", ".flac", ".aac", ".mp4", ".webm", ".amr"}


def calls_from_audio(paths: list[str]) -> list[dict]:
    files: list[Path] = []
    for p in map(Path, paths):
        files += sorted(f for f in p.rglob("*") if f.suffix.lower() in AUDIO_EXT) if p.is_dir() else [p]
    calls = []
    for f in files:
        if not f.exists():
            raise SystemExit(f"Not found: {f}")
        m = re.search(r"\d{5,}", f.stem)
        calls.append({"call_id": m.group(0) if m else re.sub(r"\W+", "_", f.stem), "audio_file": str(f)})
    return calls


def calls_from_urls(urls: list[str]) -> list[dict]:
    out = []
    for i, u in enumerate(urls, 1):
        m = re.search(r"/(?:meeting|call)/(\d+)", u)
        out.append({"call_id": m.group(1) if m else f"call{i}", "recording_url": u})
    return out


def review_is_filled(path: Path) -> bool:
    with open(path, encoding="utf-8-sig") as f:
        return any((r.get("auditor_role") or "").strip() or (r.get("auditor_comment") or "").strip()
                   for r in csv.DictReader(f))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--audio", nargs="+", help="recording file(s) or folder(s)")
    src.add_argument("--url", nargs="+", help="signed recording URL(s)")
    src.add_argument("--manifest", help="CSV/XLSX export of the recordings sheet")
    ap.add_argument("--out", default="out")
    ap.add_argument("--provider", default="whisper", choices=["whisper", "gemini", "deepgram", "assemblyai"])
    ap.add_argument("--whisper-model", default="large-v3-turbo")
    ap.add_argument("--gemini-model", help="Gemini model for --provider gemini (default gemini-3.5-flash)")
    ap.add_argument("--labeller", default="claude-cli", choices=["claude-cli", "gemini", "claude-api", "heuristic"])
    ap.add_argument("--model", help="labelling model (Claude or Gemini, per --labeller)")
    ap.add_argument("--language", help="force ASR language (hi, en, te...). Default auto")
    ap.add_argument("--coach", help="coach name, when running on --audio/--url")
    ap.add_argument("--only", help="comma-separated call IDs")
    ap.add_argument("--force", action="store_true", help="redo transcription and labelling")
    ap.add_argument("--relabel", action="store_true", help="keep transcripts, redo labelling (after a prompt change)")
    a = ap.parse_args()

    need = {"deepgram": "DEEPGRAM_API_KEY", "assemblyai": "ASSEMBLYAI_API_KEY"}.get(a.provider)
    if need and not os.environ.get(need):
        raise SystemExit(f"Set {need} first, or use --provider whisper (local, no key).")
    if a.labeller == "claude-api" and not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Set ANTHROPIC_API_KEY, or use --labeller claude-cli inside Claude Code.")
    if a.labeller == "claude-cli" and not shutil.which("claude"):
        raise SystemExit("`claude` CLI not on PATH. Use --labeller claude-api.")

    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    calls = (calls_from_audio(a.audio) if a.audio else calls_from_urls(a.url) if a.url
             else read_manifest(a.manifest))
    if a.coach:
        for c in calls:
            c.setdefault("coach", a.coach)
    if a.only:
        keep = set(a.only.split(","))
        calls = [c for c in calls if c["call_id"] in keep]

    summary = []
    for c in calls:
        cid, d = c["call_id"], out / c["call_id"]
        row = {"call_id": cid, "coach": c.get("coach", ""), "call_date": c.get("call_date", ""),
               "sheet_score": c.get("sheet_score", ""), "status": "", "transcript_source": "", "duration_min": "",
               "turns": "", "coach_word_pct": "", "customer_word_pct": "", "other_word_pct": "",
               "low_conf_turns": "", "issues": ""}
        try:
            if (d / "segmented.json").exists() and not (a.force or a.relabel):
                res = json.loads((d / "segmented.json").read_text(encoding="utf-8"))
                row["status"] = "cached"
            else:
                if (d / "transcript.json").exists() and not a.force:
                    tr = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
                else:
                    url, file = c.get("recording_url", ""), c.get("audio_file")
                    if not url and not file:
                        row["status"] = "no_recording"; summary.append(row); continue
                    if url and not file and url_is_expired(url):
                        row["status"] = "url_expired"; summary.append(row); continue
                    print(f"== {cid}: transcribing ({a.provider})", file=sys.stderr)
                    tr = transcribe(a.provider, cid, d, url=None if file else url, file=file,
                                    language=a.language, whisper_model=a.whisper_model,
                                    gemini_model=a.gemini_model)
                if not tr["segments"]:
                    row["status"] = "empty_transcript"; summary.append(row); continue
                print(f"== {cid}: labelling {len(tr['segments'])} segments ({a.labeller})", file=sys.stderr)
                res = segment(tr, a.labeller, a.model, {"call_id": cid, "coach": c.get("coach"),
                                                         "order_id": c.get("order_id"), "call_date": c.get("call_date")})
                write_segmented(res, d)
                row["status"] = "ok"
            rv = d / "review.csv"
            if rv.exists() and review_is_filled(rv):
                # never overwrite the auditor's work: it is the gold standard evaluate.py scores against
                write_review(res, d / "review_unfilled_latest.csv") if row["status"] == "ok" else None
            elif not rv.exists() or row["status"] == "ok":
                write_review(res, rv)
            st = res["stats"]["word_share_pct"]
            dur = (json.loads((d / "transcript.json").read_text(encoding="utf-8")).get("duration_s")
                   if (d / "transcript.json").exists() else None)
            row.update(transcript_source=res.get("transcript_source", ""),
                       duration_min=round(dur / 60, 1) if dur else "",
                       turns=res["stats"]["turns_out"], coach_word_pct=st.get("COACH", 0),
                       customer_word_pct=st.get("CUSTOMER", 0),
                       other_word_pct=round(100 - st.get("COACH", 0) - st.get("CUSTOMER", 0), 1),
                       low_conf_turns=res["stats"]["low_confidence_turns"], issues=" | ".join(res["issues"][:5]))
        except (Exception, SystemExit) as e:  # noqa: BLE001
            row["status"] = f"error: {e}"
            traceback.print_exc()
        summary.append(row)

    with open(out / "summary.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0].keys()) if summary else ["call_id"])
        w.writeheader(); w.writerows(summary)
    # combined files across calls
    for name, combined, prefix in (("segmented.csv", "all_calls_segmented.csv", True),
                                   ("review.csv", "review_all_calls.csv", False)):
        with open(out / combined, "w", newline="", encoding="utf-8-sig") as f:
            w = None
            for c in calls:
                p = out / c["call_id"] / name
                if not p.exists():
                    continue
                with open(p, encoding="utf-8-sig") as g:
                    r = csv.reader(g); hdr = next(r)
                    if w is None:
                        w = csv.writer(f); w.writerow((["coach"] if prefix else []) + hdr)
                    for line in r:
                        w.writerow(([c.get("coach", "")] if prefix else []) + line)
    ok = sum(r["status"] in ("ok", "cached") for r in summary)
    print(f"Done. {ok}/{len(summary)} calls segmented -> {out}/ (summary.csv, review_all_calls.csv)")


if __name__ == "__main__":
    main()
