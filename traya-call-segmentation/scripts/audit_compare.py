"""Check the segmented transcript against the manual Convin audit, parameter by parameter.

Input: the auditor's parameter-level table (from the traya-convin-audit-pull(-plus) skill, exported to
CSV): one row per call x parameter, with columns like Call ID, Category, Parameter #, Parameter,
Critical?, Verdict, Points, Auditor note. Header names are matched loosely.

For every call that also has out/<call_id>/segmented.json, Claude reads the speaker-labelled
transcript and, for each audit parameter, decides Yes / No / NA and cites the turns it relied on.
The auditor's verdicts and notes are NOT shown to the model. The result is lined up with the auditor:

  agree                both said the same
  disagree             different verdict
  disagree_seg_suspect different verdict AND no cited turn is COACH, or a cited COACH turn is med/low confidence,
                       i.e. the mismatch may come from the Coach/Customer split, not the QA judgement

  python scripts/audit_compare.py --audit audits.csv --out out
  python scripts/audit_compare.py --audit audits.csv --out out --qa-prompt Traya_Presale_AutoQA_Calibration_Prompt.md

Writes out/audit_compare.csv (side by side) and out/audit_compare_report.md.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import mmss, retry  # noqa: E402
from segment_roles import call_llm, parse_json  # noqa: E402

COLS = {
    "call_id": ["call id", "call_id", "convin call id"],
    "category": ["category"],
    "param_no": ["parameter #", "param #", "parameter no", "q#", "question #"],
    "parameter": ["parameter", "question"],
    "critical": ["critical"],
    "verdict": ["verdict", "answer", "result"],
    "note": ["auditor note", "note", "comment", "remarks"],
    "coach": ["coach"],
}

DEFAULT_SYSTEM = """You are a QA auditor for Traya in-store (offline) presale hair consultations.
You get a transcript where every turn is already labelled with the speaker (COACH, CUSTOMER, COMPANION,
OTHER_STAFF, PHONE, UNCLEAR) and a list of audit parameters from the Convin form
"Offline Consultation - New Form Presales". For EACH parameter decide whether the COACH met it.

- Yes = the coach clearly did it; No = it was required and the coach did not do it (or did it wrongly);
  NA = not applicable in this call (e.g. referral / 2x2 regime only if an order was placed).
- Judge only what is in the transcript. Credit the COACH only for things said in COACH turns;
  something said by OTHER_STAFF (e.g. receptionist) does not count for the coach unless the parameter says so.
- Cite the turn numbers you relied on (up to 5). For a No, cite where it should have happened if possible.
- If a speaker label looks wrong for the turn you rely on, say so in "label_doubt".

Return ONLY JSON:
{"results":[{"param_key":"<key as given>","verdict":"Yes|No|NA","evidence_turns":[12,13],
  "reason":"<one line>","label_doubt":"<empty or which turn looks mislabelled and why>"}]}
Return one entry for every parameter, in the order given."""


def _find(header: list[str], keys: list[str], used: set[int]) -> int | None:
    for i, h in enumerate(header):
        hl = h.strip().lower()
        if i not in used and any(k == hl or k in hl for k in keys):
            return i
    return None


def read_audit(path: Path) -> dict[str, list[dict]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    header, used, cmap = rows[0], set(), {}
    for k in ["call_id", "param_no", "category", "critical", "verdict", "note", "coach", "parameter"]:
        i = _find(header, COLS[k], used)
        if i is not None:
            cmap[k] = i; used.add(i)
    if "call_id" not in cmap or "parameter" not in cmap or "verdict" not in cmap:
        raise SystemExit(f"Audit CSV needs Call ID, Parameter and Verdict columns. Got: {header}")
    by_call: dict[str, list[dict]] = defaultdict(list)
    for r in rows[1:]:
        rec = {k: (r[i].strip() if i < len(r) else "") for k, i in cmap.items()}
        m = re.search(r"\d{5,}", rec["call_id"])
        if not m or not rec["parameter"]:
            continue
        rec["call_id"] = m.group(0)
        rec["param_key"] = f"P{len(by_call[rec['call_id']]) + 1}"
        by_call[rec["call_id"]].append(rec)
    return by_call


def norm_verdict(v: str) -> str:
    v = (v or "").strip().lower()
    if v in ("yes", "y", "pass", "passed", "met", "1", "true"):
        return "Yes"
    if v in ("no", "n", "fail", "failed", "not met", "0", "false"):
        return "No"
    if v in ("na", "n/a", "not applicable", "-", ""):
        return "NA"
    return v.title()


def transcript_text(res: dict) -> str:
    return "\n".join(f"[T{t['turn']} {mmss(t['start'])}] {t['role']}"
                     + ("" if t["confidence"] == "high" else f" ({t['confidence']})") + f": {t['text']}"
                     for t in res["turns"])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--audit", required=True, help="auditor parameter table (CSV)")
    ap.add_argument("--out", default="out")
    ap.add_argument("--qa-prompt", help="your auto-QA prompt file; replaces the built-in instructions "
                                        "(the JSON output format above is still appended)")
    ap.add_argument("--labeller", default="claude-cli", choices=["claude-cli", "gemini", "claude-api"])
    ap.add_argument("--model")
    ap.add_argument("--only")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    out = Path(a.out)
    audit = read_audit(Path(a.audit))
    system = DEFAULT_SYSTEM
    if a.qa_prompt:
        system = (Path(a.qa_prompt).read_text(encoding="utf-8")
                  + "\n\n# TASK FOR THIS RUN (overrides any output format above)\n" + DEFAULT_SYSTEM)
    rows, missing = [], []
    for cid, params in audit.items():
        if a.only and cid not in a.only.split(","):
            continue
        sj = out / cid / "segmented.json"
        if not sj.exists():
            missing.append(cid); continue
        res = json.loads(sj.read_text(encoding="utf-8"))
        turns = {t["turn"]: t for t in res["turns"]}
        cache = out / cid / "audit_model.json"
        if cache.exists() and not a.force:
            model_out = json.loads(cache.read_text(encoding="utf-8"))
        else:
            plist = "\n".join(f"- {p['param_key']}: [{p.get('category','')}] {p['parameter']}"
                              + (" (Critical)" if p.get("critical", "").lower().startswith(("y", "crit")) else "")
                              for p in params)
            user = (f"CALL {cid} | coach: {res['meta'].get('coach') or params[0].get('coach') or '?'}\n\n"
                    f"AUDIT PARAMETERS:\n{plist}\n\nTRANSCRIPT (speaker-labelled):\n{transcript_text(res)}")
            print(f"== {cid}: checking {len(params)} parameters", file=sys.stderr)
            call = lambda: parse_json(call_llm(a.labeller, system, user, a.model))  # noqa: E731
            model_out = retry(call, tries=3, wait=3)
            cache.write_text(json.dumps(model_out, ensure_ascii=False, indent=1), encoding="utf-8")
        by_key = {}
        for i, r in enumerate(model_out.get("results", [])):  # models sometimes echo the whole line as key
            m_ = re.match(r"\s*(P\d+)", str(r.get("param_key", "")))
            by_key[m_.group(1) if m_ else f"P{i + 1}"] = r
        for p in params:
            m = by_key.get(p["param_key"], {})
            ev = [int(x) for x in m.get("evidence_turns", []) if str(x).isdigit() and int(x) in turns]
            ev_roles = sorted({turns[x]["role"] for x in ev})
            coach_ev = [x for x in ev if turns[x]["role"] == "COACH"]
            # customer turns are normal context (e.g. the objection itself); suspect the labels only when
            # no COACH turn backs the verdict, or a cited COACH turn is itself uncertain
            weak = bool(ev) and (not coach_ev or any(turns[x]["confidence"] != "high" for x in coach_ev))
            av, mv = norm_verdict(p["verdict"]), norm_verdict(m.get("verdict", ""))
            status = "agree" if av == mv else ("disagree_seg_suspect" if weak or m.get("label_doubt") else "disagree")
            if p["verdict"].strip().lower() in ("dependent",):
                status = "dependent"
            rows.append({"call_id": cid, "category": p.get("category", ""), "param_no": p.get("param_no", ""),
                         "parameter": p["parameter"], "critical": p.get("critical", ""),
                         "auditor_verdict": av, "pipeline_verdict": mv, "status": status,
                         "evidence": " | ".join(f"T{x} {mmss(turns[x]['start'])} {turns[x]['role']}" for x in ev),
                         "evidence_roles": ",".join(ev_roles), "model_reason": m.get("reason", ""),
                         "label_doubt": m.get("label_doubt", ""), "auditor_note": p.get("note", "")})

    if not rows:
        raise SystemExit(f"No calls in both the audit and {out}. Missing segmentation for: {missing}")
    with open(out / "audit_compare.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
    scored = [r for r in rows if r["status"] != "dependent"]
    agree = sum(r["status"] == "agree" for r in scored)
    seg = sum(r["status"] == "disagree_seg_suspect" for r in scored)
    L = ["# Pipeline vs manual audit (parameter level)", "",
         f"Calls: {len({r['call_id'] for r in rows})} | parameters compared: {len(scored)}"
         + (f" | calls in audit without segmentation: {', '.join(missing)}" if missing else ""), "",
         f"- **Agreement: {100*agree/len(scored):.1f}%** ({agree}/{len(scored)})",
         f"- Disagreements possibly caused by speaker labels: {seg}",
         f"- Other disagreements (QA judgement / transcript quality): {len(scored)-agree-seg}", "",
         "## Per call", "", "| Call | Params | Agree | Seg-suspect | Other |", "|---|---|---|---|---|"]
    for cid in dict.fromkeys(r["call_id"] for r in scored):
        rs = [r for r in scored if r["call_id"] == cid]
        a_ = sum(r["status"] == "agree" for r in rs); s_ = sum(r["status"] == "disagree_seg_suspect" for r in rs)
        L.append(f"| {cid} | {len(rs)} | {a_} ({100*a_/len(rs):.0f}%) | {s_} | {len(rs)-a_-s_} |")
    L += ["", "## Per parameter", "", "| Parameter | Compared | Agree |", "|---|---|---|"]
    for pname in dict.fromkeys(r["parameter"] for r in scored):
        rs = [r for r in scored if r["parameter"] == pname]
        a_ = sum(r["status"] == "agree" for r in rs)
        L.append(f"| {pname[:80]} | {len(rs)} | {100*a_/len(rs):.0f}% |")
    L += ["", "## Disagreements possibly caused by speaker labels", ""]
    for r in [r for r in scored if r["status"] == "disagree_seg_suspect"][:40]:
        L.append(f"- {r['call_id']} · {r['parameter'][:70]}: auditor **{r['auditor_verdict']}**, pipeline "
                 f"**{r['pipeline_verdict']}**. Evidence {r['evidence'] or '-'}. {r['label_doubt']}")
    (out / "audit_compare_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L[:12]))
    print(f"\n-> {out/'audit_compare.csv'}, {out/'audit_compare_report.md'}")


if __name__ == "__main__":
    main()
