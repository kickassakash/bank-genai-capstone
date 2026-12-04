import pytest

from app.guardrails.pii import luhn_valid, mask_pii


@pytest.mark.parametrize("text,expected,kind", [
    ("My card 4111 1111 1111 1111 was charged twice", "My card [CARD_NUMBER] was charged twice", "CARD_NUMBER"),
    ("card 4111-1111-1111-1111", "card [CARD_NUMBER]", "CARD_NUMBER"),
    ("card 4111111111111111", "card [CARD_NUMBER]", "CARD_NUMBER"),
    ("amex 378282246310005 please", "amex [CARD_NUMBER] please", "CARD_NUMBER"),
    ("Aadhaar 2345 6789 0123 linked?", "Aadhaar [AADHAAR] linked?", "AADHAAR"),
    ("aadhaar 234567890123", "aadhaar [AADHAAR]", "AADHAAR"),
    ("call me on +91 98765 43210", "call me on [PHONE]", "PHONE"),
    ("call me on +91-9876543210 today", "call me on [PHONE] today", "PHONE"),
    ("mobile 09876543210", "mobile [PHONE]", "PHONE"),
    ("mobile 9876543210", "mobile [PHONE]", "PHONE"),
    ("mail alice.smith+bank@example.co.in now", "mail [EMAIL] now", "EMAIL"),
    ("my PAN is ABCDE1234F", "my PAN is [PAN]", "PAN"),
    ("pan abcde1234f", "pan [PAN]", "PAN"),
])
def test_masks_pii(text, expected, kind):
    result = mask_pii(text)
    assert result.text == expected
    assert result.types == [kind]


def test_account_numbers_are_not_masked():
    text = "Explain transactions on KB10000001 and kb10000002"
    result = mask_pii(text)
    assert result.text == text
    assert result.types == []


def test_non_luhn_16_digit_number_is_not_a_card():
    assert not luhn_valid("4111111111111112")
    assert "[CARD_NUMBER]" not in mask_pii("ref 4111 1111 1111 1112").text


def test_phone_starting_with_low_digit_is_not_masked():
    assert mask_pii("ticket 1234567890").types == []


def test_aadhaar_starting_with_0_or_1_is_not_masked():
    assert mask_pii("id 1234 5678 9012").types == []


def test_amounts_and_dates_untouched():
    text = "I paid INR 15,000 on 2026-12-01 and 2500.50 later"
    assert mask_pii(text).text == text


def test_multiple_pii_types_and_counts():
    result = mask_pii("card 4111 1111 1111 1111, phone 9876543210, phone 8765432109, a@b.com")
    assert result.types == ["CARD_NUMBER", "EMAIL", "PHONE"]
    assert result.counts == {"CARD_NUMBER": 1, "PHONE": 2, "EMAIL": 1}
    assert "4111" not in result.text and "9876543210" not in result.text


def test_bank_email_domain_allowlist_for_output():
    result = mask_pii("Write to support@kestrelbank.com or me@gmail.com", allow_email_domains=("kestrelbank.com",))
    assert result.text == "Write to support@kestrelbank.com or [EMAIL]"
