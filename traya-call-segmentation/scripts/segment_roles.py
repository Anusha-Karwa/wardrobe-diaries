"""Label each transcript segment as COACH / CUSTOMER / COMPANION / OTHER_STAFF / PHONE / UNCLEAR,
splitting ASR segments that contain a turn change, then merge into turns.

Labellers (--labeller):
  claude-api  Anthropic API (env ANTHROPIC_API_KEY). Model via --model (default claude-sonnet-5-5).
  claude-cli  Claude Code in headless mode (`claude -p`), uses your Claude Code login. No API key needed.
  gemini      Gemini API (env GEMINI_API_KEY or proxy). Model via --model (default gemini-3.5-flash).
  heuristic   Keyword baseline, no LLM. Only for smoke tests; do not use for QA.

Usage:
  python segment_roles.py --transcript out/6373416/transcript.json --out out/6373416 --labeller claude-cli
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import mmss, normalise_any, retry, write_review, write_segmented  # noqa: E402

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "segmentation_prompt.md"
# Built from the In-Store Auto-QA Framework xlsx by build_framework_reference.py; appended when present.
FRAMEWORK_PATH = PROMPT_PATH.parent / "framework_reference.md"
ROLES = {"COACH", "CUSTOMER", "COMPANION", "OTHER_STAFF", "PHONE", "UNCLEAR"}
CHUNK = 60        # segments labelled per LLM call
CONTEXT = 8       # previously labelled segments shown for continuity


def _norm(s: str) -> str:
    return " ".join(s.split()).lower()


# ------------------------------------------------------------------ LLMs

def call_claude_api(system: str, user: str, model: str) -> str:
    import anthropic

    client = anthropic.Anthropic()
    msg = client.messages.create(model=model, max_tokens=16000, system=system,
                                 messages=[{"role": "user", "content": user}])
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def call_claude_cli(system: str, user: str, model: str | None) -> str:
    exe = shutil.which("claude")
    if not exe:
        raise SystemExit("`claude` CLI not found on PATH. Use --labeller claude-api instead.")
    cmd = [exe, "-p", "--output-format", "text", "--append-system-prompt", system]
    if model:
        cmd += ["--model", model]
    r = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=900)
    if r.returncode:
        raise RuntimeError(r.stderr[-2000:])
    return r.stdout


def call_llm(labeller: str, system: str, user: str, model: str | None) -> str:
    if labeller == "claude-api":
        return call_claude_api(system, user, model or "claude-sonnet-5-5")
    if labeller == "gemini":
        from gemini import call_gemini
        return call_gemini(system, user, model)
    return call_claude_cli(system, user, model)


def parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("No JSON in model output")
    return json.loads(m.group(0))


# ------------------------------------------------------------- heuristic

COACH_CUES = r"\b(traya|kit|scalp|stage|minox\w*|hair ?ras|recap|doctor|diet|plan|months?|order|aapk[oa]|aap|" \
             r"karna hai|lena hai|lagana|daily|offer|emi|percent|science|ayurved\w*|derma\w*|nutrition|app)\b"
CUST_CUES = r"\b(mera|meri|mere|mujhe|main|hum|kitna|kitne|kab tak|side ?effect|mehenga|sochta|sochti|" \
            r"ghar pe|permanent|guarantee|kya|kyun)\b"


def heuristic_labels(segs: list[dict]) -> list[dict]:
    out = []
    for s in segs:
        t = s["text"].lower()
        c, u = len(re.findall(COACH_CUES, t)), len(re.findall(CUST_CUES, t))
        words = len(t.split())
        if c > u or (c == u and words > 12):
            role = "COACH"
        elif u > c:
            role = "CUSTOMER"
        else:
            role = "UNCLEAR"
        out.append({"id": s["id"], "parts": [{"role": role, "text": s["text"]}], "confidence": "low"})
    return out


# ------------------------------------------------------------------ core

def build_user_msg(chunk: list[dict], prev: list[dict], ctx: dict, meta: dict) -> str:
    lines = ["CALL META: " + json.dumps({k: v for k, v in meta.items() if v}, ensure_ascii=False),
             "CONTEXT SO FAR: " + json.dumps(ctx, ensure_ascii=False), "",
             "PREVIOUS SEGMENTS (context only, already labelled):"]
    lines += [f"  [{p['id']}] {mmss(p['start'])} {p['role']}: {p['text']}" for p in prev] or ["  (start of call)"]
    lines += ["", "SEGMENTS TO LABEL:"]
    lines += [f"  [{s['id']}] {mmss(s['start'])}-{mmss(s['end'])} asr={s['asr_speaker']}: {s['text']}"
              for s in chunk]
    return "\n".join(lines)


def validate(label: dict | None, seg: dict) -> tuple[list[dict], str, bool]:
    """Return (parts, confidence, ok). Falls back to one part if the split text doesn't match."""
    if not label or not label.get("parts"):
        return [{"role": "UNCLEAR", "text": seg["text"]}], "low", False
    parts = [{"role": (p.get("role") or "UNCLEAR").upper(), "text": " ".join(str(p.get("text", "")).split())}
             for p in label["parts"]]
    for p in parts:
        if p["role"] not in ROLES:
            p["role"] = "UNCLEAR"
    conf = label.get("confidence", "med") if label.get("confidence") in ("high", "med", "low") else "med"
    if len(parts) == 1 or _norm(" ".join(p["text"] for p in parts)) == _norm(seg["text"]):
        if len(parts) == 1:
            parts[0]["text"] = seg["text"]
        return parts, conf, True
    main = max(parts, key=lambda p: len(p["text"]))["role"]  # split text was altered: keep original text
    return [{"role": main, "text": seg["text"]}], "low", False


def segment(transcript: dict, labeller: str, model: str | None, meta: dict) -> dict:
    segs = transcript["segments"]
    system = PROMPT_PATH.read_text(encoding="utf-8")
    if FRAMEWORK_PATH.exists():
        system += "\n\n" + FRAMEWORK_PATH.read_text(encoding="utf-8")
    prompt_version = re.search(r"\((S-v[\w.]+)\)", system).group(1) if "(S-v" in system else "?"
    ctx: dict = {}
    labelled: list[dict] = []   # flat list of parts with timing
    issues: list[str] = []
    for i in range(0, len(segs), CHUNK):
        chunk = segs[i:i + CHUNK]
        if labeller == "heuristic":
            labels = heuristic_labels(chunk)
        else:
            user = build_user_msg(chunk, labelled[-CONTEXT:], ctx, meta)
            call = lambda: parse_json(call_llm(labeller, system, user, model))  # noqa: E731
            resp = retry(call, tries=3, wait=3)
            labels = resp.get("labels", [])
            ctx.update({k: v for k, v in (resp.get("context_update") or {}).items() if v})
        by_id = {int(l["id"]): l for l in labels if str(l.get("id", "")).isdigit() or isinstance(l.get("id"), int)}
        for s in chunk:
            parts, conf, ok = validate(by_id.get(s["id"]), s)
            section = str((by_id.get(s["id"]) or {}).get("section") or (labelled[-1]["section"] if labelled else "")
                          or "Other")
            if not ok:
                issues.append(f"segment {s['id']}: label missing or split text altered; kept whole")
            total = sum(len(p["text"]) for p in parts) or 1
            t0 = s["start"]
            for p in parts:  # split timing proportionally to characters
                dur = (s["end"] - s["start"]) * len(p["text"]) / total
                labelled.append({"id": s["id"], "start": t0, "end": t0 + dur, "role": p["role"], "text": p["text"],
                                 "confidence": conf, "asr_speaker": s["asr_speaker"], "split": len(parts) > 1,
                                 "section": section})
                t0 += dur
        print(f"  labelled {min(i + CHUNK, len(segs))}/{len(segs)} segments", file=sys.stderr)

    # merge consecutive parts of the same role into turns
    turns: list[dict] = []
    rank = {"low": 0, "med": 1, "high": 2}
    for p in labelled:
        if turns and turns[-1]["role"] == p["role"] and turns[-1]["section"] == p["section"] and p["start"] - turns[-1]["end"] < 8 \
                and p["end"] - turns[-1]["start"] < 45:  # keep turns short so mm:ss evidence stays precise
            t = turns[-1]
            t["text"] += " " + p["text"]
            t["end"] = p["end"]
            if p["id"] not in t["segment_ids"]:
                t["segment_ids"].append(p["id"])
            t["was_split"] = t["was_split"] or p["split"]
            if rank[p["confidence"]] < rank[t["confidence"]]:
                t["confidence"] = p["confidence"]
        else:
            turns.append({"turn": len(turns) + 1, "start": p["start"], "end": p["end"], "role": p["role"],
                          "text": p["text"], "confidence": p["confidence"], "asr_speaker": p["asr_speaker"],
                          "segment_ids": [p["id"]], "was_split": p["split"], "section": p["section"]})

    words = {}
    for t in turns:
        words[t["role"]] = words.get(t["role"], 0) + len(t["text"].split())
    tot = sum(words.values()) or 1
    stats = {
        "segments_in": len(segs), "turns_out": len(turns),
        "segments_split": len({p["id"] for p in labelled if p["split"]}),
        "word_share_pct": {r: round(100 * w / tot, 1) for r, w in sorted(words.items())},
        "low_confidence_turns": sum(t["confidence"] == "low" for t in turns),
        "asr_speakers": sorted({s["asr_speaker"] for s in segs}),
        "sections": {sec: {"start": mmss(min(t["start"] for t in turns if t["section"] == sec)),
                           "turns": sum(t["section"] == sec for t in turns)}
                     for sec in dict.fromkeys(t["section"] for t in turns)},
    }
    if stats["word_share_pct"].get("CUSTOMER", 0) > stats["word_share_pct"].get("COACH", 0):
        issues.append("Customer has more words than coach: unusual for a presale consult, review labels")
    return {"call_id": transcript.get("call_id") or meta.get("call_id"), "meta": meta,
            "transcript_source": transcript.get("source"), "labeller": labeller + (f":{model}" if model else ""),
            "prompt_version": prompt_version, "context": ctx, "stats": stats, "issues": issues, "turns": turns}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--transcript", required=True, help="transcript.json (normalised) or a raw provider/LeadVision file")
    ap.add_argument("--out", required=True)
    ap.add_argument("--labeller", default="claude-cli", choices=["claude-cli", "gemini", "claude-api", "heuristic"])
    ap.add_argument("--model")
    ap.add_argument("--call-id")
    ap.add_argument("--coach")
    a = ap.parse_args()
    tr = normalise_any(json.loads(Path(a.transcript).read_text(encoding="utf-8")), a.call_id)
    res = segment(tr, a.labeller, a.model, {"call_id": a.call_id or tr.get("call_id"), "coach": a.coach})
    write_segmented(res, Path(a.out))
    if not (Path(a.out) / "review.csv").exists():
        write_review(res, Path(a.out) / "review.csv")
    print(json.dumps(res["stats"], indent=1))
    for i in res["issues"][:20]:
        print("ISSUE:", i)
