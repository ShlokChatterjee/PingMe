"""Turn a chat answer into safe HTML with [#id] citations as links to the items.

Claude's text is escaped first, so nothing it writes (or quotes from an email) can
become markup. Only citations of items the tools actually returned in that turn
(ChatAnswer.cited_ids) become links; any other [#n] stays plain text, marked as
unverified.
"""

from __future__ import annotations

import re

from markupsafe import Markup, escape

CITATION = re.compile(r"\[#(\d+)\]")
BOLD = re.compile(r"\*\*(.+?)\*\*")
UNVERIFIED = (
    '<span class="cite unverified" title="Not one of the items PingMe looked up">'
    "[#{item_id}]</span>"
)


def citation_link(item_id: int) -> str:
    return (
        f'<a class="cite" href="/items/{item_id}" hx-get="/items/{item_id}/panel" '
        f'hx-target="#item-panel" hx-swap="innerHTML" hx-push-url="false">#{item_id}</a>'
    )


def render_answer(text: str, cited_ids: list[int] | set[int]) -> Markup:
    allowed = set(cited_ids)
    html = str(escape(text))
    html = BOLD.sub(r"<strong>\1</strong>", html)

    def cite(match: re.Match[str]) -> str:
        item_id = int(match.group(1))
        if item_id in allowed:
            return citation_link(item_id)
        return UNVERIFIED.format(item_id=item_id)

    return Markup(CITATION.sub(cite, html))  # noqa: S704 - built from escaped text
