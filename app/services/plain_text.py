"""Markdown out, plain text in — because iMessage has no markdown.

WHY THIS EXISTS

Sendblue sends a plain string and iMessage draws it literally. There is no
renderer: `**Action Steps:**` arrives with the asterisks showing, and a model
that writes a tidy markdown answer produces a message that looks broken.

It was happening. Of 56 assistant turns in production history, 15 carried
markdown — `**Action Steps:**`, `**Warmup Protocol (15-20 Minutes)**`,
`* Sunlight & Stroll: 06:48`, `- Bedtime Before 23:00`. Better than a quarter of
replies.

WHY A STRIPPER AND NOT JUST A PROMPT RULE

The prompt is also fixed, and that is the better half of the job: text written as
prose reads better than text written as markdown and then flattened. But a prompt
is a request. Two of the three paths that reach iMessage go through a model
(the assistant loop and qa_handler), models regress toward markdown whenever the
content is list-shaped, and the failure is silent — nothing errors, the member
just gets asterisks. So the send path enforces what the prompt asks for.

WHAT IT DELIBERATELY DOES NOT DO

It does not try to be a markdown parser. It handles the constructs models
actually emit in chat replies, and leaves anything ambiguous alone — a lone
asterisk in "2 * 3" stays, and `user_id` keeps its underscore. Over-stripping
would corrupt real text, which is worse than leaving one stray symbol.
"""
from __future__ import annotations

import re

#: ```lang\n…\n``` -> the contents. Done before inline code so the fence markers
#: do not survive as stray backticks.
_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\n?(.*?)```", re.S)

#: `code` -> code. Single backticks only; the fence above already ran.
_INLINE_CODE = re.compile(r"`([^`\n]+)`")

#: **bold** and __bold__ -> the inner text. Non-greedy, and the inner text may not
#: start or end with whitespace, so "2 ** 3" and a line of "***" are left alone.
_BOLD_STAR = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.S)
_BOLD_UNDER = re.compile(r"__(?=\S)(.+?)(?<=\S)__", re.S)

#: *italic* -> italic. Single asterisk, so the guards matter more: the opener must
#: follow a start/space/bracket and the closer must precede an end/space/punct.
_ITALIC_STAR = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")

#: _italic_ -> italic. The lookarounds are what keep `user_id`, `log_date` and
#: `apply_to_recurring` intact: an underscore touching a word character on the
#: outside is part of an identifier, not emphasis.
_ITALIC_UNDER = re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])")

#: ## Heading -> Heading. The hashes carry nothing once there is no renderer.
_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+")

#: "- item", "* item", "+ item" -> "• item". Not deleted: the list was the right
#: shape, it just needs a character iMessage draws. Matches the bullet the
#: digests already use.
_BULLET = re.compile(r"(?m)^([ \t]*)[-*+][ \t]+(?=\S)")

#: "> quoted" -> "quoted".
_QUOTE = re.compile(r"(?m)^[ \t]{0,3}>[ \t]?")

#: A line of only --- or *** or ___ : a horizontal rule, which has no plain-text
#: equivalent worth keeping.
_RULE = re.compile(r"(?m)^[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*$\n?")

#: [text](url) -> "text: url", or just the url when there is no text.
#:
#: This one is a correctness fix, not only cosmetics. sendblue_webhook.split_links
#: pulls our URLs out to send as their own message (so iMessage draws a preview
#: card) by REPLACING the URL with "" in the text — which turns
#: "[your vitals](https://…/m#x)" into the literal "[your vitals]()". Converting
#: first means split_links sees a bare URL and does the right thing.
_MD_LINK = re.compile(r"\[([^\]\n]*)\]\((\s*<?)(\S+?)(>?\s*)\)")

#: Three or more newlines collapse to a paragraph break. Models pad around
#: headings that are no longer there.
_BLANK_RUN = re.compile(r"\n{3,}")


def _link(m: re.Match) -> str:
    text, url = (m.group(1) or "").strip(), m.group(3)
    if not text or text == url:
        return url
    # "text: url" rather than "text (url)": split_links strips the URL and then
    # rstrips a trailing colon, so the member reads "your vitals" followed by the
    # card. A parenthesis would be left dangling.
    return f"{text}: {url}"


#: Between two parts of a reply that should arrive as separate iMessages.
#:
#: An offer tacked onto the end of a confirmation ("Logged — 540 kcal. Save it
#: as 'daily lunch'?") is read as part of the receipt and skimmed past. Its own
#: bubble, a beat later, is read as a question. INVISIBLE SEPARATOR (U+2063) on
#: its own between blank lines: the Sendblue sender splits on it, and a surface
#: that does not (the app's chat) shows nothing worse than a paragraph break.
BUBBLE_BREAK = "\n\n\u2063\n\n"


def bubbles(text: str | None) -> list[str]:
    """A reply split at BUBBLE_BREAK, empty parts dropped."""
    return [p.strip() for p in (text or "").split("\u2063") if p.strip()]


def to_plain(text: str | None) -> str:
    """Markdown-ish text to something iMessage renders as written."""
    if not text:
        return ""

    out = _FENCE.sub(lambda m: m.group(1).strip("\n"), text)
    out = _INLINE_CODE.sub(r"\1", out)
    out = _MD_LINK.sub(_link, out)
    # Bold before italic, or "**x**" loses one pair of markers and keeps the other.
    out = _BOLD_STAR.sub(r"\1", out)
    out = _BOLD_UNDER.sub(r"\1", out)
    out = _ITALIC_STAR.sub(r"\1", out)
    out = _ITALIC_UNDER.sub(r"\1", out)
    # Rules before bullets: a "---" line would otherwise become "• --".
    out = _RULE.sub("", out)
    out = _HEADING.sub("", out)
    out = _BULLET.sub(r"\1• ", out)
    out = _QUOTE.sub("", out)
    out = _BLANK_RUN.sub("\n\n", out)

    # Trailing whitespace per line: markdown uses two spaces as a line break and
    # iMessage shows them as a ragged right edge.
    out = "\n".join(line.rstrip() for line in out.split("\n"))
    return out.strip()
