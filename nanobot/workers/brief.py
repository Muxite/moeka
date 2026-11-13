"""Build the brief a worker receives so the owner's own words always travel with it (spec 016, 3.2).

The model writes ``request`` and ``context``. A small model can drop a constraint when it
paraphrases, so code appends the owner's verbatim message and marks it as the authority.
"""

from __future__ import annotations

_OWNER_HEADER = "Owner's own words (verbatim; these outrank the summary above if they differ):"


def compose_brief(request: str, context: str = "", owner_text: str = "") -> str:
    """Return the worker brief: the model's request, its context, then the owner's verbatim text."""
    parts = [request.strip()]
    if context.strip():
        parts.append(f"Context:\n{context.strip()}")
    owner = owner_text.strip()
    if owner and owner not in request:
        parts.append(f"{_OWNER_HEADER}\n{owner}")
    return "\n\n".join(p for p in parts if p)
