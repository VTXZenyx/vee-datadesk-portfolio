"""The model's structured requests, executed by DataDesk (Session 27, D-163).

Live traces showed four models failing the same requests for the same reasons: the search tool needed a family the employee
had not named, knew fewer field names than the employee, could not take "8.8" as a class, and a supplier row on screen could
not be named at all. DataDesk then re-read the sentence with its own patterns and answered something else.

This module takes a request as the model states it and executes it exactly, with DataDesk's own rules:

- a family is the one named, the one being searched, or the only one whose fields and values fit every condition;
- a field is found by the business's own names for it, a choice by its recorded values and approved terms;
- a number is one the employee typed (a placeholder) or one DataDesk showed; the model never supplies a number;
- "P2" or "S1" as a value means that product's or supplier row's own recorded value, read locally. When a supplier value
  decided a search, nothing about the result leaves DataDesk;
- a condition DataDesk can't use is reported, never dropped. A value the model understood from other words is named in the
  reply ("I took that as surface finish Hot-dip galvanised"), so the employee can see the reading.

Every search runs through the one typed catalogue query (query.py): approved, active revisions and public fields only.
"""
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from . import query as q
from .interpretation import _convert, _unit_after, fields_for, resolve_field

SUPPLIER_REF = re.compile(r"^S(\d{1,2})$")
PRODUCT_REF = re.compile(r"^P\d{1,3}$")
# "P2", or "P2 outside diameter" when another field of that product is meant (a housing seat for a bearing's outside diameter).
VALUE_OF = re.compile(r"^(?P<ref>[PS]\d{1,3})(?:(?:'s)?[\s.:]+(?P<field>[A-Za-z][A-Za-z _-]+))?$")
NUMERIC = ("decimal", "integer")
SPOKEN_NUMBERS = {"1": r"\b(?:singles?|one|individual(?:ly)?)\b", "2": r"\b(?:pairs?|twos?|two)\b", "3": r"\bthrees?\b", "4": r"\bfours?\b",
                  "5": r"\bfives?\b", "6": r"\bsix(?:es)?\b", "8": r"\beights?\b", "10": r"\btens?\b", "12": r"\b(?:twelves?|dozens?)\b",
                  "20": r"\btwent(?:y|ies)\b", "25": r"\btwenty[\s-]fives?\b", "50": r"\bfift(?:y|ies)\b", "100": r"\bhundreds?\b"}


@dataclass
class Conditions:
    family: str
    found: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    dropped: list = field(default_factory=list)      # conditions of the active search the employee takes away ("any length")
    private: bool = False        # a supplier row's value is one of the conditions


def _singular(text):
    return re.sub(r"(?<=[a-z]{2})s\b", "", re.sub(r"[\s_-]+", " ", str(text or "").casefold()).strip())


def family_of(workspace, name, lexicons=None):
    """The key of the family with this name ("seals", "Rod seal", "bearing housing"), or None."""
    lexicons = lexicons if lexicons is not None else q.lexicon(workspace)
    wanted = _singular(name)
    if not wanted:
        return None
    for key, words in lexicons.items():
        if wanted in {_singular(key), _singular(words.label), _singular(words.plural), *(_singular(n) for n in words.names)}:
            return key
    inside = [k for k, words in lexicons.items() if any(_singular(n) in wanted for n in (words.label, *words.names))]
    return inside[0] if len(inside) == 1 else None


def field_of(workspace, words, name):
    """The key of a searchable field by any of the business's names for it."""
    folded = re.sub(r"[\s_()-]+", " ", str(name or "").casefold().replace("(mm)", "")).strip()
    if not folded:
        return None
    if folded.replace(" ", "_") in words.fields:
        return folded.replace(" ", "_")
    if tuple(folded.split()) in words.aliases:
        return words.aliases[tuple(folded.split())]
    labels = {re.sub(r"[\s()-]+", " ", words.label_of(k).casefold()).strip(): k for k in words.fields}
    if folded in labels:
        return labels[folded]
    found = resolve_field(fields_for(workspace, words.key), folded)
    if found is not None and found.key in words.fields:
        return found.key
    near = [k for label, k in labels.items() if folded in label or label in folded]
    return near[0] if len(near) == 1 else None


def choice_values(words, key, raw):
    """Every recorded spelling of the allowed value this text names for a field (empty when it names none or several)."""
    squashed = q.squash(raw)
    owners = {v for n, v in words.values.get(squashed, ()) if n == key}
    if not owners:
        owners = {v for n, v in words.words.get(str(raw).casefold().strip(), ()) if n == key}
    if not owners:
        parts = [p for p in re.split(r"[\s-]+", str(raw).casefold()) if p]
        sets = [{v for n, v in words.words.get(p, ()) if n == key} for p in parts]
        owners = set.intersection(*sets) if sets and all(sets) else set()
    return owners if len({q.squash(words.display.get(q.squash(v), v)) for v in owners}) == 1 else set()


def _said(text, words, key, values):
    """True when the employee's own words name one of these values (the reading needs no explanation)."""
    tokens = q.normalise(text).split()
    for size in (3, 2, 1):
        for i in range(len(tokens) - size + 1):
            if choice_values(words, key, " ".join(tokens[i:i + size])) & set(values):
                return True
    return False


class Reader:
    """Turns the filters of one model request into typed conditions."""

    def __init__(self, turn):
        self.turn = turn
        self.text = getattr(turn, "typed", turn.message.text)
        self.workspace = turn.ctx.workspace
        self.lexicons = q.lexicon(self.workspace)

    def recorded(self, ref, key, name=""):
        """(value, private) recorded for a field of a shown product or supplier row."""
        if name:
            family = (self.turn.supplier_row(ref) or self.turn.resolve_ref(ref) or {}).get("family")
            key = field_of(self.workspace, self.lexicons[family], name) if family in self.lexicons else None
            if key is None:
                return None, False
        row = self.turn.supplier_row(ref)
        if row is not None:
            return row["values"].get(key, ""), True
        target = self.turn.resolve_ref(ref)
        if target and target.get("id"):
            release = q.released_revisions(self.workspace).filter(item_id=target["id"]).first()
            if release is not None:
                return release.facts.get(key, ""), False
        return None, False

    def number(self, raw, spec):
        # Session 29: "<N1> inch" repeats the employee's unit; the conversion below uses the unit in the employee's own words.
        unit = re.fullmatch(r"(<N\d+>)\s*(?:mm|millimet(?:re|er)s?|cm|centimet(?:re|er)s?|inch(?:es)?|in|\"|mils?)\.?", raw, re.I)
        if unit and unit[1] in self.turn.placeholders:
            raw = unit[1]
        token = self.turn.placeholders.get(raw)
        if token is not None:
            value, _note = _convert(token["raw"], _unit_after(self.text, token["span"][1]), spec) if spec is not None else (
                token["value"], "")
            raw = value if value is not None else token["value"]
        elif raw in SPOKEN_NUMBERS and re.search(SPOKEN_NUMBERS[raw], self.text, re.I):
            pass                        # "which come in hundreds?": the employee's own word for the number
        elif not (re.fullmatch(r"\d+(?:\.\d+)?", raw) and re.search(r"(?<![\d.])" + re.escape(raw) + r"(?![\d.])", self.turn.shown_text())):
            return None
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return None

    def read(self, family, filters):
        words = self.lexicons[family]
        specs = {f.key: f for f in fields_for(self.workspace, family)}
        out, equal, unequal, limits = Conditions(family), {}, {}, {}
        for item in filters or []:
            if not isinstance(item, dict):
                continue
            name, op = str(item.get("field") or ""), str(item.get("op") or "is")
            raw, second = (str(item.get(k) or "").strip() for k in ("value", "value2"))
            key = field_of(self.workspace, words, name)
            if key is None:
                elsewhere = {n for n, _v in words.values.get(q.squash(self.literal(raw)), ())}
                key = next(iter(elsewhere)) if len(elsewhere) == 1 else None
            if key is None:
                out.problems.append(f"{words.plural} have no “{name}” to search by; their fields are "
                                    + ", ".join(words.label_of(k) for k in words.fields))
                continue
            label = words.label_of(key)
            if op == "not_recorded":
                out.found.append(q.Condition(key, "blank"))
                continue
            if op == "any":
                out.dropped.append(key)
                continue
            other = VALUE_OF.match(raw)
            if other and (SUPPLIER_REF.match(other["ref"]) or self.turn.resolve_ref(other["ref"])):
                value, private = self.recorded(other["ref"], key, other["field"] or "")
                if value in (None, ""):
                    out.problems.append(f"{raw} has no recorded {label}")
                    continue
                out.private = out.private or private
                typed = q.decimal(value) if words.fields[key][1] in NUMERIC else value
                if op == "is" or op == "around":
                    equal.setdefault(key, []).append(typed)
                elif op == "is_not":
                    unequal.setdefault(key, []).append(typed)
                elif isinstance(typed, Decimal):
                    limits.setdefault(key, {}).update(self.limit(op, typed, None))
                continue
            if words.fields[key][1] in NUMERIC:
                number = self.number(raw, specs.get(key))
                if number is None:
                    out.problems.append(f"give the {label} as a number the employee typed")
                    continue
                if op == "is":
                    equal.setdefault(key, []).append(number)
                elif op == "is_not":
                    unequal.setdefault(key, []).append(number)
                elif op == "between":
                    high = self.number(second, specs.get(key))
                    if high is None:
                        out.problems.append(f"a range of {label} needs two numbers the employee typed")
                        continue
                    limits.setdefault(key, {}).update({"low": min(number, high), "high": max(number, high)})
                elif op == "around":
                    margin = max(number / (5 if "length" in key else 10), Decimal(1) if number >= 5 else number / 5)
                    limits.setdefault(key, {}).update({"low": number - margin, "high": number + margin})
                else:
                    limits.setdefault(key, {}).update(self.limit(op, number, None))
                continue
            literal = self.literal(raw)
            if op in ("at_least", "at_most", "more_than", "less_than") and q.decimal(literal) is not None:
                # Session 27: "8.8 or better": the recorded grades that are numbers, compared as numbers (A2-70 is not on that scale).
                limit = q.Condition(key, "range", **self.limit(op, q.decimal(literal), None))
                fits = [v for v in words.recorded.get(key, ()) if limit.holds(v)]
                if fits:
                    equal.setdefault(key, []).extend(sorted(fits, key=q.decimal))
                    continue
            values = choice_values(words, key, literal)
            if not values:
                other = {n for n, _v in (*words.values.get(q.squash(literal), ()), *words.words.get(literal.casefold(), ()))} - {key}
                if len(other) == 1 and words.fields[next(iter(other))][1] not in NUMERIC:
                    key = next(iter(other))
                    label = words.label_of(key)
                    values = choice_values(words, key, literal)
            if not values:
                known = sorted({words.display.get(q.squash(v), v) for v in words.recorded.get(key, ())})
                out.problems.append(f"“{raw}” is not a recorded {label}" + (
                    f" (recorded: {', '.join(known)})" if known and len(known) <= 12 and self.turn.may_list(family, key) else ""))
                continue
            excluded = {v for k, vs in self.negated(family).items() if k == key for v in vs}
            if op == "is" and values & excluded:
                op = "is_not"                # S26-01: a value the employee excluded is never searched for
            if not _said(self.text, words, key, values) and not self.turn.value_shown(literal):
                shown = words.display.get(q.squash(next(iter(values))), next(iter(values)))
                out.notes.append(f"I took that as {label} {'not ' if op == 'is_not' else ''}{shown}.")
            (unequal if op == "is_not" else equal).setdefault(key, []).extend(sorted(values))
        for key, values in equal.items():
            if key in limits:
                continue
            out.found.append(q.Condition(key, "in", tuple(dict.fromkeys(values))))
        out.found += [q.Condition(k, "not_in", tuple(dict.fromkeys(v))) for k, v in unequal.items()]
        out.found += [q.Condition(k, "range", **v) for k, v in limits.items()]
        return out

    def literal(self, raw):
        """The employee's own characters behind a placeholder ("8.8"), or the value as the model gave it."""
        token = self.turn.placeholders.get(raw)
        return token["raw"] if token is not None else raw

    @staticmethod
    def limit(op, value, _second):
        return {"at_least": {"low": value}, "more_than": {"low": value, "low_open": True},
                "at_most": {"high": value}, "less_than": {"high": value, "high_open": True}}.get(op, {"low": value, "high": value})

    def negated(self, family):
        if not hasattr(self, "_negated"):
            self._negated = {}
        if family not in self._negated:
            from .criteria import negated_values
            self._negated[family] = negated_values(self.text, self.workspace, family)
        return self._negated[family]

    def choose(self, name, filters, previous=None):
        """The conditions of the family a request is about: named, being searched, named in the message, or the only one that fits."""
        named = family_of(self.workspace, name, self.lexicons)
        if named:
            return self.read(named, filters)
        if name and _singular(name) not in ("", "any", "other", "product", "part", "item", "all"):
            raise ValueError("this business has no product family with that name; it records "
                             + ", ".join(w.plural for w in self.lexicons.values()))
        if previous in self.lexicons:
            return self.read(previous, filters)
        said = [k for k, w in self.lexicons.items() if q.read(self.text, w).family_named]
        pool = said or list(self.lexicons)
        readings = [self.read(k, filters) for k in pool]
        fewest = min(len(r.problems) for r in readings)
        best = [r for r in readings if len(r.problems) == fewest]
        if len(best) > 1:
            # Only a family with products that meet the conditions can be meant; two such families are a real question.
            fits = [r for r in best if r.found and q.select(self.workspace, q.Query((r.family,), tuple(r.found)))]
            best = fits or best
        if len(best) != 1:
            raise ValueError("more than one product family fits: " + ", ".join(self.lexicons[r.family].plural for r in best)
                             + ". Ask which one they mean, or pass family if the conversation makes it clear.")
        return best[0]


def search(turn, args):
    """search_products as the model states it."""
    from . import answers
    reader = Reader(turn)
    state = turn.state
    previous = q.from_legacy(state.criteria, state.configured_search, reader.lexicons)
    keep = bool(args.get("keep_previous")) and previous is not None
    filters = [f for f in (args.get("filters") or []) if isinstance(f, dict)]
    conditions = reader.choose(args.get("family"), filters, previous.families[0] if keep and len(previous.families) == 1 else None)
    words = reader.lexicons[conditions.family]
    turn.problems += conditions.problems
    found = list(conditions.found)
    if not turn.analysis.has("product"):
        # Session 27: recorded names the model is not shown ("hex bolt", "cap screw") that the employee typed are applied here.
        stated = {c.field for c in found}
        named = [c for c in q.read(turn.message.text, words).query.conditions if c.field not in stated and words.fields[c.field][1] == "text"]
        found += named
        if named:
            turn.applied = "DataDesk also applied the product name the employee used; every product shown has it."
    extreme = args.get("extreme") if isinstance(args.get("extreme"), dict) else None
    ranked = None
    if extreme:
        key = field_of(reader.workspace, words, extreme.get("field"))
        if key is None or not q._Reader("", words).sortable(key):
            raise ValueError("that can't be ranked; use one of: " + ", ".join(
                words.label_of(k) for k, (_l, kind, _u, _a) in words.fields.items() if kind in NUMERIC))
        high = extreme.get("which") == "highest"
        ranked = (key, 1 if high else -1, _ranking_word(turn.message.text, high))
    if filters and not found and not ranked and not keep and not conditions.dropped:
        raise ValueError("; ".join(turn.problems) or "no usable search condition")
    result = answers.run_conditions(turn.ctx, state, conditions.family, found, ranked, keep, conditions.dropped)
    if conditions.notes:
        result.data["notes"] = [*conditions.notes, *(result.data.get("notes") or [])]
        result.text = " ".join(conditions.notes) + " " + result.text
    if conditions.private:
        result.data["local_only"] = True
    return result


def _ranking_word(text, high):
    for word, (_field, sign) in q.EXTREMES.items():
        if (sign > 0) == high and re.search(rf"\b{word}\b", text, re.I):
            return word
    return "highest" if high else "lowest"


def not_in_catalogue(turn, result):
    """Keep only the supplier rows no approved product matches in every value both record."""
    reader = Reader(turn)
    rows = result.data.get("sources") or []
    kept = []
    for row in rows:
        words = reader.lexicons.get(row.get("family"))
        if words is None:
            kept.append(row)
            continue
        shared = [(k, v) for k, v in row["values"].items() if k in words.fields and v not in (None, "")]
        conditions = [q.Condition(k, "in", (q.decimal(v),) if words.fields[k][1] in NUMERIC else (v,)) for k, v in shared]
        if not conditions or not q.select(reader.workspace, q.Query((words.key,), tuple(conditions))):
            kept.append(row)
    return kept


def supplier(turn, args):
    """find_supplier_rows with typed conditions, or None when the request has none (DataDesk's own browse answers it)."""
    from . import answers
    reader = Reader(turn)
    filters = [f for f in (args.get("filters") or []) if isinstance(f, dict)]
    named = family_of(reader.workspace, args.get("family"), reader.lexicons)
    if args.get("not_in_catalogue") is True:
        keys = [named] if named else list(reader.lexicons)
        everything = answers.supplier_rows_with(turn.ctx, {k: [] for k in keys}, keys, reader.lexicons)
        kept = not_in_catalogue(turn, everything) if everything is not None else []
        return answers.supplier_rows_told(turn.ctx, kept, reader.lexicons, keys, "that no approved product of ours matches")
    if not filters and not named:
        return None
    if not filters:
        return answers.supplier_rows_with(turn.ctx, {named: []}, [named], reader.lexicons)
    previous = q.from_legacy(turn.state.criteria, turn.state.configured_search, reader.lexicons)
    conditions = reader.choose(args.get("family"), filters, previous.families[0] if previous and len(previous.families) == 1 else None)
    turn.problems += conditions.problems
    if not conditions.found:
        raise ValueError("; ".join(conditions.problems) or "no usable condition")
    return answers.supplier_rows_with(turn.ctx, {conditions.family: conditions.found}, [conditions.family], reader.lexicons)


def catalogue_guide(turn):
    """What this business records, for the model's standing instructions: family names, and for each the fields and allowed
    values the owner already shares with the AI (the same rule as the fields of a product in progress)."""
    guide = []
    for key, words in q.lexicon(turn.ctx.workspace).items():
        fields = turn.field_guide(key)
        if not fields:
            continue
        guide.append({"family": words.label, "fields": fields})
    return guide


SAME_AGAIN = re.compile(r"\b(?:cop(?:y|ies|ied|ying)|clon(?:e|ed|ing)|duplicat(?:e|ed|ing)|replicat\w+|same|identical|like|again|another|version|"
                        r"apart\s+from|except|otherwise|rest|only|just|match(?:ing)?|but|leave|leaving|keep|keeping|alone|unchanged|stay\w*)\b", re.I)
