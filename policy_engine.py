import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

from schemas import ExtractedExpense

VALID_CATEGORIES = {
    "meal",
    "transport",
    "accommodation",
    "equipment",
    "software",
    "services",
    "other",
}
VALID_DECISIONS = {"APPROVED", "REJECTED", "MANUAL_REVIEW"}


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def format_peer_ids(peer_ids: List[str]) -> str:
    return ", ".join(f"#{pid}" for pid in peer_ids)


def find_duplicates(
    claims: List[dict],
    docs_dir: Path,
) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """Pre-scan all claims to flag every occurrence of duplicate filenames or identical PDF hashes."""
    doc_hashes: Dict[str, str] = {}
    claims_by_filename: Dict[str, List[str]] = defaultdict(list)
    claims_by_hash: Dict[str, List[str]] = defaultdict(list)

    for claim in claims:
        claim_id = claim["id"].strip()
        doc_name = claim["document"].strip()
        claims_by_filename[doc_name].append(claim_id)
        pdf_path = docs_dir / doc_name
        if pdf_path.exists():
            if doc_name not in doc_hashes:
                doc_hashes[doc_name] = file_sha256(pdf_path)
            claims_by_hash[doc_hashes[doc_name]].append(claim_id)

    duplicate_peers: Dict[str, List[str]] = {}
    for claim in claims:
        claim_id = claim["id"].strip()
        doc_name = claim["document"].strip()
        peers = set(claims_by_filename[doc_name])
        if doc_name in doc_hashes:
            peers.update(claims_by_hash[doc_hashes[doc_name]])
        peers.discard(claim_id)
        if peers:
            duplicate_peers[claim_id] = sorted(
                peers, key=lambda x: (int(x) if x.isdigit() else float("inf"), x)
            )

    return doc_hashes, duplicate_peers


def apply_policy(
    claim_amount: float,
    extracted: ExtractedExpense,
    duplicate_peer_ids: List[str],
) -> Tuple[str, float, str]:
    doc_amount = (
        extracted.document_amount_eur
        if extracted.document_amount_eur is not None
        else claim_amount
    )
    amount = round(float(doc_amount), 2)
    cat = extracted.category if extracted.category in VALID_CATEGORIES else "other"

    # Rule 9: Same document submitted more than once
    if duplicate_peer_ids:
        peers = format_peer_ids(duplicate_peer_ids)
        return (
            "MANUAL_REVIEW",
            amount,
            f"Duplicate document detected (matches claim {peers}). "
            "Reviewer should confirm whether this is a duplicate submission and approve at most one valid claim.",
        )

    # Rule 10: Credit note / negative amount
    if extracted.is_credit_note or amount < 0 or claim_amount < 0:
        return (
            "MANUAL_REVIEW",
            amount,
            "Document is a credit note or carries a negative amount. "
            "Reviewer should verify the linked original expense and reconcile the refund.",
        )

    # Rule 8: Missing / non-EUR amount must be checked manually
    if extracted.document_amount_eur is None:
        if extracted.document_currency and extracted.document_currency.upper() != "EUR":
            orig = (
                f"{extracted.original_amount:.2f} {extracted.document_currency.upper()}"
                if extracted.original_amount is not None
                else f"currency {extracted.document_currency.upper()}"
            )
            return (
                "MANUAL_REVIEW",
                round(claim_amount, 2),
                f"Document is issued in a non-EUR currency ({orig}) with no EUR total shown. "
                "Reviewer should verify the exchange rate against the claimed amount "
                f"({claim_amount:.2f} EUR).",
            )
        return (
            "MANUAL_REVIEW",
            round(claim_amount, 2),
            "Could not confirm the total EUR amount from the PDF document. "
            f"Reviewer should inspect the document and verify it matches the claimed amount ({claim_amount:.2f} EUR).",
        )

    # Rule 8: Amount in claim must match document
    if abs(claim_amount - extracted.document_amount_eur) > 0.01:
        return (
            "MANUAL_REVIEW",
            amount,
            f"Claimed amount ({claim_amount:.2f} EUR) does not match the document total "
            f"({extracted.document_amount_eur:.2f} EUR). Reviewer should verify which amount is correct.",
        )

    # Rule 5: Alcohol is not reimbursed
    if extracted.has_alcohol:
        detail = f" ({extracted.alcohol_items})" if extracted.alcohol_items else ""
        return (
            "REJECTED",
            amount,
            f"Expense rejected because the document includes alcohol{detail}, which is not reimbursed under company policy.",
        )

    # Rule 6: Personal expenses are not reimbursed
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
            "Expense rejected because neither the claim nor the document states a clear business purpose.",
        )

    # Rule 1: Meal limits (<= 30 EUR solo, <= 80 EUR with client name stated)
    if cat == "meal":
        if extracted.is_meal_with_client:
            if not extracted.client_name_stated:
                return (
                    "MANUAL_REVIEW",
                    amount,
                    f"Meal with a client ({amount:.2f} EUR) does not state the client's name. "
                    "Reviewer should obtain and confirm the client's name before approving.",
                )
            client_label = f" ({extracted.client_name})" if extracted.client_name else ""
            if amount <= 80.0:
                return (
                    "APPROVED",
                    amount,
                    f"Client meal{client_label} ({amount:.2f} EUR) is within the 80.00 EUR limit with the client's name stated.",
                )
            return (
                "REJECTED",
                amount,
                f"Client meal{client_label} ({amount:.2f} EUR) exceeds the 80.00 EUR policy limit.",
            )
        if amount <= 30.0:
            return (
                "APPROVED",
                amount,
                f"Meal ({amount:.2f} EUR) is within the 30.00 EUR policy limit.",
            )
        return (
            "REJECTED",
            amount,
            f"Meal ({amount:.2f} EUR) exceeds the 30.00 EUR policy limit for a non-client meal.",
        )

    # Rule 2: Transport (public transport always approved; taxi only for business)
    if cat == "transport":
        if extracted.transport_type == "public":
            return (
                "APPROVED",
                amount,
                f"Public transport expense ({amount:.2f} EUR) is approved under company policy.",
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
            f"Transport expense ({amount:.2f} EUR) is not clearly public transit or a business taxi. "
            "Reviewer should confirm whether this transport type is eligible.",
        )

    # Rule 3: Accommodation (at most 120 EUR per night)
    if cat == "accommodation":
        if not extracted.nights or extracted.nights <= 0:
            return (
                "MANUAL_REVIEW",
                amount,
                f"Number of nights could not be determined for this accommodation invoice ({amount:.2f} EUR). "
                "Reviewer should confirm the stay duration and check that the nightly rate is at most 120.00 EUR.",
            )
        per_night = round(amount / extracted.nights, 2)
        if per_night <= 120.0:
            return (
                "APPROVED",
                amount,
                f"Accommodation ({per_night:.2f} EUR/night for {extracted.nights} night(s)) "
                "is within the 120.00 EUR/night policy limit.",
            )
        return (
            "REJECTED",
            amount,
            f"Accommodation ({per_night:.2f} EUR/night for {extracted.nights} night(s)) "
            "exceeds the 120.00 EUR/night policy limit.",
        )

    # Rule 4: Equipment, software, services (<= 200 EUR approved, > 200 EUR manual review)
    if cat in {"equipment", "software", "services"}:
        if amount <= 200.0:
            return (
                "APPROVED",
                amount,
                f"{cat.capitalize()} expense ({amount:.2f} EUR) is within the 200.00 EUR auto-approval limit.",
            )
        return (
            "MANUAL_REVIEW",
            amount,
            f"{cat.capitalize()} expense ({amount:.2f} EUR) exceeds the 200.00 EUR auto-approval limit. "
            "Reviewer should approve or reject based on budget authorization.",
        )

    # Other category
    return (
        "MANUAL_REVIEW",
        amount,
        f"Expense falls under the 'other' category ({amount:.2f} EUR). "
        "Reviewer should verify eligibility and confirm the business purpose.",
    )


def validate_result_row(row: dict) -> None:
    if row["category"] not in VALID_CATEGORIES:
        raise ValueError(f"Invalid category '{row['category']}' for claim {row['id']}")
    if row["decision"] not in VALID_DECISIONS:
        raise ValueError(f"Invalid decision '{row['decision']}' for claim {row['id']}")
    # Ensure amount has exactly 2 decimal places
    parsed = float(row["amount_eur"])
    row["amount_eur"] = f"{parsed:.2f}"
