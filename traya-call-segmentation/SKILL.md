---
name: traya-call-segmentation
description: Pipeline for Traya offline presale consultation recordings - transcribe (local Whisper, Deepgram or AssemblyAI), label every line as Coach or Customer (plus companion, other staff, phone), and score the result against the manual Convin QA audit (auditor review sheet + parameter-level audit comparison).
---

# Traya: transcribe Convin recordings and separate Coach vs Customer

Use this when the user wants transcripts of in-store (offline) presale consultations with speakers
separated, e.g. "transcribe the calls in the Convin recording links sheet", "segment call 6373416 into
coach and customer", "relabel the LeadVision transcripts". The output feeds the auto-QA prompt
(`Traya_Presale_AutoQA_Calibration_Prompt.md`, rule G5 speaker labels) and is checked by the user
against the manual audit on Convin.

## Why this is needed

- Convin's Transcript tab for these calls is usually empty ("No Data").
- Traya's existing transcripts ("Transcripts JSON" Drive folder, LeadVision Speech) mark every segment as
  `agent`, and single segments often contain both people's words.
- In-store audio is one ambient mic, so ASR diarization alone is unreliable. Roles are therefore
  decided by an LLM from content and turn-taking (`prompts/segmentation_prompt.md`), with the ASR
  speaker IDs used only as a hint. Merged segments get split, with the exact ASR text kept.

## Inputs

| What | Where |
|---|---|
| Call list + signed recording URLs | Sheet "Pre-Sales calls - Convin recording links (<date>)": columns `Convin call ID`, `Call date`, `Coach`, `Order ID / lead`, `Sheet score`, `Convin call page (permanent)`, `Recording URL (signed)`. Export as CSV (File → Download → CSV) or read with the Google Sheets connector and write a CSV with those headers. |
| Recording | `Recording URL (signed)` = `…r2.cloudflarestorage.com/convin-trayahealth-apac-media/meeting/<call_id>/recorded_media.m4a?X-Amz-…`. **Signed URLs expire after 24 h** (`X-Amz-Date` + `X-Amz-Expires=86400`). The scripts detect expiry. For a fresh link open `https://trayahealth.convin.ai/call/<call_id>/stats` and copy the recording URL again, or download the .m4a and pass `--file`. |
| Existing transcripts (optional) | Drive folder "Transcripts JSON" (LeadVision format). Import with `--provider leadvision`. |

## Setup (once, in Claude Code)

```bash
pip install -r requirements.txt      # + ffmpeg on PATH
# Default: --provider whisper (local faster-whisper, no key; first run downloads ~1.6 GB model)
#          --labeller claude-cli (uses your Claude Code login)
# Gemini: --provider gemini (transcribe + speaker separation) and/or --labeller gemini.
#   Key in env GEMINI_API_KEY, or in a cloud session as a network secret for
#   generativelanguage.googleapis.com sent as Authorization: Bearer (uses the OpenAI-compatible endpoint).
# Optional: export DEEPGRAM_API_KEY / ASSEMBLYAI_API_KEY (better diarization), ANTHROPIC_API_KEY (--labeller claude-api)
```

Never print or commit keys. If a key is missing, ask the user to set it; don't paste it into files.

## Framework reference (who says what)

Labelling uses the In-Store Auto-QA Framework so coach lines are recognised from the script. Build the
reference once per framework version (writes `prompts/framework_reference.md`, kept out of git):
```bash
python scripts/build_framework_reference.py "Traya_FINAL_In-Store_Auto-QA_Framework_14_Dec.xlsx"
```
Every turn is also tagged with its consultation stage (Step 0 & Opening, Hair Test & Medical Check,
Scalp Test, Plan & Kit Explanation, Order, Usage/App/Follow-up, Closing, Objection Handling, Other):
`section` column in the CSVs, `=== stage ===` headers in segmented.txt, stage start times in `stats.sections`.

## Pipeline

```
recording(s) --run_batch.py--> out/<call_id>/segmented.txt|csv|json + review.csv
                                     |                         |
                        audit_compare.py <- auditor audit.csv  auditor fills review.csv
                                     |                         |
                     audit_compare_report.md            evaluate.py -> eval_report.md
```

1. **Segment.** Input is a recording file, a folder of recordings, signed URLs, or the manifest CSV.
   **Recommended: Gemini** (`--provider gemini`): verbatim Romanised Hinglish, real speaker separation
   (S1/S2 by voice), timestamps within ~1 s. In testing it beat local Whisper, which dropped lines,
   mixed Devanagari in and cannot tell voices apart. Use Whisper only when no Gemini key is available.
   ```bash
   python scripts/run_batch.py --audio recordings/ --out out --provider gemini --labeller gemini   # recommended
   python scripts/run_batch.py --audio recordings/ --out out                 # call ID = digits in filename
   python scripts/run_batch.py --audio 6373416.m4a --out out --coach "Priyanka Rathod"
   python scripts/run_batch.py --url "<signed url>" --out out
   python scripts/run_batch.py --manifest calls.csv --out out                # recordings-links sheet export
   python scripts/run_batch.py --audio recordings/ --out out --provider gemini --labeller gemini   # all Gemini
   # --provider gemini|deepgram|assemblyai  --gemini-model gemini-3.5-flash   --whisper-model large-v3|medium   --language hi
   # --only 6373416   --force (redo all)   --relabel (keep transcript, redo labels after a prompt change)
   ```
   Existing LeadVision transcript (no audio needed):
   ```bash
   python scripts/transcribe.py --provider leadvision --file recorded_media_6_.json --call-id <id> --out out/<id>
   python scripts/segment_roles.py --transcript out/<id>/transcript.json --out out/<id> --call-id <id> --coach "<name>"
   ```
   Manifest columns: `Convin call ID`, `Call date`, `Coach`, `Order ID / lead`, `Sheet score`,
   `Recording URL (signed)`. Signed URLs expire after 24 h; expired rows get status `url_expired`
   (fresh link from `https://trayahealth.convin.ai/call/<call_id>/stats`, or download the .m4a and use `--audio`).
2. **Check the output** (per call in `out/<call_id>/`): `segmented.txt` (`[mm:ss] COACH: ...`, `[med]`/`[low]`
   mark less certain turns), `segmented.csv`, `segmented.json` (with `stats` and `issues`). Across calls:
   `out/summary.csv`, `out/all_calls_segmented.csv`. Coach word share is usually 65-85%; read the first
   2 minutes and 3 `[low]` turns of each call.
3. **Score speaker labels against the auditor.** The auditor opens `out/review_all_calls.csv` (or each
   `out/<call_id>/review.csv`), listens along, and fills `auditor_role`: `ok` if right, else the correct
   role (`COACH`, `CUSTOMER`, `COMPANION`, `OTHER_STAFF`, `PHONE`, `SPLIT` for a mixed turn), plus an
   optional `auditor_comment`. Then:
   ```bash
   python scripts/evaluate.py --out out                     # or --review out/review_all_calls.csv
   python scripts/evaluate.py --out out --blank-means-ok    # auditor only marked the wrong turns
   ```
   -> `eval_report.md` (turn + word-weighted accuracy, per-role precision/recall, confusion matrix,
   per call, error list), `eval_errors.csv`, `eval_per_call.csv`. A filled review.csv is never
   overwritten; after `--relabel` turns are matched to the auditor's by time overlap, so prompt
   versions can be compared on the same gold set.
4. **Compare with the manual Convin audit (parameter level).** Get the auditor's table with the
   `traya-convin-audit-pull-plus` skill and save it as CSV (Call ID, Category, Parameter #, Parameter,
   Critical?, Verdict, Points, Auditor note). Then:
   ```bash
   python scripts/audit_compare.py --audit audits.csv --out out
   python scripts/audit_compare.py --audit audits.csv --out out --qa-prompt Traya_Presale_AutoQA_Calibration_Prompt.md
   ```
   Claude judges each parameter from the speaker-labelled transcript (auditor verdicts hidden) and cites
   turns. `audit_compare.csv` puts it next to the auditor: `agree`, `disagree`, or
   `disagree_seg_suspect` (evidence turn is not COACH or is med/low confidence, i.e. likely a speaker-label
   problem). `audit_compare_report.md` gives agreement per call and per parameter.
5. **Improve.** Record systematic errors from `eval_errors.csv` / seg-suspect rows as new rules in
   `prompts/segmentation_prompt.md`, bump its version (`S-v2` ...), run `run_batch.py --relabel`, then
   `evaluate.py` again and compare.

## Roles

`COACH`, `CUSTOMER`, `COMPANION` (came with the customer), `OTHER_STAFF` (receptionist, other coach,
doctor on video), `PHONE` (one-sided phone call), `UNCLEAR`. Definitions and decision rules are in the
prompt file.

## Notes

- Long calls (30–60 min) are labelled in chunks of 60 segments with the last 8 labelled segments and a
  running context (coach/customer names, gender, ASR speaker map) carried forward.
- If the model alters text while splitting, the script keeps the original segment whole and marks it
  `low` (listed in `issues`). Transcript text is never rewritten.
- `--labeller heuristic` is a keyword baseline for smoke tests only; don't use it for QA.
- Whisper has no diarization (every segment is `S?`); roles come from content, which the prompt is built
  for. It writes a mix of Roman and Devanagari script; the labeller handles both. VAD silence is 400 ms
  (the 2 s default merged turns and dropped whole lines in testing). CPU speed: roughly 1x real time with
  `large-v3-turbo` on 4 cores; use `--whisper-model medium` for speed or a GPU for long batches.
- Deepgram `nova-3` with `language=multi` handles Hindi-English code-switching. For Telugu/Tamil-heavy
  stores try `--provider assemblyai` or `--language te`, and check the provider's current language list.
