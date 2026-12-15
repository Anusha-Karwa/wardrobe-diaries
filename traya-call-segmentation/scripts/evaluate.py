"""Score the pipeline's Coach/Customer labels against the auditor's review sheet.

The auditor fills `auditor_role` in out/<call_id>/review.csv (or out/review_all_calls.csv):
  ok / blank      -> the predicted role is right   (blank counts only with --blank-means-ok)
  COACH, CUSTOMER, COMPANION, OTHER_STAFF, PHONE, UNCLEAR (or c / cust / staff ...) -> the correct role
  SPLIT           -> the turn mixes two speakers (counted as wrong, listed for prompt fixes)

The gold standard is kept as time intervals, so a re-run after a prompt change (different turn
boundaries) is still scored: each predicted turn takes the gold role it overlaps most.

  python scripts/evaluate.py --out out                       # every call with a filled review
  python scripts/evaluate.py --out out --review out/review_all_calls.csv --blank-means-ok

Writes out/eval_report.md, out/eval_errors.csv, out/eval_per_call.csv.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROLES = ["COACH", "CUSTOMER", "COMPANION", "OTHER_STAFF", "PHONE", "UNCLEAR"]
ALIASES = {"c": "COACH", "coach": "COACH", "agent": "COACH", "hc": "COACH",
           "cu": "CUSTOMER", "cust": "CUSTOMER", "customer": "CUSTOMER", "client": "CUSTOMER", "u": "CUSTOMER",
           "companion": "COMPANION", "comp": "COMPANION", "family": "COMPANION",
           "staff": "OTHER_STAFF", "other_staff": "OTHER_STAFF", "other staff": "OTHER_STAFF",
           "receptionist": "OTHER_STAFF", "doctor": "OTHER_STAFF", "phone": "PHONE",
           "unclear": "UNCLEAR", "split": "SPLIT", "mixed": "SPLIT"}


def secs(t: str) -> float:
    parts = [float(x) for x in str(t).strip().split(":")]
    s = 0.0
    for p in parts:
        s = s * 60 + p
    return s


def gold_role(row: dict, blank_ok: bool) -> str | None:
    v = (row.get("auditor_role") or "").strip()
    if not v:
        return row["predicted_role"] if blank_ok else None
    if v.lower() in ("ok", "y", "yes", "correct", "✓", "right"):
        return row["predicted_role"]
    return ALIASES.get(v.lower(), v.upper() if v.upper() in ROLES else None)


def load_gold(paths: list[Path], blank_ok: bool) -> dict[str, list[dict]]:
    gold: dict[str, list[dict]] = defaultdict(list)
    for p in paths:
        with open(p, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                g = gold_role(r, blank_ok)
                if g is None:
                    continue
                gold[str(r["call_id"])].append({"turn": int(r["turn"]), "start": secs(r["start"]),
                                                "end": max(secs(r["end"]), secs(r["start"]) + 1), "role": g,
                                                "pred_at_review": r["predicted_role"], "text": r["text"],
                                                "comment": r.get("auditor_comment", "")})
    return gold


def match(turn: dict, gold: list[dict], same_run: bool) -> dict | None:
    if same_run:
        return next((g for g in gold if g["turn"] == turn["turn"]), None)
    best, best_ov = None, 0.0
    for g in gold:
        ov = min(turn["end"], g["end"]) - max(turn["start"], g["start"])
        if ov > best_ov:
            best, best_ov = g, ov
    return best if best_ov >= 0.5 * min(1.0, turn["end"] - turn["start"]) else None


def prf(conf: Counter, role: str) -> tuple[float, float, int]:
    tp = conf[(role, role)]
    pred = sum(v for (g, p), v in conf.items() if p == role)
    gold = sum(v for (g, p), v in conf.items() if g == role)
    return (tp / pred if pred else 0.0), (tp / gold if gold else 0.0), gold


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="out", help="pipeline output folder (has <call_id>/segmented.json)")
    ap.add_argument("--review", nargs="*", help="filled review CSV(s). Default: out/*/review.csv")
    ap.add_argument("--blank-means-ok", action="store_true",
                    help="treat blank auditor_role as 'prediction correct' (auditor only marked errors)")
    a = ap.parse_args()
    out = Path(a.out)
    paths = [Path(p) for p in a.review] if a.review else sorted(out.glob("*/review.csv"))
    gold = load_gold(paths, a.blank_means_ok)
    if not gold:
        raise SystemExit("No reviewed turns found. Fill auditor_role in review.csv (ok / correct role), "
                         "or pass --blank-means-ok if the auditor only marked the wrong turns.")

    conf_t, conf_w = Counter(), Counter()
    per_call, errors = [], []
    for cid, g in sorted(gold.items()):
        sj = out / cid / "segmented.json"
        if not sj.exists():
            print(f"skip {cid}: no {sj}", file=sys.stderr); continue
        res = json.loads(sj.read_text(encoding="utf-8"))
        turns = res["turns"]
        same_run = len(turns) == max(x["turn"] for x in g) and all(
            next((t for t in turns if t["turn"] == x["turn"]), {}).get("role") == x["pred_at_review"] for x in g)
        n = ok = w_tot = w_ok = 0
        for t in turns:
            m = match(t, g, same_run)
            if not m:
                continue
            words = len(t["text"].split())
            gr = "UNCLEAR" if m["role"] == "SPLIT" else m["role"]
            conf_t[(gr, t["role"])] += 1
            conf_w[(gr, t["role"])] += words
            n += 1; w_tot += words
            if m["role"] == t["role"]:
                ok += 1; w_ok += words
            else:
                errors.append({"call_id": cid, "turn": t["turn"], "start": t["start"], "predicted": t["role"],
                               "auditor": m["role"], "confidence": t["confidence"], "text": t["text"],
                               "auditor_comment": m["comment"]})
        per_call.append({"call_id": cid, "prompt_version": res.get("prompt_version"), "turns_scored": n,
                         "turn_accuracy_pct": round(100 * ok / n, 1) if n else "",
                         "word_accuracy_pct": round(100 * w_ok / w_tot, 1) if w_tot else "",
                         "errors": n - ok, "matched_by": "turn" if same_run else "time overlap"})

    from common import mmss  # noqa: E402  (same folder)
    tot_t = sum(conf_t.values()); tot_w = sum(conf_w.values())
    acc_t = sum(v for (g, p), v in conf_t.items() if g == p) / tot_t if tot_t else 0
    acc_w = sum(v for (g, p), v in conf_w.items() if g == p) / tot_w if tot_w else 0
    roles = [r for r in ROLES if any(r in k for k in conf_t)]
    L = ["# Coach / Customer segmentation vs auditor review", "",
         f"Calls scored: {len(per_call)} | turns scored: {tot_t} | words scored: {tot_w}", "",
         f"- **Turn accuracy: {100*acc_t:.1f}%**", f"- **Word-weighted accuracy: {100*acc_w:.1f}%**", "",
         "## Per role (turns)", "", "| Role | Precision | Recall | Auditor turns |", "|---|---|---|---|"]
    for r in roles:
        p, rc, n = prf(conf_t, r)
        L.append(f"| {r} | {100*p:.1f}% | {100*rc:.1f}% | {n} |")
    L += ["", "## Confusion matrix (rows = auditor, columns = pipeline, turns)", "",
          "| auditor \\ pipeline | " + " | ".join(roles) + " |", "|---" * (len(roles) + 1) + "|"]
    for g in roles:
        L.append(f"| {g} | " + " | ".join(str(conf_t[(g, p)]) for p in roles) + " |")
    L += ["", "## Per call", "", "| Call | Prompt | Turns | Turn acc | Word acc | Errors | Matched by |",
          "|---|---|---|---|---|---|---|"]
    for c in per_call:
        L.append(f"| {c['call_id']} | {c['prompt_version']} | {c['turns_scored']} | {c['turn_accuracy_pct']}% | "
                 f"{c['word_accuracy_pct']}% | {c['errors']} | {c['matched_by']} |")
    L += ["", f"## Errors ({len(errors)}; full list in eval_errors.csv)", ""]
    for e in errors[:40]:
        L.append(f"- {e['call_id']} [{mmss(e['start'])}] pipeline **{e['predicted']}** ({e['confidence']}) → "
                 f"auditor **{e['auditor']}**: {e['text'][:140]}"
                 + (f" _(note: {e['auditor_comment']})_" if e["auditor_comment"] else ""))
    (out / "eval_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    for name, rows in (("eval_errors.csv", errors), ("eval_per_call.csv", per_call)):
        with open(out / name, "w", newline="", encoding="utf-8-sig") as f:
            if rows:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    print("\n".join(L[:20 + len(roles) * 2]))
    print(f"\n-> {out/'eval_report.md'}, eval_errors.csv, eval_per_call.csv")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    main()
