from typing import Literal, Optional
from pydantic import BaseModel, Field

Category = Literal[
    "meal",
    "transport",
    "accommodation",
    "equipment",
    "software",
    "services",
    "other",
]

TransportType = Literal["public", "taxi", "other", "none"]


class ExtractedExpense(BaseModel):
    category: Category = Field(
        description=(
            "Single category matching the largest total amount on the document. "
            "Must be one of: meal, transport, accommodation, equipment, software, services, other."
        )
    )
    document_amount_eur: Optional[float] = Field(
        default=None,
        description=(
            "Final total amount payable/paid on the document in EUR (keep negative sign for credit "
            "notes/refunds). Return null if the document is not in EUR (and shows no EUR total) or "
            "if no clear total is readable."
        ),
    )
    document_currency: Optional[str] = Field(
        default=None,
        description="ISO 4217 currency code shown on the document (e.g. EUR, RSD, USD, HUF), or null if unclear.",
    )
    original_amount: Optional[float] = Field(
        default=None,
        description="Final total amount in the document's original currency (negative if credit note), or null.",
    )
    is_credit_note: bool = Field(
        default=False,
        description="True if the document is a credit note, refund, storno, or shows a negative total.",
    )
    has_alcohol: bool = Field(
        default=False,
        description=(
            "True if any line item includes alcohol (beer, wine, spirits, cocktails, prosecco, "
            "liquor, etc., in any language). Exclude explicitly non-alcoholic drinks (0.0%, alcohol-free)."
        ),
    )
    alcohol_items: Optional[str] = Field(
        default=None,
        description="Short description of alcoholic line item(s) found (e.g. '2x beer'), or null if none.",
    )
    is_personal: bool = Field(
        default=False,
        description="True if the document items or claim clearly indicate a personal/non-business expense.",
    )
    has_clear_business_purpose: bool = Field(
        default=True,
        description=(
            "True only if the claim description OR the document clearly states a legitimate business purpose. "
            "False for vague entries like 'misc' or 'Expenses' without business context on the document."
        ),
    )
    is_meal_with_client: bool = Field(
        default=False,
        description="True if the meal involves a client/customer.",
    )
    client_name_stated: bool = Field(
        default=False,
        description="True only if an actual client company or person name is explicitly stated in the claim or document.",
    )
    client_name: Optional[str] = Field(
        default=None,
        description="The client's name if stated (e.g. 'Beta Ltd'), or null otherwise.",
    )
    transport_type: TransportType = Field(
        default="none",
        description=(
            "For transport expenses: 'public' (bus, tram, train, metro, airport shuttle bus, city transit pass), "
            "'taxi' (taxi, cab, Uber, Bolt, ride-hailing), 'other' (flight, fuel, parking, rental), or 'none'."
        ),
    )
    nights: Optional[int] = Field(
        default=None,
        description=(
            "For accommodation expenses: number of nights billed (or check-out date minus check-in date). "
            "Null if not determinable."
        ),
    )
    short_summary: str = Field(
        description="One concise, human-readable English sentence summarizing what was purchased and any policy-relevant detail."
    )
