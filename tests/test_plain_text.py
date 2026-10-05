"""Markdown never reaches a member, because nothing renders it.

Sendblue sends a plain string and iMessage draws it literally. The Flutter app's
chat has no markdown package either — checked, there is none in pubspec — so
`**bold**` has been showing asterisks on BOTH surfaces, not just in texts.

It was happening: of 56 assistant turns in production history, 15 carried
markdown. The strings in TestRealProductionStrings are taken from that history
verbatim.

The prompts now ask for plain text, which is the better half of the fix. This is
the half that holds when a model regresses — the failure is silent, so nothing
would catch it except the member reading asterisks.
"""
from __future__ import annotations

import pytest

from app.services.plain_text import to_plain


class TestRealProductionStrings:
    """Taken verbatim from chat_sessions history."""

    @pytest.mark.parametrize("src,want", [
        ("**Action Steps:**", "Action Steps:"),
        ("**Warmup Protocol (15-20 Minutes)**", "Warmup Protocol (15-20 Minutes)"),
        ("* Sunlight & Stroll: 06:48 (10 min)", "• Sunlight & Stroll: 06:48 (10 min)"),
        ("- Bedtime Before 23:00: 3.0/3.0 nights (Completed)",
         "• Bedtime Before 23:00: 3.0/3.0 nights (Completed)"),
    ])
    def test_it_is_flattened(self, src, want):
        assert to_plain(src) == want


class TestWhatMustSurviveUntouched:
    """Over-stripping corrupts real text, which is worse than one stray symbol."""

    @pytest.mark.parametrize("src", [
        "2 * 3 is 6",
        "3 sets * 10 reps",
        "user_id and log_date and apply_to_recurring",
        "You're at 1,240 kcal of 2,350.",
        "• already the right bullet",
        "Readiness 73, down 8.",
        "Protocol — 9 tasks",
        "7:30 am — Vitamin D and Creatine",
        "Best sunlight — 12 pm to 3 pm, about 10 min outside",
        "https://entropylifestyle.com/m#R9GgRpWXAi",
    ])
    def test_unchanged(self, src):
        assert to_plain(src) == src

    def test_the_digest_passes_through_identically(self):
        """Every digest is hand-built plain text with • bullets. If this changed a
        single character of one, the stripper would be rewriting copy that was
        already correct."""
        from app.services.digest import build_morning

        out = build_morning(
            sleep_hours=7.0, weight_logged=False, link="https://ent.co/v/x",
            readiness={"score": 73, "confidence": "high", "delta": -8},
            yesterday={"meals": [1, 2], "water_ml": 1800},
            protocol_name="Foundation", task_count=9,
            agenda=[{"at": "19:00", "what": "ds160"}],
            sun={"available": True, "slots": [
                {"start_hour": 12, "end_hour": 15, "minutes_needed": 10.3}]},
            challenges=[{"title": "October Show-Up", "metric": "showup",
                         "requirement": {}, "progress": {}}],
        )
        assert to_plain(out) == out


class TestTheRestOfMarkdown:
    @pytest.mark.parametrize("src,want", [
        ("## Today", "Today"),
        ("### Deeper", "Deeper"),
        ("`log_water`", "log_water"),
        ("__bold__ text", "bold text"),
        ("_really_ good", "really good"),
        ("*italic* word", "italic word"),
        ("> quoted", "quoted"),
    ])
    def test_flattened(self, src, want):
        assert to_plain(src) == want

    def test_a_code_fence_keeps_its_contents(self):
        assert to_plain("```json\n{\"a\": 1}\n```") == '{"a": 1}'

    def test_a_horizontal_rule_goes_without_becoming_a_bullet(self):
        """"---" would otherwise be read as a list item and come out as "• --"."""
        assert "•" not in to_plain("one\n\n---\n\ntwo")
        assert to_plain("one\n\n---\n\ntwo") == "one\n\ntwo"

    def test_nested_bullets_keep_their_indent(self):
        assert to_plain("- a\n  - b") == "• a\n  • b"


class TestMarkdownLinks:
    """A correctness fix, not only cosmetics.

    sendblue_webhook.split_links sends our URLs as their own message so iMessage
    draws a preview card, and it does that by REPLACING the URL with "" in the
    text. So "[your vitals](https://…)" became the literal "[your vitals]()".
    """

    def test_a_labelled_link_becomes_text_then_url(self):
        assert to_plain("[your vitals](https://entropylifestyle.com/m#abc)") == \
            "your vitals: https://entropylifestyle.com/m#abc"

    def test_a_bare_link_loses_the_brackets(self):
        assert to_plain("[https://x.co](https://x.co)") == "https://x.co"

    def test_split_links_then_draws_the_card(self):
        """The two halves together: converted here, extracted there, and what is
        left reads as a sentence rather than as empty brackets."""
        from app.api.sendblue_webhook import split_links

        plain = to_plain("Here you go: [your vitals](https://entropylifestyle.com/m#abc)")
        parts = split_links(plain)
        assert parts[-1] == "https://entropylifestyle.com/m#abc"
        assert "[" not in parts[0] and "]" not in parts[0]


class TestTheSendPathEnforcesIt:
    def test_every_imessage_send_goes_through_the_stripper(self):
        """send_rich routes through send_message, so one call site covers both."""
        import inspect

        from app.services import sendblue_client

        src = inspect.getsource(sendblue_client.SendblueClient.send_message)
        assert "to_plain(text)" in src

        rich = inspect.getsource(sendblue_client.SendblueClient.send_rich)
        assert "self.send_message(" in rich

    def test_both_model_prompts_ask_for_plain_text(self):
        from app.handlers.qa_handler import SYSTEM_PROMPT
        from app.services.assistant import SYSTEM

        for prompt in (SYSTEM, SYSTEM_PROMPT):
            assert "NO MARKDOWN" in prompt


class TestEdges:
    @pytest.mark.parametrize("src", [None, "", "   ", "\n\n"])
    def test_nothing_in_nothing_out(self, src):
        assert to_plain(src) == ""

    def test_trailing_whitespace_is_dropped(self):
        """Markdown uses two trailing spaces as a line break; iMessage just shows
        a ragged right edge."""
        assert to_plain("line one  \nline two") == "line one\nline two"

    def test_padding_around_removed_headings_collapses(self):
        assert to_plain("## H\n\n\n\nbody") == "H\n\nbody"
