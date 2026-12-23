import argparse
import csv
import json
import os
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import List

from dotenv import load_dotenv
from google import genai

from ai_client import RateLimiter, extract_with_ai
from policy_engine import (
    VALID_CATEGORIES,
    apply_policy,
    find_duplicates,
    validate_result_row,
)
from prompts import build_system_instruction

load_dotenv()

DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DEFAULT_RPM = 14  # Safe margin below Gemini free-tier Flash-Lite limit (~15 RPM)


def resolve_default_claims() -> Path:
    for candidate in (Path("claims.csv"), Path("..") / "claims.csv"):
        if candidate.exists():
            return candidate
    return Path("claims.csv")


def resolve_default_docs() -> Path:
    candidates = (
        Path("documents"),
        Path("..") / "documents" / "documents",
        Path("..") / "documents",
    )
    for candidate in candidates:
        if candidate.is_dir() and any(candidate.glob("*.pdf")):
            return candidate
    return Path("documents")


def process_claims(
    claims_file: Path,
    docs_dir: Path,
    policy_file: Path,
    output_file: Path,
    audit_log_file: Path,
    model_name: str,
    rpm: float,
) -> None:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY is not set. Create a .env file (see .env.example) or set the environment variable."
        )

    if not claims_file.exists():
        raise FileNotFoundError(f"Claims file not found: {claims_file}")
    if not docs_dir.is_dir():
        raise FileNotFoundError(f"Documents directory not found: {docs_dir}")
    if not policy_file.exists():
        raise FileNotFoundError(f"Policy file not found: {policy_file}")

    policy_text = policy_file.read_text(encoding="utf-8")
    system_instruction = build_system_instruction(policy_text)

    client = genai.Client(api_key=api_key)
    rate_limiter = RateLimiter(rpm)

    with claims_file.open("r", encoding="utf-8-sig", newline="") as f:
        claims = list(csv.DictReader(f))

    _, duplicate_peers = find_duplicates(claims, docs_dir)
    if duplicate_peers:
        sorted_ids = sorted(
            duplicate_peers.keys(), key=lambda x: int(x) if x.isdigit() else x
        )
        print(f"Detected duplicate document submissions for claim IDs: {sorted_ids}")

    print(
        f"Loaded {len(claims)} claims from '{claims_file}', "
        f"PDFs from '{docs_dir}', policy from '{policy_file}'."
    )
    print(f"Using model '{model_name}' with rate limit {rpm:.1f} RPM ({60.0 / rpm:.2f}s min spacing).")

    start_ts = time.monotonic()
    results: List[dict] = []
    audit_entries: List[dict] = []

    def record_result(row: dict) -> None:
        validate_result_row(row)
        results.append(row)
        audit_entries.append(
            {
                "id": row["id"],
                "decided_at": datetime.now(timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
                "decision": row["decision"],
                "amount_eur": row["amount_eur"],
                "category": row["category"],
                "model": model_name,
            }
        )

    for idx, claim in enumerate(claims, start=1):
        claim_id = claim["id"].strip()
        doc_name = claim["document"].strip()
        pdf_path = docs_dir / doc_name

        try:
            claim_amount = float(str(claim["amount_eur"]).strip().replace(",", "."))
        except ValueError:
            record_result(
                {
                    "id": claim_id,
                    "category": "other",
                    "amount_eur": "0.00",
                    "decision": "MANUAL_REVIEW",
                    "reasoning": "Claim amount in claims.csv is invalid. Reviewer should verify the amount manually.",
                }
            )
            continue

        if not pdf_path.exists():
            record_result(
                {
                    "id": claim_id,
                    "category": "other",
                    "amount_eur": f"{claim_amount:.2f}",
                    "decision": "MANUAL_REVIEW",
                    "reasoning": f"Attached PDF '{doc_name}' was not found in '{docs_dir}'. Reviewer should request the document.",
                }
            )
            continue

        print(f"[{idx}/{len(claims)}] Processing claim #{claim_id} ({doc_name})...")
        peers = duplicate_peers.get(claim_id, [])

        try:
            extracted = extract_with_ai(
                client=client,
                model_name=model_name,
                system_instruction=system_instruction,
                rate_limiter=rate_limiter,
                claim=claim,
                pdf_path=pdf_path,
            )
            decision, final_amount, reasoning = apply_policy(
                claim_amount, extracted, peers
            )
            category = extracted.category if extracted.category in VALID_CATEGORIES else "other"
            print(f"  -> {category} | {final_amount:.2f} EUR | {decision}")
        except Exception as err:
            category = "other"
            final_amount = round(claim_amount, 2)
            decision = "MANUAL_REVIEW"
            reasoning = (
                f"Automated AI processing failed ({err}). "
                "Reviewer should manually inspect the PDF document and claim."
            )
            print(f"  -> ERROR fallback: {decision} ({err})")

        record_result(
            {
                "id": claim_id,
                "category": category,
                "amount_eur": f"{final_amount:.2f}",
                "decision": decision,
                "reasoning": " ".join(reasoning.split()),
            }
        )

    with output_file.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["id", "category", "amount_eur", "decision", "reasoning"]
        )
        writer.writeheader()
        writer.writerows(results)

    audit_log_file.write_text(
        json.dumps(audit_entries, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    elapsed = time.monotonic() - start_ts
    decision_counts = Counter(r["decision"] for r in results)
    category_counts = Counter(r["category"] for r in results)
    print(f"\nDone in {elapsed:.1f}s! Saved {len(results)} rows to '{output_file}' and '{audit_log_file}'.")
    print(f"Decisions: {dict(decision_counts)}")
    print(f"Categories: {dict(category_counts)}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="AI pipeline for processing Example Ltd employee expense claims."
    )
    parser.add_argument(
        "--claims",
        type=Path,
        default=resolve_default_claims(),
        help="Path to claims.csv (default: ./claims.csv or ../claims.csv)",
    )
    parser.add_argument(
        "--docs",
        type=Path,
        default=resolve_default_docs(),
        help="Path to directory containing PDF documents (default: ./documents or ../documents/documents)",
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=Path("policy.md"),
        help="Path to expense policy file (default: ./policy.md)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("results.csv"),
        help="Output CSV path (default: ./results.csv)",
    )
    parser.add_argument(
        "--audit-log",
        type=Path,
        default=Path("audit_log.json"),
        help="Output JSON decision log path (default: ./audit_log.json)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_MODEL,
        help=f"Gemini model name (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--rpm",
        type=float,
        default=DEFAULT_RPM,
        help=f"Max requests per minute (default: {DEFAULT_RPM})",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    process_claims(
        claims_file=args.claims,
        docs_dir=args.docs,
        policy_file=args.policy,
        output_file=args.output,
        audit_log_file=args.audit_log,
        model_name=args.model,
        rpm=args.rpm,
    )
