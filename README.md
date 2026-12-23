# Expense Processing Pipeline

A small CLI tool that processes Example Ltd employee expense claims from `claims.csv`, checks the attached PDF invoices/receipts against `policy.md`, and writes the decisions to `results.csv`.

## How to run

You'll need Python 3.10+ (I ran it on Python 3.14) and a Google Gemini API key from [Google AI Studio](https://aistudio.google.com/api-keys).

1. Install dependencies:

```bash
python -m venv .venv
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

2. Set your API key:

Copy `.env.example` to `.env` and paste your key in:

```env
GEMINI_API_KEY=your_gemini_api_key_here
```

`.env` is in `.gitignore`, so it won't get committed. If you prefer, you can export `GEMINI_API_KEY` directly in your shell instead of using a `.env` file.

3. Run the script:

```bash
python main.py
```

Make sure `claims.csv`, the `documents/` folder, and `policy.md` are placed in the project root directory (or adjust the paths via flags). Output is saved to `results.csv` in the same folder.

If your files are located elsewhere, you can pass custom paths:

```bash
python main.py --claims path/to/claims.csv --docs path/to/documents --policy path/to/policy.md --output results.csv --audit-log audit_log.json
```

## Model choice

I used the **Google Gemini API** with **`gemini-3.5-flash-lite`** via the `google-genai` SDK.

- I followed the assignment's recommendation to use a Flash-Lite model to stay well within the free-tier limits for all 40 claims.
- I pinned `gemini-3.5-flash-lite` directly because `google-genai` 3.x targets the `v1` endpoint, where the floating `gemini-flash-lite-latest` alias returned `404`.
- PDFs are passed natively as `application/pdf` (no separate OCR needed), paired with a Pydantic schema (`ExtractedExpense`) for structured JSON output and `temperature=0.0` for consistent extraction.

## How it works

Instead of asking the LLM to make the final approval decision directly, I split the work in two: Gemini extracts facts from the PDF, and plain Python code applies the policy rules. That keeps the math and edge cases predictable.

1. **Load inputs:** `main.py` reads `claims.csv`, locates the PDFs, and loads `policy.md` so it can be included in the system prompt.
2. **Check for duplicates first:** Before making any API calls, `policy_engine.py` hashes each PDF with SHA-256 and checks both filenames and file contents across all claims. If the same document shows up more than once, *every* matching claim is flagged for `MANUAL_REVIEW` with the other claim ID(s) listed in the reasoning.
3. **Extract facts from each PDF:** `ai_client.py` sends each PDF along with its row from `claims.csv` to Gemini and validates the response against `ExtractedExpense` in `schemas.py`. It pulls out the main category (whichever has the largest total on mixed receipts), total amount and currency, whether it's a credit note, any alcohol items, personal vs. business purpose, client meal/name details, transport type, number of nights, and a short summary.
4. **Rate limits and retries:** Requests are spaced to stay at 14 RPM by default (about 4.3s apart). Temporary failures like `429`, `503`, and timeouts are retried up to 5 times with exponential backoff and a bit of jitter, while permanent errors (like an invalid API key) stop retrying immediately. On a real run, this recovered from several transient `503` spikes without stopping the batch.
5. **Apply policy rules:** `apply_policy()` in `policy_engine.py` runs the rules in order:
   - Duplicate document -> `MANUAL_REVIEW`
   - Credit note / negative amount -> `MANUAL_REVIEW`
   - Missing or non-EUR total -> `MANUAL_REVIEW`
   - Claim amount doesn't match the PDF total (`> 0.01 EUR`) -> `MANUAL_REVIEW`
   - Alcohol on the receipt -> `REJECTED`
   - Personal expense -> `REJECTED`
   - No clear business purpose -> `REJECTED`
   - Category limits:
     - `meal`: up to 30 EUR solo, up to 80 EUR with a client name stated (`MANUAL_REVIEW` if client name is missing, `REJECTED` over the limit)
     - `transport`: public transport and business taxis are `APPROVED`; anything else goes to `MANUAL_REVIEW`
     - `accommodation`: up to 120 EUR/night (`MANUAL_REVIEW` if nights can't be determined, `REJECTED` over the limit)
     - `equipment`, `software`, `services`: up to and including 200 EUR is `APPROVED`, anything over goes to `MANUAL_REVIEW`
     - `other`: `MANUAL_REVIEW`
6. **Validate and save:** Each row is checked for valid category/decision values and rounded to two decimal places before being written to `results.csv`. If the API fails completely on a single document after retries, that claim falls back to `MANUAL_REVIEW` instead of crashing the whole run.

## Files

- `main.py` — CLI flags, loading files, main loop, writing `results.csv`
- `ai_client.py` — rate limiter, retry logic, Gemini API call
- `policy_engine.py` — duplicate detection, policy rules, row validation
- `schemas.py` — Pydantic model for structured extraction
- `prompts.py` — builds the system prompt from `policy.md`
- `policy.md` — expense policy rules
- `results.csv` — saved output from a run over all 40 claims
- `audit_log.json` — compact JSON log recording each decision, UTC timestamp, amount, category, and model
- `tests/test_policy_engine.py` — unit tests for policy rules, duplicates, validation, and retry classification (`python -m unittest discover -s tests -v`)
- `requirements.txt` — Python dependencies
- `.env.example` — template for `GEMINI_API_KEY`

## What I'd improve with more time

- **Mocked end-to-end tests:** The policy rules, duplicate detection, and retry classification already have unit tests, so next I'd add integration tests with mocked Gemini responses to cover retry/backoff timing and the full CSV loop.
- **Caching and resuming:** Save extracted JSON per `(PDF hash, claim text hash, prompt version, model)` so I could tweak policy rules without re-calling the API, and resume cleanly if a run gets interrupted.
- **`Decimal` for money:** Switch from `float` to `Decimal` in `policy_engine.py` to avoid floating-point rounding quirks.
- **Foreign currency support:** Look up historical exchange rates for non-EUR receipts instead of sending all of them to `MANUAL_REVIEW`.
- **Better duplicate checks:** Compare extracted vendor, invoice number, date, and total in addition to file hashes, so re-scanned copies of the same receipt get caught too.
- **Richer audit output:** Extend `audit_log.json` with the full extracted JSON fields so a human reviewer can see the exact evidence behind each decision (and eventually plug that into a simple review UI).

## Bonus: protecting against regressions

If I were maintaining this over time and changing prompts or switching models, I'd keep two layers of checks:

1. **Fast unit tests on every PR:** Test `apply_policy()` and `find_duplicates()` with fixed `ExtractedExpense` fixtures. Zero API calls, instant feedback if a rule change breaks something.
2. **A small labeled eval set for model/prompt changes:** Put together a golden set of invoices covering the tricky cases (alcohol in different languages, mixed categories, credit notes, duplicates with different filenames, amount mismatches, missing client names, non-EUR receipts, and exact threshold values). Whenever the prompt, schema, or model changes, run the pipeline on that set and compare `category`, `amount_eur`, and `decision` (plus key flags like `has_alcohol`) against expected answers. I'd pay extra attention to false `APPROVED` results—for example approving a claim that has alcohol or a duplicate—and block the change if any of those regress.
3. **Basic monitoring in production:** Log the model name and prompt version per run, watch for sudden shifts in `MANUAL_REVIEW` or failure rates, and add reviewer overrides back into the eval set when real mistakes turn up.
