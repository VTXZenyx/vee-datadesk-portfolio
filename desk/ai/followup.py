"""Clarification as a first-class operation (Session 23, D-118).

Before Session 23 an ambiguity ("2 products fit that description...") was a dead end: the employee's answer ("the
6 mm wide one") was read as a new message on its own, and whatever the original request asked for (a new seal
1 mm wider, a new code) was lost. Both expected clarifications in the Session 22 untouched run failed.

A clarification is now recorded with the reply that asks it:

    {"kind": "reference" | "missing_reference", "request": <employee message pk>, "operation": "create" | ...,
     "candidates": [material ids], "reason": "..."}

When the employee's next message answers it (an ordinal, a code, or a description that fits exactly one
candidate; or, for a missing reference, exactly one existing product code), DataDesk continues the ORIGINAL
request with the chosen reference: the original message stays the evidence for every value it carried, and the
chosen product replaces only the ambiguous reference. Anything else (a new search, a question, a different task)
is handled normally and the clarification lapses. DataDesk never chooses among candidates itself.
"""
import re

from django.db.models import Q

KINDS = ("reference", "missing_reference")
# A new piece of work, not an answer to the question asked.
NEW_WORK = re.compile(r"\b(?:find|search|show\s+me|look\s+(?:for|up)|list|compare|difference|what\s+(?:is|are|does)|"
                      r"why|how|cancel|never\s*mind|forget\s+it|start\s+(?:again|over))\b", re.I)


VALUE_ONLY = re.compile(r"^\W*(?:(?:and|with|in|it'?s|make\s+it)\s+)*(?:a\s+)?(?:packs?|box(?:es)?|bags?|cartons?)\s+(?:of\s+)?\d+\W*$|^\W*\d+\s+(?:per|to\s+a|in\s+a)\s+"
                        r"(?:pack|box|bag|carton)\W*$", re.I)


def record(kind, request, candidates=(), operation="create", reason=""):
    """The structured clarification stored with the asking reply's data."""
    assert kind in KINDS
    return {"kind": kind, "request": request.pk, "operation": operation,
            "candidates": [c["material_id"] for c in candidates if c.get("material_id")][:6], "reason": reason[:160]}


def _only_a_value(ctx, text, state):
    """Session 26: "PU93" or "compact" while DataDesk only offered references: a detail of the new product, not a choice among them."""
    from . import query
    family = (state.planned or {}).get("family")
    words = query.lexicon(ctx.workspace).get(family) if family else None
    return words is not None and query.squash(text.strip(" .!,")) in words.values


def pending(state):
    clarification = (state.last or {}).get("clarification")
    return clarification if isinstance(clarification, dict) and clarification.get("kind") in KINDS else None


def _codes_in(text, codes):
    folded = text.casefold()
    return [c for c in codes if re.search(rf"(?<![\w-]){re.escape(c.casefold())}(?![\w-])", folded)]


def choose(text, rows):
    """The one candidate the employee's answer names, or None (none or several fit)."""
    from .intent import _picked
    from .interpretation import described
    named = _codes_in(text, [r["material_id"] for r in rows])
    if len(named) == 1:
        return next(r for r in rows if r["material_id"] == named[0])
    picked = _picked(text, rows)
    if len(picked) == 1:
        return picked[0]
    fits = described(text, rows)
    return fits[0] if len(fits) == 1 else None


def answered(ctx, conversation, employee, state):
    """(original employee message, chosen product row, clarification) when this message answers a pending
    clarification; otherwise None."""
    clarification = pending(state)
    if clarification is None:
        return None
    text = employee.text.strip()
    if len(text.split()) > 14 or (NEW_WORK.search(text) and not _codes_in(text, clarification["candidates"])):
        return None
    from .requests import asks_only
    if asks_only(text) and not _codes_in(text, clarification["candidates"]):
        return None        # Session 26: "what did we call the last seal?" is a question, not the answer "the last one"
    from .extract import RELATIVE_CHANGE
    if RELATIVE_CHANGE.search(text) or re.search(r"\b(?:but|make\s+it|change|set|instead)\b", text, re.I):
        return None        # the answer carries its own instruction: handled as a request of its own
    if clarification["operation"] == "create" and (VALUE_ONLY.match(text) or (clarification.get("reason") == "which reference" and _only_a_value(ctx, text, state))):
        return None        # Session 26: "pack of 5" describes the new product; "the pack of 5 one" chooses among the products shown
    original = conversation.messages.filter(pk=clarification["request"], author="employee").first()
    if original is None or original.pk == employee.pk:
        return None
    from . import engine  # noqa: E402
    if clarification["kind"] == "reference":
        rows = [r for r in state.results if r.get("material_id") in clarification["candidates"]]
        if len(rows) < 2:
            return None
        chosen = choose(text, rows)
        if chosen is None:
            # Session 24 (D24-04): "the 46 one" after "the 6.3 wide one": the answer narrows the original description.
            from .interpretation import description_part
            chosen = choose(description_part(original.text) + " " + text, rows) if original is not None else None
        if chosen is None:
            return None
    else:
        from .extract import extract
        from .intent import _named
        named = [n for n in _named(extract(text), state) if re.search(r"\d", n)]
        if len(named) != 1:
            return None
        resolved, missing = engine._resolve(ctx, [{"material_id": named[0]}])
        if missing or len(resolved) != 1:
            return None
        chosen = resolved[0]
    if not chosen.get("id"):
        resolved, missing = engine._resolve(ctx, [chosen])
        if missing or not resolved:
            return None
        chosen = {**chosen, **resolved[0]}
    if _retired(ctx, chosen):
        return None
    return original, chosen, clarification


def _retired(ctx, row):
    """A product withdrawn after the question was asked is never continued with (Session 23 retirement)."""
    from ..models import Item
    return Item.objects.filter(Q(pk=row.get("id")) & Q(workspace_id=ctx.workspace) & ~Q(lifecycle="active")).exists()
