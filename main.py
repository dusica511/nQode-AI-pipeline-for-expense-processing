import csv
import hashlib
import os
import time
from pathlib import Path
from typing import Tuple

from dotenv import load_dotenv
from google import genai
from google.genai import types

from prompts import SYSTEM_INSTRUCTION
from schemas import ExtractedExpense

load_dotenv()

API_KEY = os.getenv("GEMINI_API_KEY")
if not API_KEY:
    raise ValueError("Nije pronadjen GEMINI_API_KEY u .env fajlu!")

client = genai.Client(api_key=API_KEY)

MODEL_NAME = "gemini-flash-lite-latest"
CLAIMS_FILE = Path(r"E:\nQode\Zadatak\claims.csv")
DOCS_DIR = Path(r"E:\nQode\Zadatak\documents\documents")
RESULTS_FILE = Path("results.csv")

# Free tier Flash-Lite: ~15 RPM -> 4.2s izmedju zahteva (~14 RPM)
MIN_SECONDS_BETWEEN_CALLS = 4.2
_last_call_ts = 0.0


def rate_limit_wait() -> None:
    global _last_call_ts
    elapsed = time.time() - _last_call_ts
    if elapsed < MIN_SECONDS_BETWEEN_CALLS:
        time.sleep(MIN_SECONDS_BETWEEN_CALLS - elapsed)
    _last_call_ts = time.time()


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_with_ai(claim: dict, pdf_path: Path, max_retries: int = 3) -> ExtractedExpense:
    pdf_bytes = pdf_path.read_bytes()
    claim_context = (
        f"Claim ID: {claim['id']}\n"
        f"Employee: {claim['employee']}\n"
        f"Submitted date: {claim['submitted_date']}\n"
        f"Claimed amount (EUR): {claim['amount_eur']}\n"
        f"Description: {claim['description']}\n"
        f"Document filename: {claim['document']}"
    )

    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            rate_limit_wait()
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=[
                    types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
                    claim_context,
                ],
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION,
                    response_mime_type="application/json",
                    response_schema=ExtractedExpense,
                    temperature=0.0,
                ),
            )
            return ExtractedExpense.model_validate_json(response.text)
        except Exception as err:
            last_error = err
            wait_s = 5 * (2 ** (attempt - 1))  # 5s, 10s, 20s
            print(f"  [Attempt {attempt}/{max_retries} failed for {claim['id']}]: {err}")
            if attempt < max_retries:
                time.sleep(wait_s)

    raise RuntimeError(f"AI extraction failed after {max_retries} attempts: {last_error}")


def apply_policy(
    claim_amount: float,
    extracted: ExtractedExpense,
    is_duplicate: bool,
) -> Tuple[str, float, str]:
    doc_amount = (
        extracted.document_amount_eur
        if extracted.document_amount_eur is not None
        else claim_amount
    )
    amount = round(float(doc_amount), 2)
    cat = extracted.category

    # Rule 9: Duplicate document
    if is_duplicate:
        return (
            "MANUAL_REVIEW",
            amount,
            "This document appears to have been submitted more than once. "
            "Reviewer should verify whether this is a duplicate claim.",
        )

    # Rule 10: Credit note / negative amount
    if extracted.is_credit_note or amount < 0 or claim_amount < 0:
        return (
            "MANUAL_REVIEW",
            amount,
            "Document is a credit note or has a negative amount. "
            "Reviewer should verify how to reconcile the refund.",
        )

    # Rule 8: Amount must match document
    if extracted.document_amount_eur is None:
        return (
            "MANUAL_REVIEW",
            round(claim_amount, 2),
            "Could not confirm the total EUR amount from the PDF. "
            "Reviewer should verify the invoice total against the claimed amount.",
        )

    if abs(claim_amount - extracted.document_amount_eur) > 0.01:
        return (
            "MANUAL_REVIEW",
            amount,
            f"Claimed amount ({claim_amount:.2f} EUR) does not match the document total "
            f"({extracted.document_amount_eur:.2f} EUR). Reviewer should verify which amount is correct.",
        )

    # Rule 5: Alcohol not reimbursed
    if extracted.has_alcohol:
        return (
            "REJECTED",
            amount,
            f"Expense rejected because the receipt includes alcohol. {extracted.short_summary}",
        )

    # Rule 6: Personal expenses not reimbursed
    if extracted.is_personal:
        return (
            "REJECTED",
            amount,
            f"Expense rejected as a personal (non-business) expense. {extracted.short_summary}",
        )

    # Rule 7: Clear business purpose required
    if not extracted.has_clear_business_purpose:
        return (
            "REJECTED",
            amount,
            "Expense rejected because no clear business purpose is stated in the claim or document.",
        )

    # Rule 1: Meal limits (30 EUR solo, 80 EUR with client name stated)
    if cat == "meal":
        if extracted.is_meal_with_client:
            if not extracted.client_name_stated:
                return (
                    "MANUAL_REVIEW",
                    amount,
                    "Meal with a client is missing the client's name. "
                    "Reviewer should confirm the client name before approving.",
                )
            if amount <= 80.0:
                return (
                    "APPROVED",
                    amount,
                    f"Client meal ({amount:.2f} EUR) is within the 80 EUR limit with the client name stated.",
                )
            return (
                "REJECTED",
                amount,
                f"Client meal ({amount:.2f} EUR) exceeds the 80 EUR policy limit.",
            )
        else:
            if amount <= 30.0:
                return (
                    "APPROVED",
                    amount,
                    f"Meal ({amount:.2f} EUR) is within the 30 EUR policy limit.",
                )
            return (
                "REJECTED",
                amount,
                f"Meal ({amount:.2f} EUR) exceeds the 30 EUR policy limit without a client.",
            )

    # Rule 2: Transport (public always approved; taxi only for business)
    if cat == "transport":
        if extracted.transport_type == "public":
            return (
                "APPROVED",
                amount,
                f"Public transport expense ({amount:.2f} EUR) is always approved under company policy.",
            )
        if extracted.transport_type == "taxi":
            return (
                "APPROVED",
                amount,
                f"Business taxi expense ({amount:.2f} EUR) is approved with a clear business purpose.",
            )
        return (
            "MANUAL_REVIEW",
            amount,
            "Transport type is not clearly public transit or business taxi. "
            "Reviewer should confirm eligibility.",
        )

    # Rule 3: Accommodation (max 120 EUR per night)
    if cat == "accommodation":
        if not extracted.nights or extracted.nights <= 0:
            return (
                "MANUAL_REVIEW",
                amount,
                "Number of nights could not be determined from the invoice. "
                "Reviewer should check whether the nightly rate is at most 120 EUR.",
            )
        per_night = amount / extracted.nights
        if per_night <= 120.0:
            return (
                "APPROVED",
                amount,
                f"Accommodation ({per_night:.2f} EUR/night for {extracted.nights} night(s)) "
                "is within the 120 EUR/night limit.",
            )
        return (
            "REJECTED",
            amount,
            f"Accommodation ({per_night:.2f} EUR/night for {extracted.nights} night(s)) "
            "exceeds the 120 EUR/night limit.",
        )

    # Rule 4: Equipment, software, services (<= 200 EUR approved, > 200 EUR manual review)
    if cat in {"equipment", "software", "services"}:
        if amount <= 200.0:
            return (
                "APPROVED",
                amount,
                f"{cat.capitalize()} expense ({amount:.2f} EUR) is within the 200 EUR auto-approval limit.",
            )
        return (
            "MANUAL_REVIEW",
            amount,
            f"{cat.capitalize()} expense ({amount:.2f} EUR) exceeds 200 EUR. "
            "Reviewer should approve or reject according to budget rules.",
        )

    # Other category
    return (
        "MANUAL_REVIEW",
        amount,
        "Expense falls under 'other' category. Reviewer should verify eligibility and business purpose.",
    )


def process_claims() -> None:
    if not CLAIMS_FILE.exists():
        raise FileNotFoundError(f"Missing {CLAIMS_FILE}")

    seen_filenames = set()
    seen_hashes = set()
    results = []

    with CLAIMS_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        claims = list(reader)

    print(f"Loaded {len(claims)} claims. Starting processing...")

    for idx, claim in enumerate(claims, start=1):
        claim_id = claim["id"].strip()
        doc_name = claim["document"].strip()
        pdf_path = DOCS_DIR / doc_name

        try:
            claim_amount = float(str(claim["amount_eur"]).replace(",", "."))
        except ValueError:
            results.append(
                {
                    "id": claim_id,
                    "category": "other",
                    "amount_eur": "0.00",
                    "decision": "MANUAL_REVIEW",
                    "reasoning": "Claim amount in claims.csv is invalid. Reviewer should verify manually.",
                }
            )
            continue

        if not pdf_path.exists():
            results.append(
                {
                    "id": claim_id,
                    "category": "other",
                    "amount_eur": f"{claim_amount:.2f}",
                    "decision": "MANUAL_REVIEW",
                    "reasoning": f"Attached PDF '{doc_name}' was not found. Reviewer should request the document.",
                }
            )
            continue

        doc_hash = file_sha256(pdf_path)
        is_duplicate = (doc_name in seen_filenames) or (doc_hash in seen_hashes)
        seen_filenames.add(doc_name)
        seen_hashes.add(doc_hash)

        print(f"[{idx}/{len(claims)}] Processing {claim_id} ({doc_name})...")

        try:
            extracted = extract_with_ai(claim, pdf_path)
            decision, final_amount, reasoning = apply_policy(
                claim_amount, extracted, is_duplicate
            )
            category = extracted.category
        except Exception as err:
            category = "other"
            final_amount = round(claim_amount, 2)
            decision = "MANUAL_REVIEW"
            reasoning = (
                f"Automated AI processing failed ({err}). "
                "Reviewer should manually inspect the PDF and claim."
            )

        results.append(
            {
                "id": claim_id,
                "category": category,
                "amount_eur": f"{final_amount:.2f}",
                "decision": decision,
                "reasoning": reasoning,
            }
        )

    with RESULTS_FILE.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["id", "category", "amount_eur", "decision", "reasoning"]
        )
        writer.writeheader()
        writer.writerows(results)

    print(f"Done! Saved {len(results)} rows to {RESULTS_FILE}.")


if __name__ == "__main__":
    process_claims()