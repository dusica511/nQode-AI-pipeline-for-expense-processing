import tempfile
import unittest
from pathlib import Path

from ai_client import is_transient_error
from policy_engine import apply_policy, find_duplicates, validate_result_row
from schemas import ExtractedExpense


def make_expense(**overrides) -> ExtractedExpense:
    defaults = {
        "category": "meal",
        "document_amount_eur": 20.0,
        "document_currency": "EUR",
        "original_amount": 20.0,
        "is_credit_note": False,
        "has_alcohol": False,
        "alcohol_items": None,
        "is_personal": False,
        "has_clear_business_purpose": True,
        "is_meal_with_client": False,
        "client_name_stated": False,
        "client_name": None,
        "transport_type": "none",
        "nights": None,
        "short_summary": "Sample expense receipt.",
    }
    defaults.update(overrides)
    return ExtractedExpense(**defaults)


class TestPolicyRules(unittest.TestCase):
    # Rule 1: Meal limits
    def test_solo_meal_at_limit_approved(self) -> None:
        exp = make_expense(category="meal", document_amount_eur=30.0)
        decision, amount, _ = apply_policy(30.0, exp, [])
        self.assertEqual(decision, "APPROVED")
        self.assertEqual(amount, 30.0)

    def test_solo_meal_over_limit_rejected(self) -> None:
        exp = make_expense(category="meal", document_amount_eur=30.01)
        decision, amount, _ = apply_policy(30.01, exp, [])
        self.assertEqual(decision, "REJECTED")
        self.assertEqual(amount, 30.01)

    def test_client_meal_with_name_at_limit_approved(self) -> None:
        exp = make_expense(
            category="meal",
            document_amount_eur=80.0,
            is_meal_with_client=True,
            client_name_stated=True,
            client_name="Beta Ltd",
        )
        decision, _, reasoning = apply_policy(80.0, exp, [])
        self.assertEqual(decision, "APPROVED")
        self.assertIn("Beta Ltd", reasoning)

    def test_client_meal_over_limit_rejected(self) -> None:
        exp = make_expense(
            category="meal",
            document_amount_eur=80.01,
            is_meal_with_client=True,
            client_name_stated=True,
            client_name="Delta Ltd",
        )
        decision, _, _ = apply_policy(80.01, exp, [])
        self.assertEqual(decision, "REJECTED")

    def test_client_meal_missing_name_manual_review(self) -> None:
        exp = make_expense(
            category="meal",
            document_amount_eur=50.0,
            is_meal_with_client=True,
            client_name_stated=False,
        )
        decision, _, reasoning = apply_policy(50.0, exp, [])
        self.assertEqual(decision, "MANUAL_REVIEW")
        self.assertIn("name", reasoning.lower())

    # Rule 2: Transport
    def test_public_transport_approved(self) -> None:
        exp = make_expense(
            category="transport",
            document_amount_eur=12.0,
            transport_type="public",
        )
        self.assertEqual(apply_policy(12.0, exp, [])[0], "APPROVED")

    def test_business_taxi_approved(self) -> None:
        exp = make_expense(
            category="transport",
            document_amount_eur=14.0,
            transport_type="taxi",
        )
        self.assertEqual(apply_policy(14.0, exp, [])[0], "APPROVED")

    def test_other_transport_manual_review(self) -> None:
        exp = make_expense(
            category="transport",
            document_amount_eur=45.0,
            transport_type="other",
        )
        self.assertEqual(apply_policy(45.0, exp, [])[0], "MANUAL_REVIEW")

    # Rule 3: Accommodation
    def test_accommodation_at_limit_per_night_approved(self) -> None:
        exp = make_expense(
            category="accommodation",
            document_amount_eur=240.0,
            nights=2,
        )
        self.assertEqual(apply_policy(240.0, exp, [])[0], "APPROVED")

    def test_accommodation_over_limit_per_night_rejected(self) -> None:
        exp = make_expense(
            category="accommodation",
            document_amount_eur=240.02,
            nights=2,
        )
        self.assertEqual(apply_policy(240.02, exp, [])[0], "REJECTED")

    def test_accommodation_missing_nights_manual_review(self) -> None:
        exp = make_expense(
            category="accommodation",
            document_amount_eur=100.0,
            nights=None,
        )
        self.assertEqual(apply_policy(100.0, exp, [])[0], "MANUAL_REVIEW")

    # Rule 4: Equipment, software, services
    def test_equipment_software_services_boundaries(self) -> None:
        for cat in ("equipment", "software", "services"):
            with self.subTest(category=cat):
                ok = make_expense(category=cat, document_amount_eur=200.0)
                over = make_expense(category=cat, document_amount_eur=200.01)
                self.assertEqual(apply_policy(200.0, ok, [])[0], "APPROVED")
                self.assertEqual(apply_policy(200.01, over, [])[0], "MANUAL_REVIEW")

    def test_other_category_manual_review(self) -> None:
        exp = make_expense(category="other", document_amount_eur=25.0)
        self.assertEqual(apply_policy(25.0, exp, [])[0], "MANUAL_REVIEW")

    # Rules 5-7: Alcohol, personal, business purpose
    def test_alcohol_rejected_with_item_details(self) -> None:
        exp = make_expense(
            category="meal",
            document_amount_eur=22.0,
            has_alcohol=True,
            alcohol_items="Draft beer 0.5 l",
        )
        decision, _, reasoning = apply_policy(22.0, exp, [])
        self.assertEqual(decision, "REJECTED")
        self.assertIn("Draft beer 0.5 l", reasoning)

    def test_personal_expense_rejected(self) -> None:
        exp = make_expense(category="other", document_amount_eur=15.0, is_personal=True)
        self.assertEqual(apply_policy(15.0, exp, [])[0], "REJECTED")

    def test_missing_business_purpose_rejected(self) -> None:
        exp = make_expense(
            category="services",
            document_amount_eur=60.0,
            has_clear_business_purpose=False,
        )
        self.assertEqual(apply_policy(60.0, exp, [])[0], "REJECTED")

    # Rule 8: Amount mismatch and non-EUR / unreadable totals
    def test_amount_mismatch_manual_review(self) -> None:
        exp = make_expense(category="transport", document_amount_eur=10.0)
        decision, amount, reasoning = apply_policy(30.0, exp, [])
        self.assertEqual(decision, "MANUAL_REVIEW")
        self.assertEqual(amount, 10.0)
        self.assertIn("30.00", reasoning)
        self.assertIn("10.00", reasoning)

    def test_non_eur_currency_manual_review(self) -> None:
        exp = make_expense(
            category="meal",
            document_amount_eur=None,
            document_currency="RSD",
            original_amount=3000.0,
        )
        decision, amount, reasoning = apply_policy(25.0, exp, [])
        self.assertEqual(decision, "MANUAL_REVIEW")
        self.assertEqual(amount, 25.0)
        self.assertIn("3000.00 RSD", reasoning)

    # Rule 9: Duplicate document takes priority
    def test_duplicate_document_manual_review(self) -> None:
        exp = make_expense(category="meal", document_amount_eur=18.0)
        decision, _, reasoning = apply_policy(18.0, exp, ["23"])
        self.assertEqual(decision, "MANUAL_REVIEW")
        self.assertIn("#23", reasoning)

    # Rule 10: Credit note / negative amount
    def test_credit_note_manual_review(self) -> None:
        exp = make_expense(
            category="software",
            document_amount_eur=-12.0,
            original_amount=-12.0,
            is_credit_note=True,
        )
        decision, amount, _ = apply_policy(-12.0, exp, [])
        self.assertEqual(decision, "MANUAL_REVIEW")
        self.assertEqual(amount, -12.0)


class TestDuplicatesAndValidation(unittest.TestCase):
    def test_find_duplicates_by_hash_and_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            (docs_dir / "a.pdf").write_bytes(b"same-content")
            (docs_dir / "b.pdf").write_bytes(b"same-content")
            (docs_dir / "c.pdf").write_bytes(b"unique-content")

            claims = [
                {"id": "1", "document": "a.pdf"},
                {"id": "2", "document": "b.pdf"},
                {"id": "3", "document": "c.pdf"},
                {"id": "4", "document": "c.pdf"},
            ]
            _, dupes = find_duplicates(claims, docs_dir)
            self.assertEqual(dupes, {"1": ["2"], "2": ["1"], "3": ["4"], "4": ["3"]})

    def test_validate_result_row_formats_and_rejects_invalid(self) -> None:
        row = {
            "id": "1",
            "category": "meal",
            "amount_eur": "12.5",
            "decision": "APPROVED",
            "reasoning": "OK",
        }
        validate_result_row(row)
        self.assertEqual(row["amount_eur"], "12.50")

        with self.assertRaises(ValueError):
            validate_result_row({**row, "category": "invalid"})
        with self.assertRaises(ValueError):
            validate_result_row({**row, "decision": "MAYBE"})


class TestTransientErrors(unittest.TestCase):
    def test_transient_and_permanent_classification(self) -> None:
        self.assertTrue(is_transient_error(RuntimeError("503 UNAVAILABLE")))
        self.assertTrue(is_transient_error(RuntimeError("429 RESOURCE_EXHAUSTED")))
        self.assertTrue(is_transient_error(RuntimeError("Request timed out")))
        self.assertFalse(is_transient_error(RuntimeError("404 NOT_FOUND")))
        self.assertFalse(is_transient_error(RuntimeError("API_KEY_INVALID")))
        self.assertFalse(is_transient_error(RuntimeError("PERMISSION_DENIED")))


if __name__ == "__main__":
    unittest.main()
