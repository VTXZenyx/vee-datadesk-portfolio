"""Session 24 (D-130): structured search and supplier criteria proposed by the model, validated by DataDesk.

Before Session 24 the model could only pass a size and a few words to `search_products`; for configured families
DataDesk then re-read the employee's sentence with its own patterns, and lost what the model had understood
("between 20 and 30 long" became length 30; "for a 40 rod" became "around 40"). The model now states each search
condition as a typed filter:

    {"field": "length", "op": "between", "value": "<N1>", "value2": "<N2>"}
    {"field": "finish", "op": "is", "value": "zinc"}

DataDesk accepts a filter only when the field exists in the family's schema and is not restricted, every number is
a placeholder DataDesk issued for a number the employee typed (or a number DataDesk itself showed), and every choice
is an allowed value the employee named. The validated criteria are executed by DataDesk's own finder; the model
never queries the database. Supplier comparisons ("more teeth than PLY-30-5-20") name a shown product by its
reference and a field; DataDesk reads that product's recorded value locally and compares supplier rows itself.
"""
import re
from decimal import Decimal, InvalidOperation

from .interpretation import _choice_span, fields_for, resolve_field

OPS = ("is", "is_not", "at_least", "at_most", "between", "more_than", "less_than")


def _number(value, numbers, shown_text):
    """The exact number a filter value stands for, or None (never a number the model made up)."""
    raw = str(value or "").strip()
    # Session 29: "<N1> inch", "<N1>mm": a typed number with its unit repeated. DataDesk converts from the employee's own words, so the
    # handle alone is used; the model never supplies the conversion.
    unit = re.fullmatch(r"(<N\d+>)\s*(?:mm|millimet(?:re|er)s?|cm|centimet(?:re|er)s?|inch(?:es)?|in|\"|mils?)\.?", raw, re.I)
    if unit and unit[1] in numbers:
        raw = unit[1]
    if raw in numbers:
        token = numbers[raw]
        raw = token["value"] if isinstance(token, dict) else token
    elif not (raw and raw.replace(".", "", 1).isdigit() and raw in shown_text):
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None


def negated_values(text, workspace, family):
    """{field: {values}} the employee's own words exclude, from DataDesk's reader (also when the rest is not understood)."""
    from . import query
    words = query.lexicon(workspace).get(family)
    found = {}
    for c in query.read(text, words).query.conditions if words is not None else ():
        if c.op == "not_in":
            found.setdefault(c.field, set()).update(str(v) for v in c.values)
    return found


def validate(text, workspace, family, filters, numbers, shown_text=""):
    """(criteria, problems). criteria = {"family", "equals": {field: value}, "ranges": {field: (op, Decimal)}}."""
    fields = fields_for(workspace, family)
    criteria = {"family": family, "equals": {}, "ranges": {}, "any_of": {}, "excludes": {}}
    problems = []
    excluded = negated_values(text, workspace, family)

    def add(key, value):
        """Session 26: the same field given twice means either value ("16 or 20 long", "open or shielded")."""
        if key in criteria["any_of"]:
            criteria["any_of"][key].append(value)
        elif key in criteria["equals"] and criteria["equals"][key] != value:
            criteria["any_of"][key] = [criteria["equals"].pop(key), value]
        else:
            criteria["equals"][key] = value
    for item in filters or []:
        if not isinstance(item, dict):
            problems.append("a search condition was not understood")
            continue
        f = resolve_field(fields, str(item.get("field") or ""))
        op = str(item.get("op") or "")
        if f is None:
            problems.append(f"“{item.get('field')}” is not a searchable field of this product family")
            continue
        if op not in OPS:
            problems.append(f"unknown condition for the {f.name}")
            continue
        if f.type in ("decimal", "integer"):
            low = _number(item.get("value"), numbers, shown_text)
            if low is None:
                problems.append(f"use a number the employee typed for the {f.name}")
                continue
            if op == "between":
                high = _number(item.get("value2"), numbers, shown_text)
                if high is None:
                    problems.append(f"a range for the {f.name} needs two numbers the employee typed")
                    continue
                low, high = min(low, high), max(low, high)
                criteria["ranges"][f.key + "__min"] = (">=", low)
                criteria["ranges"][f.key + "__max"] = ("<=", high)
            elif op == "is":
                add(f.key, low)
            elif op == "is_not":
                criteria["excludes"].setdefault(f.key, []).append(low)
            else:
                criteria["ranges"][f.key] = ({"at_least": ">=", "at_most": "<=", "more_than": ">",
                                              "less_than": "<"}[op], low)
        elif f.type == "choice":
            if op not in ("is", "is_not"):
                problems.append(f"the {f.name} can only be matched exactly")
                continue
            choice, _span = _choice_span(text, f, str(item.get("value") or ""))
            if choice is None:
                problems.append(f"“{item.get('value')}” is not an allowed {f.name} named in the message")
                continue
            if op == "is" and choice in excluded.get(f.key, ()):
                # Session 26 (S26-01): the employee excluded this value ("anything but N70"); it is never searched FOR.
                op = "is_not"
            if op == "is_not":
                criteria["excludes"].setdefault(f.key, []).append(choice)
            else:
                add(f.key, choice)
        else:
            problems.append(f"the {f.name} can't be searched this way")
    return criteria, problems


def matches(facts, criteria):
    """True when one record's facts satisfy every validated condition (exact Decimal comparison)."""
    for key, wanted in criteria.get("equals", {}).items():
        value = facts.get(key, "")
        if isinstance(wanted, Decimal):
            try:
                if Decimal(str(value)) != wanted:
                    return False
            except (InvalidOperation, ValueError):
                return False
        elif str(value).casefold() != str(wanted).casefold():
            return False
    for key, (op, bound) in criteria.get("ranges", {}).items():
        field = key.split("__")[0]
        try:
            value = Decimal(str(facts.get(field, "")))
        except (InvalidOperation, ValueError):
            return False
        if not {">=": value >= bound, "<=": value <= bound, ">": value > bound, "<": value < bound}[op]:
            return False
    return True


def describe(criteria, labels):
    parts = [f"{labels.get(k, k).lower()} {v}" for k, v in criteria.get("equals", {}).items()]
    words = {">=": "at least", "<=": "at most", ">": "more than", "<": "less than"}
    parts += [f"{labels.get(k.split('__')[0], k).lower()} {words[op]} {v}" for k, (op, v) in criteria.get("ranges", {}).items()]
    return ", ".join(parts)
