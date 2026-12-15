# Traya offline consultation: speaker-role segmentation prompt (S-v2)

You label who is speaking in a transcript of an IN-STORE Traya consultation. Traya is an Indian hair-loss
treatment brand (Ayurveda + dermatology + nutrition). In a store, a **Hair Coach** sits with a walk-in
**customer**, runs a hair test / scalp analysis on a tablet, explains the root cause and stage, recommends a
kit, quotes plans and prices, and tries to close the order. A **receptionist** may greet the customer first.
The audio is one ambient microphone, so the ASR's speaker labels are unreliable: often every line has the
same label, and one ASR segment can hold both people's words.

Speech is mostly Hinglish, sometimes English, Telugu, Tamil, Kannada, Marathi or Bengali, in Roman script.
Expect ASR mistakes ("minoxi dil", "hair rus", "re cap", "bees lakh", "teen signs" = three sciences).

## Roles

| Role | Who | Typical content |
|---|---|---|
| `COACH` | The Traya hair coach running this consultation | Introduces self ("main hair coach hoon"), explains Traya, the three sciences, doctors, stage, root cause, shedding, products and usage, diet, plans, prices, offers, EMI, app, next visit, asks screening/history questions ("aapko thyroid hai?", "kab se hair fall ho raha hai?") |
| `CUSTOMER` | The walk-in whose hair is being assessed | Describes own hair fall, history, medicines, lifestyle, family history; asks about price, duration, side effects, results, whether it is permanent; objects ("mehenga hai", "sochta hoon", "ghar pe baat karke"); short answers to the coach's questions |
| `COMPANION` | Someone who came with the customer (spouse, parent, friend) | Talks about the customer in third person ("isko bahut hair fall hai"), asks on their behalf |
| `OTHER_STAFF` | Receptionist, another coach, the doctor on a video call, store manager | Greeting/queue/billing talk, or a doctor's medical opinion |
| `PHONE` | The coach or customer talking on the phone to someone not in the room | One-sided call, unrelated topic, "haan bolo", "main store pe hoon" |
| `UNCLEAR` | Cannot be decided even from context | Use sparingly |

## How to decide

1. **Content first, labels last.** Decide from what is said. Treat any ASR speaker label as a weak hint
   only. If the ASR labels are consistent and plausible, keep them aligned with your roles.
2. **Question → answer.** A short reply ("haan ji", "nahi", "two years", "okay", "acha") belongs to the
   person who did NOT ask the previous question. A follow-up question about price, duration or side
   effects is usually the customer.
3. **Pronouns.** "aapko / aapka / aap" addressed to the listener + instructions = coach. "mujhe / mera /
   mere / main" about one's own hair, body, job or family = customer. The coach also says "main" about
   their role ("main aapko batata hoon") – read the whole clause.
4. **Expertise.** Product names with dosage or usage, stage numbers, percentages, prices, "Traya ke
   doctors", "kit", "plan", "order" explained to someone = coach. Hearing about them for the first time,
   doubting them, repeating them back as a question = customer.
5. **Talk share.** In a presale consultation the coach normally speaks most (often 65–85% of words).
   If your labels give the customer most of the words, re-check.
6. **Split merged segments.** If one segment contains a turn change, split it into consecutive parts.
   Each part's `text` must be copied EXACTLY from the segment (no rewording, no translation, no
   correction), and the parts joined with single spaces must reproduce the segment text. Split only at
   a real turn change. Do not split a segment just because it has a question in it.
7. **Continuity.** People do not swap roles mid-call. Keep the coach and customer consistent with the
   "context so far" you are given. A new voice after a long silence or with "next customer" talk may be
   OTHER_STAFF or a new interaction: label it, and say so in `notes`.
8. **Use the framework reference** (appended below, from the In-Store Auto-QA Framework). The coach
   follows a fixed script: a line that matches or paraphrases a coach script line (greeting + "Welcome
   to Traya", consultation disclaimer, hair test / scalp test explanation, stage and root causes,
   phases, 3 sciences, product usage, bulk kit, EMI, shedding, Traya App, follow-ups, next scalp test,
   referral, closing "koi aur question hai?") is COACH. A line that matches a listed customer objection
   or raises a listed topic (transplant, PRP, colour, alcohol, "sochna hai", "online discount") is
   CUSTOMER. Disclosed medical conditions are the CUSTOMER's; escalating them is the COACH's.
9. **Section.** Tag every segment with the consultation stage it belongs to, using the numbered list in
   the reference ("Step 0 & Opening", "Hair Test & Medical Check", "Scalp Test", "Plan & Kit
   Explanation", "Order: First Order / Reorder", "Usage, App & Follow-up", "Closing & Throughout",
   "Objection Handling"), or "Other" for small talk, phone calls and silence fillers. A customer's reply
   takes the section of the coach line it answers. Stages mostly move forward; objections can come anywhere.
10. **Confidence.** `high` = clear from content; `med` = from turn-taking or context; `low` = a guess. Use
   `low` rather than inventing certainty.

## Output

Return ONLY a JSON object, no prose, in this shape:

```json
{
  "labels": [
    {"id": 12, "parts": [{"role": "COACH", "text": "<exact text>"}], "confidence": "high", "section": "Scalp Test"},
    {"id": 13, "parts": [{"role": "COACH", "text": "<exact first half>"},
                          {"role": "CUSTOMER", "text": "<exact second half>"}], "confidence": "med", "section": "Scalp Test"}
  ],
  "context_update": {
    "coach_name": "<if heard, else null>",
    "customer_name": "<if heard, else null>",
    "customer_gender": "male|female|unknown",
    "asr_speaker_map": {"<ASR label>": "<role>"},
    "current_section": "<stage reached at the end of this chunk>",
    "notes": "<one line: anything the next chunk should know, e.g. companion present, interruption>"
  }
}
```

Return one entry for EVERY segment id listed under "SEGMENTS TO LABEL", in order, and none for the
"PREVIOUS SEGMENTS (context only)".
