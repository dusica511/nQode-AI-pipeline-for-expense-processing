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
            "Total amount shown on the document in EUR (negative if it is a credit note/refund). "
            "Null if no clear total amount in EUR is present."
        ),
    )
    is_credit_note: bool = Field(
        default=False,
        description="True if the document is a credit note, refund, or has a negative total.",
    )
    has_alcohol: bool = Field(
        default=False,
        description="True if any line item includes alcohol (wine, beer, spirits, cocktails, etc.).",
    )
    is_personal: bool = Field(
        default=False,
        description="True if the expense or description indicates a personal/non-business expense.",
    )
    has_clear_business_purpose: bool = Field(
        default=True,
        description="True if the claim description and document show a clear business purpose.",
    )
    is_meal_with_client: bool = Field(
        default=False,
        description="True if the meal involves a client/customer.",
    )
    client_name_stated: bool = Field(
        default=False,
        description="True if the client's name is explicitly stated in the claim or document.",
    )
    transport_type: Literal["public", "taxi", "other", "none"] = Field(
        default="none",
        description="For transport expenses: public (bus, tram, train, metro), taxi (taxi/Uber/Bolt), other, or none.",
    )
    nights: Optional[int] = Field(
        default=None,
        description="For accommodation expenses: number of nights stayed, if stated on the invoice.",
    )
    short_summary: str = Field(
        description="One concise sentence explaining what was purchased and any key detail relevant to the policy."
    )