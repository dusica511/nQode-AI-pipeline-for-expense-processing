import random
import time
from pathlib import Path
from typing import Optional

from google import genai
from google.genai import types

from schemas import ExtractedExpense

TRANSIENT_MARKERS = (
    "429",
    "500",
    "502",
    "503",
    "504",
    "resource_exhausted",
    "unavailable",
    "deadline",
    "timeout",
    "timed out",
    "connection",
    "rate limit",
    "overloaded",
    "temporarily",
)

PERMANENT_MARKERS = (
    "api_key_invalid",
    "invalid api key",
    "permission_denied",
    "unauthenticated",
    "not_found",
)


class RateLimiter:
    """Enforces minimum spacing between consecutive API requests."""

    def __init__(self, requests_per_minute: float) -> None:
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")
        self.min_interval = 60.0 / requests_per_minute
        self._last_call_ts = 0.0

    def wait(self) -> None:
        elapsed = time.monotonic() - self._last_call_ts
        if self._last_call_ts > 0 and elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call_ts = time.monotonic()


def is_transient_error(err: Exception) -> bool:
    msg = str(err).lower()
    if any(marker in msg for marker in PERMANENT_MARKERS):
        return False
    if any(marker in msg for marker in TRANSIENT_MARKERS):
        return True
    status = getattr(err, "code", None) or getattr(err, "status_code", None)
    if status in {429, 500, 502, 503, 504}:
        return True
    return False


def extract_with_ai(
    client: genai.Client,
    model_name: str,
    system_instruction: str,
    rate_limiter: RateLimiter,
    claim: dict,
    pdf_path: Path,
    max_retries: int = 5,
) -> ExtractedExpense:
    pdf_bytes = pdf_path.read_bytes()
    claim_context = (
        f"Claim ID: {claim['id']}\n"
        f"Employee: {claim['employee']}\n"
        f"Submitted date: {claim['submitted_date']}\n"
        f"Claimed amount (EUR): {claim['amount_eur']}\n"
        f"Description: {claim['description']}\n"
        f"Document filename: {claim['document']}"
    )

    last_error: Optional[Exception] = None
    for attempt in range(1, max_retries + 1):
        try:
            rate_limiter.wait()
            response = client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
                    claim_context,
                ],
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=ExtractedExpense,
                    temperature=0.0,
                ),
            )
            if not response.text:
                raise RuntimeError("Empty response text received from Gemini API.")
            return ExtractedExpense.model_validate_json(response.text)
        except Exception as err:
            last_error = err
            print(f"  [Attempt {attempt}/{max_retries} failed for claim {claim['id']}]: {err}")
            if not is_transient_error(err):
                msg = str(err).lower()
                if any(marker in msg for marker in PERMANENT_MARKERS):
                    raise RuntimeError(f"Permanent API error on attempt {attempt}: {err}") from err
            if attempt < max_retries:
                base_wait = min(60.0, 10.0 * (2 ** (attempt - 1)))
                jitter = random.uniform(0.0, 2.0)
                wait_s = base_wait + jitter
                print(f"  Waiting {wait_s:.1f}s before retrying...")
                time.sleep(wait_s)

    raise RuntimeError(f"AI extraction failed after {max_retries} attempts: {last_error}")
