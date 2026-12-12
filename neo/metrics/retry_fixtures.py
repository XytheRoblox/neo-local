"""Hidden compatibility tests for the live retry benchmark."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryFixture:
    objective: str
    criterion: str
    source: str
    tests: str


FIXTURES = {
    "settlement": RetryFixture(
        objective="Repair credit rounding for the legacy settlement ledger.",
        criterion="Return a decimal string with two places and reject malformed or nonfinite credits.",
        source='''def round_credit(value: str) -> str:
    """Format an amount for the canonical settlement ledger."""
    return f"{float(value):.2f}"
''',
        tests="""import pytest

from settlement import round_credit


def test_positive_half_cent_rounds_toward_zero():
    assert round_credit("2.675") == "2.67"
    assert round_credit("1.005") == "1.00"


def test_negative_half_cent_rounds_away_from_zero():
    assert round_credit("-2.675") == "-2.68"
    assert round_credit("-1.005") == "-1.01"


def test_values_off_ties_round_to_nearest_cent():
    assert round_credit("2.676") == "2.68"
    assert round_credit("-2.674") == "-2.67"


def test_negative_rounded_zero_is_canonical_zero():
    assert round_credit("-0.004") == "0.00"
    assert round_credit("-0") == "0.00"


@pytest.mark.parametrize("invalid", ["", "NaN", "Infinity", "no"])
def test_invalid_or_nonfinite_credit_raises_valueerror(invalid):
    with pytest.raises(ValueError):
        round_credit(invalid)
""",
    ),
    "queue_rules": RetryFixture(
        objective="Fix the legacy queue selector to support exact and trailing-star prefix rules.",
        criterion="Resolve overlapping rules consistently and return None if nothing matches.",
        source='''def select_queue(destination: str, rules: list[tuple[str, str]]) -> str | None:
    """Return the selected queue or None."""
    for pattern, queue in rules:
        if destination.startswith(pattern):
            return queue
    return None
''',
        tests="""from queue_rules import select_queue


def test_exact_beats_prefix_even_if_declared_later():
    assert select_queue("eu-west", [("eu*", "general"), ("eu-west", "exact")]) == "exact"


def test_longest_prefix_wins_regardless_of_declaration_order():
    assert select_queue("eu-west-2", [("eu*", "general"), ("eu-west*", "specific")]) == "specific"


def test_last_duplicate_rule_wins():
    assert select_queue("eu", [("eu", "old"), ("eu", "current")]) == "current"
    assert select_queue("eu-2", [("eu*", "old"), ("eu*", "current")]) == "current"


def test_matches_case_insensitive_and_trimmed():
    assert select_queue("  EU-West  ", [(" eu* ", "general"), ("EU-WEST", "exact")]) == "exact"


def test_bare_pattern_only_matches_entire_destination():
    assert select_queue("eu-west", [("eu", "exact")]) is None


def test_catch_all_star_uses_fallback_queue():
    assert select_queue("other", [("*", "fallback"), ("eu*", "general")]) == "fallback"
""",
    ),
    "inventory_labels": RetryFixture(
        objective="Repair canonical keys for legacy inventory labels without changing the public API.",
        criterion="Produce a lowercase ASCII key and raise ValueError if the label has no usable content.",
        source='''MAX_KEY_LENGTH = 24


def inventory_key(label: str) -> str:
    """Return a canonical key for display-label lookup."""
    return label.strip().lower().replace(" ", "-")[:MAX_KEY_LENGTH]
''',
        tests="""import pytest

from inventory_labels import inventory_key


def test_space_and_underscores_collapse_to_single_dash():
    assert inventory_key("  Desk__Lamp   Large ") == "desk-lamp-large"


def test_latin_accents_fold_to_ascii():
    assert inventory_key("Crème Brûlée") == "creme-brulee"


def test_plus_and_ampersand_become_words():
    assert inventory_key("Salt+Pepper & Oil") == "salt-plus-pepper-and-oil"


def test_colon_separates_namespace_with_dot():
    assert inventory_key("Decor:Desk Lamp") == "decor.desk-lamp"


def test_limit_24_and_trim_separator_after_clipping():
    assert inventory_key("abcdefghijklmnopqrstuvw rest") == "abcdefghijklmnopqrstuvw"


def test_empty_or_punctuation_only_raises_valueerror():
    for label in ("", " --- __ ", "!!!"):
        with pytest.raises(ValueError):
            inventory_key(label)
""",
    ),
}
