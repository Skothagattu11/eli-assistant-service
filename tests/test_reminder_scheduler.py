"""
Reminder content builders.

WHAT CHANGED, AND WHY THIS FILE SHRANK

The three tests here called `_format_morning_brief`, `_format_task_reminder` and
`_format_evening_checkin`, each taking flat keyword arguments and returning a
plain string with a deep link in it. None of those functions exist. The builders
are now `_morning_brief_content(ctx, yesterday_str)` and
`_evening_checkin_content(ctx, date_str)` — async, taking a whole `UserContext`,
and returning the rich `content` dict both the Sunshine clients and Sendblue's
`send_rich` accept.

So these were not failing tests, they were tests of a deleted API, passing
nothing and asserting nothing for however long that has been true. Testing the
two async ones properly means building a `UserContext` and stubbing Gemini, which
belongs with the work that repoints this scheduler at Sendblue (see
docs/2026-10-02-assistant-hardening.md §3e) — the sends are currently gated on
`SINCH_APP_ID`, which is unset in production, so nothing it builds is being
delivered at all.

`_task_reminder_content` is sync and takes a plain dict, so it is covered here.
"""
from app.services.reminder_scheduler import _task_reminder_content


TASK = {
    "task_id": "breathwork_10",
    "name": "Breathwork",
    "duration_minutes": 10,
    "scheduled_time": "07:30",
}


def test_task_reminder_names_the_task_and_its_length():
    content = _task_reminder_content(TASK)
    assert content["type"] == "text"
    assert "Breathwork" in content["text"]
    assert "10 min" in content["text"]
    assert "07:30" in content["text"]


def test_task_reminder_offers_the_session_as_a_link():
    """The deep link has to be a `link` action: Sendblue's send_rich turns those
    into a bare URL on its own line, which is what iMessage renders as a card."""
    links = [a for a in _task_reminder_content(TASK)["actions"] if a["type"] == "link"]
    assert len(links) == 1
    assert links[0]["uri"] == "entropy://session/breathwork_10"


def test_the_replies_are_postbacks_not_replies():
    """Sunshine refuses `reply` actions in the same message as a link, so these
    are postbacks. Sendblue flattens them to "Reply: Done · Skip · Why?" and
    IntentRouter parses the typed answer — so the same three words have to land
    on the same three handlers on both channels."""
    actions = _task_reminder_content(TASK)["actions"]
    assert not any(a["type"] == "reply" for a in actions)
    payloads = {a["payload"] for a in actions if a["type"] == "postback"}
    assert payloads == {"TASK_COMPLETE", "TASK_SKIP", "TASK_WHY"}
