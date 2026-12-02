import pytest

from app.services.analysis_orchestrator import _safe_parse_float


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Rs. 10,00,000", 1_000_000.0),
        ("Rs.10,00,000", 1_000_000.0),
        ("rs 5,00,000", 500_000.0),
        ("₹10,00,000", 1_000_000.0),
        ("INR 11,00,000", 1_100_000.0),
        ("10,00,000 (Ten Lakh)", 1_000_000.0),
        ("Rs. 2,500.50", 2500.5),
        ("1000000", 1_000_000.0),
        (1000000, 1_000_000.0),
        (2500.5, 2500.5),
        (None, None),
        ("", None),
        ("Not mentioned", None),
        (True, None),
    ],
)
def test_safe_parse_float_reads_rupee_amounts(value, expected):
    assert _safe_parse_float(value) == expected
