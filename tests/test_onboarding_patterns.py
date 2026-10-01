"""
Guards for onboarding's regexes and its restart path.

WHY A TEST FOR SOMETHING AS DULL AS A REGEX

A pattern here once compiled to `'\x08(...)\x08'` — a literal BACKSPACE where
`\b` was meant, because an escape collapsed on the way into the file. It matched
nothing, and the only symptom was silence.

Nothing raised. Silence is also the correct behaviour for the branch next to it,
so the output looked plausible. The only way to see it was to print the compiled
pattern, because a backspace is invisible in a terminal.

So these assert two things a reviewer cannot see by reading: that no pattern
contains a control character, and that each one actually matches the thing it
exists to match. A pattern that compiles is not a pattern that works.
"""
from __future__ import annotations

import re

import pytest

from app.services import onboarding


ALL_PATTERNS = {
    "_CODE_RE": onboarding._CODE_RE,
    "_EMAIL_RE": onboarding._EMAIL_RE,
    "_NAME_LEAD": onboarding._NAME_LEAD,
    "_NAME_TAIL": onboarding._NAME_TAIL,
}


@pytest.mark.parametrize("name,rx", ALL_PATTERNS.items())
def test_no_control_characters(name: str, rx: re.Pattern) -> None:
    """A control char in a pattern is always a collapsed escape, never intent."""
    bad = [(i, ch) for i, ch in enumerate(rx.pattern) if ord(ch) < 32]
    assert not bad, (
        f"{name} contains control character(s) {bad} — an escape such as "
        rf"\b or \d was written as its literal character. Pattern: {rx.pattern!r}"
    )


def test_email_pattern_matches() -> None:
    m = onboarding._EMAIL_RE.search("sure, it's Surya@Example.COM")
    assert m and m.group(0).lower() == "surya@example.com"


def test_six_digit_code_matches() -> None:
    m = onboarding._CODE_RE.search("my code is 123456")
    assert m and m.group(1) == "123456"


@pytest.mark.parametrize(
    "said,expected",
    [
        ("Surya", "Surya"),
        ("I'm Surya", "Surya"),
        ("this is Surya Teja", "Surya Teja"),
        ("call me Sur", "Sur"),
    ],
)
def test_names_are_extracted(said: str, expected: str) -> None:
    assert onboarding.clean_name(said) == expected


@pytest.mark.parametrize(
    "said",
    ["why do you need my name", "surya@example.com", "12345", "", "   "],
)
def test_non_names_are_refused(said: str) -> None:
    """Refusing matters more than extracting: a member who answers the name
    question with a question must not be called that for the life of the
    account."""
    assert onboarding.clean_name(said) is None


@pytest.mark.parametrize(
    "display,handle",
    [("Surya", "surya"), ("Surya Teja", "surya_teja"), ("Jo", None)],
)
def test_handles_fit_the_app_rules(display: str, handle: str | None) -> None:
    """3-20 characters of letters, digits and underscores, or nothing at all."""
    got = onboarding.to_nickname(display)
    assert got == handle
    if got is not None:
        assert 3 <= len(got) <= 20
        assert re.fullmatch(r"[a-z0-9_]+", got)
