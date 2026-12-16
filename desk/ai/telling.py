"""How DataDesk words its own answers (Session 27, D-165).

DataDesk's exact answers are shown at once, without a model. They were written like query reports: every reply about a plan
repeated the whole plan and asked for the product code again, and a list named each condition with its field label. The panel
under Suggested changes already shows the whole plan and the cards show the products, so the reply says what is new:

    "Width is now 5.5 mm (RS-102382 has 5 mm). Still to come: the product code and the outer diameter."

Nothing here decides a value. The numbers come from the same plan preview the panel and the suggestions use.
"""
import re
from dataclasses import replace

from . import query as q

BUILT_IN = ("rod", "gasket")
# The parts of a plan reply that only repeat what the panel shows. What is left (a question, a size that has to be given again
# because something it depends on changed, a supplier row) is kept word for word.
REPEATED = (
    re.compile(r"Okay, a new [^.]*? based on \S+ \(approved revision \d+\)\.(?: I'll copy its .*?\.(?=\s+[A-Z“]|\s*$))?"),
    re.compile(r"Okay, a new [^.]{1,60}\."),
    re.compile(r"Noted from you: .*?\.(?=\s+[A-Z“]|\s*$)"),
    re.compile(r"Planned(?: [a-z ]+)?: .*?\.(?=\s+[A-Z“]|\s*$)"),
    re.compile(r"What product code should the new [^?]*\?"),
)


def _join(parts, word="and"):
    parts = [p for p in parts if p]
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} {word} {parts[-1]}" if parts else ""


def short(conditions, words):
    """"PT-B, 45 mm, not wiper seal": the conditions as a person would say them, with a label only where a value needs one."""
    from .answers import _unit, _values
    parts = []
    for c in conditions:
        label, unit = words.label_of(c.field), _unit(words, c.field)
        numeric = words.fields[c.field][1] in ("decimal", "integer")
        if c.op == "blank":
            parts.append(f"no {label} recorded")
            continue
        if c.op == "near":
            parts.append(f"around {q.plain(c.values[0])}{unit}" if c.field == "nominal_mm" else f"{label} around {q.plain(c.values[0])}{unit}")
            continue
        if c.op == "range":
            low = f"{'over' if c.low_open else 'at least'} {q.plain(c.low)}" if c.low is not None else ""
            high = f"{'under' if c.high_open else 'up to'} {q.plain(c.high)}" if c.high is not None else ""
            if c.field == "thread":
                parts.append(_join([f"{'over ' if c.low_open else 'M' if high else 'from M'}{q.plain(c.low)}" if low else "",
                                    f"{'under ' if c.high_open else 'M' if low else 'up to M'}{q.plain(c.high)}" if high else ""], "to"))
                continue
            span = f"{q.plain(c.low)} to {q.plain(c.high)}" if low and high and not (c.low_open or c.high_open) else " and ".join(
                x for x in (low, high) if x)
            parts.append(f"{label} {span}{unit}")
            continue
        values = [str(v) for v in _values(c.values, words if not numeric else None)]
        bare = not numeric and all(re.search(r"[A-Za-z]", v) for v in values)
        text = _join(values, "or") + unit
        if c.field == "nominal_mm":
            bare = True
        parts.append(("not " if c.op == "not_in" else "") + (text if bare else f"{label} {text}"))
    return ", ".join(parts)


def found(total, what, conditions, words, cards, card_text):
    """The reply above a list of products that meet every condition."""
    said = short(conditions, words) if conditions else ""
    text = f"I found {total} approved {what}" + (f": {said}." if said else ".")
    if total > q.SHOWN:
        text += " Here are the first five; narrow it down with a size, material or type."
    elif total <= 2:
        text += " " + " ".join(f"{card_text(c)}." for c in cards)
    return text


# ------------------------------------------------------------------------------------------------ a change to the plan
def plan_change(ctx, conversation, message, before, text, data):
    """A reply that says what this message changed in a plan that was already open, or the reply unchanged."""
    from .engine import _approved_reference, _plan_preview, required_fields
    old, new = before.planned or {}, data.get("planned") or {}
    family = new.get("family")
    if data.get("intent") != "create" or not old or not family or old.get("family") != family or new.get("material_id") \
            or before.pending_create or before.draft or data.get("clarification") or data.get("candidates"):
        return text, data
    words = q.lexicon(ctx.workspace).get(family)
    earlier = conversation.messages.filter(author="employee", pk__lt=message.pk).order_by("-pk").first()
    if words is None or earlier is None or not REPEATED[-1].search(text):
        return text, data
    was = _plan_preview(ctx, conversation, earlier, before, family)[0]
    now, workings, problem = _plan_preview(ctx, conversation, message, replace(before, planned=new), family)
    if problem:
        return text, data
    reference, _problem = _approved_reference(ctx, new["reference"], family) if new.get("reference") else (None, "")
    moved = (old.get("reference") or {}).get("material_id") != (new.get("reference") or {}).get("material_id")
    rest = text
    for pattern in REPEATED:
        rest = pattern.sub(" ", rest)
    rest = re.sub(r"\s+", " ", rest).strip()
    label = lambda k: words.label_of(k) if k in words.fields else _label(k, family)
    unit = lambda k: " mm" if k.endswith("_mm") else ""
    changed = [k for k in now if now[k] != was.get(k) and now[k] not in (None, "")]
    parts = []
    if moved and reference is not None:
        # Session 28: a size kept from the reference (a zero change, "copy the 63 PU93 U-cup") is the reference's, not the employee's.
        kept = [k for k in now if str(now[k]) == str(reference.facts.get(k)) and (k not in workings or workings[k][2] == "0")]
        own = [k for k in now if k not in kept]
        first = not (old.get("reference") or {}).get("material_id")
        from .. import services
        parts.append(f"{'Based' if first else 'Now based'} on {reference.item.material_id} (approved revision "
                     f"{services.revision_no(reference.item_id, reference.number)}).")
        copied = [k for k in kept if k in words.fields and words.fields[k][1] in ("decimal", "integer")]
        if first and copied:
            parts.append("Its sizes are kept: " + _join([f"{label(k)} {now[k]}{unit(k)}" for k in copied]) + ".")
        if own:
            parts.append(("From you: " if first else "Your changes still stand: ") + _join([f"{label(k)} {now[k]}{unit(k)}" for k in own]) + ".")
        rest = re.sub(r"\s*Using \S+ as the reference, as you said\.\s*", " ", rest).strip()
        changed = []
    for key in changed:
        source = str(reference.facts.get(key, "")) if reference is not None else ""
        code = reference.item.material_id if reference is not None else ""
        value = f"{now[key]}{unit(key)}"
        name = label(key)[:1].upper() + label(key)[1:]
        if key in workings and workings[key][2] != "0":
            base, origin, delta, _u = workings[key]
            how = f"{base} {'−' if delta.startswith('-') else '+'} {delta.lstrip('-')}" + ("" if origin == "your message" else f" from {origin}")
            parts.append(f"{name} is now {value} (calculated: {how}).")
        elif source and source == str(now[key]):
            parts.append(f"{name} is {'back to ' if was.get(key) not in (None, '') else ''}{value}, the same as {code}.")
        else:
            parts.append(f"{name} is now {value}" + (f" ({code} has {source}{unit(key)})." if source else "."))
    if not parts:
        return text, data
    needed = [label(k) for k in required_fields(family) if k not in now and k != "material_id"]
    needed = list(dict.fromkeys("drawing" if n.startswith("drawing") else n for n in needed))
    parts += [rest] if rest else []
    parts.append("Still to come: " + _join(["the product code", *needed]) + ".")
    sizes = [k for k in ("nominal_mm", "outer_mm", "width_mm", "pack") if k in words.fields and k not in now] if family in BUILT_IN else []
    data = {**data, "changed_fields": changed, "suggestions": data.get("suggestions") or (
        [KEEP_SIZES] if sizes and reference is not None else [])}
    return " ".join(parts), data


KEEP_SIZES = "Keep the rest the same as the reference"


def plan_start(ctx, data):
    """Seals and gaskets copy only the type and grade by themselves (D-13). One tap says the sizes stay too."""
    planned = data.get("planned") or {}
    if data.get("intent") == "create" and planned.get("reference") and planned.get("family") in BUILT_IN and not planned.get("material_id") \
            and not data.get("suggestions") and not data.get("clarification"):
        data = {**data, "suggestions": [KEEP_SIZES]}
    return data


def _label(key, family):
    from .engine import LABELS
    return LABELS.get(key, key.replace("_mm", "").replace("_", " "))


def far_from_reference(ctx, message, state, text, data):
    """Session 27.1: a size the employee set that is nothing like the reference's is questioned in the same reply. "OD 1.5" for a seal
    with an outer diameter of 76 is far more often a change than a size; the value stays visible and the employee decides."""
    from . import schema
    from .interpretation import ops_for
    if data.get("intent") not in ("create", "update") or data.get("worded_by") == "ai":
        return text, data
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    view = schema.for_family(family) if family else None
    chosen = (state.planned or {}).get("reference") or ({"id": state.pending_create.reference.item_id} if state.pending_create and state.pending_create.reference_id else None)
    release = q.released_revisions(ctx.workspace).filter(item_id=chosen["id"]).first() if chosen and chosen.get("id") else None
    if view is None or release is None:
        return text, data
    odd = []
    for key, claim in schema.understand(message.text, view, ops_for(message, view, ctx.workspace)).claims.items():
        f, held, said = view.field(key), q.decimal(release.facts.get(key)), q.decimal(claim["value"])
        if f is not None and f.type == "decimal" and held and said and key.endswith("_mm") and "pitch" not in key and (said * 5 < held * 2 or said * 2 > held * 5):
            odd.append(f"{f.name} {claim['value']} mm is far from {release.item.material_id}'s {release.facts[key]} mm")
    return (f"{text} Please check: {'; '.join(odd)}. If you meant a change, say for example “2 mm less”." if odd else text), data
