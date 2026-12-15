"""Turn the In-Store Auto-QA Framework workbook into prompts/framework_reference.md, the speaker reference
the labeller reads (segment_roles.py appends it to the segmentation prompt).

  python scripts/build_framework_reference.py "Traya_FINAL_In-Store_Auto-QA_Framework_14_Dec.xlsx"

From the 'FINAL In-Store Framework' tab it takes, per sub-parameter:
  - the script lines in quotes (Hinglish preferred) under PASS condition -> what the COACH says
  - for 'Objection Handling' rows, the quoted objection in the sub-parameter name -> what the CUSTOMER says
and the parameter groups, used as the `section` tag on each turn.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "prompts" / "framework_reference.md"
QUOTE = re.compile(r"[“\"]([^”\"]{12,400})[”\"]")


def main(xlsx: str, name: str | None = None) -> None:
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb["FINAL In-Store Framework"] if "FINAL In-Store Framework" in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    groups: list[str] = []
    coach: list[tuple[str, str, list[str]]] = []
    customer: list[str] = []
    group = ""
    for r in rows[1:]:
        r = [("" if c is None else str(c)) for c in r] + [""] * 9
        if r[0].strip():
            group = r[0].strip()
            if group not in groups:
                groups.append(group)
        sub, passc = r[1].strip(), r[5]
        if not sub:
            continue
        if group.lower().startswith("objection"):
            m = re.match(r"[“\"](.+?)[”\"]", sub)
            customer.append(f"“{m.group(1)}”" if m else
                            "topic: " + re.sub(r"\s*\((CRITICAL|added[^)]*)\)", "", sub))
        lines = []
        for line in passc.splitlines():
            if "english" in line.lower()[:20]:
                continue  # keep the Hinglish version of each script line; English is a translation
            lines += [q.strip() for q in QUOTE.findall(line)]
        lines = list(dict.fromkeys(lines))[:3]
        if lines and not group.lower().startswith(("cx parameters", "sop")):
            coach.append((group, re.sub(r"\s*\((CRITICAL|added[^)]*)\)", "", sub), lines))

    sections = [g for g in groups if not g.lower().startswith(("cx parameters", "sop"))]
    out = [
        "## Reference: Traya In-Store Auto-QA Framework (14 Dec) — who says what",
        "",
        f"Source: {name or Path(xlsx).name}. The coach follows a fixed script; lines close to the ones below are COACH.",
        "The customer's side is the answers to these steps, plus the objections listed after.",
        "",
        "### Consultation order (use for the `section` tag)",
        "",
    ]
    out += [f"{i}. {g}" for i, g in enumerate(sections, 1)]
    out += ["", "### Coach script lines by step (COACH says these, or close variants)", ""]
    for g, sub, lines in coach:
        out.append(f"- **{g} / {sub}**: " + " | ".join(f"“{q[:220]}”" for q in lines))
    out += ["", "### Customer objections and questions (CUSTOMER says these, or close variants)", ""]
    out += [f"- {c}" for c in customer]
    out += ["", "Medical conditions in 'SOP - Doctor Consultation Needed' (migraine, BP, heart, pregnancy, liver,",
            "IBS, under 18...) are usually DISCLOSED BY THE CUSTOMER and then acted on by the coach (escalate,",
            "book doctor consult). A doctor speaking on a video/phone call is OTHER_STAFF."]
    OUT.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"{len(sections)} sections, {len(coach)} coach steps, {len(customer)} customer objections -> {OUT}")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
