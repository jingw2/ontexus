"""Evidence retention audit helpers."""
from __future__ import annotations

from benchmarks.audit_ddr_evidence import _value_retained, numbers_in_text


def test_number_extraction_and_retention_accept_rounding_and_units():
    numbers = numbers_in_text("Revenue was 171,606 million and margin 3.21%.")
    assert 171606.0 in numbers
    assert 3.21 in numbers
    assert _value_retained(171606000000, numbers)
    assert _value_retained(3.20525816, numbers)
    assert not _value_retained(4.5, numbers)
