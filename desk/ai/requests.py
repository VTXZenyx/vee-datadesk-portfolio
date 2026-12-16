"""What a message asks for when it names products, parts or new codes (Session 26, D-154).

Before Session 26 the verb decided what a typed code meant ("copy X", "based on X"), so an ordinary synonym ("replicate X",
"X again but ...", "sorry, I meant X") was read as something else and a supplier's part number was found only next to the
word "supplier". Here DataDesk first settles the ROLE of every code from its own records:

    an existing product          -> a reference, a subject or a comparison side
    a current supplier row       -> the row to take values from
    neither                      -> the new product's own code

and then reads the request from those roles. The result only adjusts the local understanding (and records the new code's
exact span on the message, like a code the model points at): selection, calculation, evidence and validation stay in the
existing product steps.
"""
import re
from dataclasses import replace

from ..contract import validate_cell
from . import query as q

CODE = re.compile(r"(?<![\w./-])(?=[\w./-]*\d)[A-Za-z0-9][\w./-]{3,}")
STRONG = re.compile(r"\b(?:new|create|creating|clone|cloning|copy|copying|duplicate|duplicating|replicate|replicating|reproduce|mirror|"
                    r"model(?:led)?\s+on|base[ds]?|basing|template|starting\s+point|start(?:ing)?|plan|planning|draft|set(?:ting)?\s+"
                    r"(?:(?:me|us|one|another|it|that|them)\s+)?up|set\s+it\s+up|build|prepare|raise|add(?:ing)?|make\s+me|make\s+an?|make\s+it\s+into|turn(?:ed)?\s+(?:(?:it|that|this)\s+)?into|another)\b",
                    re.I)
WEAK = re.compile(r"\b(?:like|same\s+as|identical(?:\s+to)?|similar\s+to|again|use|using|take|from|off|do|want|need)\b", re.I)
NOT_A_PRODUCT = re.compile(r"\b(?:compare|comparison|difference|differ\w*|versus|vs|against|replaced|withdrawn|retired|discontinued|"
                           r"where\s+(?:did|does|do|is|was)|come\s+from|source\s+of|who|why|issues?|problems?|wrong\s+with|flagged|"
                           r"concerns?|approve|verify|export|delete|duplicates?\s+of|already)\b", re.I)
QUESTION = re.compile(r"^\W*(?:(?:and|so|ok(?:ay)?|right|well)[\s,]+)*(?:what|which|how|is|are|was|were|does|do|did|has|have|any|who|where|"
                      r"why|when)\b", re.I)
CORRECTION = re.compile(r"\b(?:sorry|meant|mean|instead|rather|actually|wrong\s+one|not\s+that|no(?=\W)|nope|oops|should\s+(?:be|have\s+been)|"
                        r"switch|swap|change)\b", re.I)
NEEDS = re.compile(
    r"\bwhat(?:'s|\s+is|\s+are|\s+else|\s+other|\s+more)?\b[^?.!]{0,45}?\b(?:(?:do|would|will|should|must|does|can|did|are)\s+)?"
    r"(?:you|i|we|it|one|that|they)\b[^?.!]{0,25}?\b(?:need|needed|want|require|after|tell|give|provide|supply|owe|missing|fill|enter|know)\b|"
    r"\bwhat(?:'s|\s+is|\s+else\s+is)?\s+(?:still\s+)?(?:needed|required|missing|outstanding|left)\b|"
    r"\bwhat\s+(?:info\w*|details|fields|data|values|specs?)\b[^?.!]{0,40}\b(?:need\w*|want\w*|require\w*|after|for)\b|"
    r"\b(?:which|what)\s+(?:fields?|details|values|info\w*)\b[^?.!]{0,40}\b(?:blank|empty|mandatory|compulsory|required|must|skip|leave\s+out)\b|"
    r"\bwhat\s+(?:a|an|the|our)\s+[\w\s]{3,25}?\s+(?:needs?|requires?|must\s+have)\b|"
    r"\bwhat\b[^?.!]{0,20}\b(?:new\s+one|new\s+\w+(?:\s+\w+)?)\s+(?:would|will|does|should|needs?)\b[^?.!]{0,15}(?:need|take|require)?", re.I)
ADDING = re.compile(r"\b(?:new|add|adding|create|creating|set(?:ting)?\s+up|start(?:ing)?|make|making|raise|raising|plan|planning|put\s+in|"
                    r"introduc\w+)\b", re.I)
SUPPLIER_KEYS = ("supplier", "supplier_code", "item_no")


def supplier_rows(workspace, code):
    """Current confirmed supplier rows whose part, item number or supplier code is exactly this."""
    from .. import sources
    wanted, found = code.casefold(), []
    for document in sources.current(workspace).iterator(chunk_size=20):
        for row in document.rows:
            if any(str(row["values"].get(k, "")).casefold() == wanted for k in SUPPLIER_KEYS):
                found.append({"document": str(document.pk), "name": document.name, "sheet": document.sheet, "row": row["row"],
                              "page": row.get("page"), "values": row["values"], "text": row.get("text", ""),
                              "issues": row["issues"], "gap": 0.0,
                              "family": row.get("family") or sources.builtin_family(row, document.name)})
    return found


def named_row(workspace, text, family=""):
    """The one current supplier row a message names by its part or item number, or None (several different: None)."""
    from .. import sources
    for match in CODE.finditer(text):
        rows = [r for r in supplier_rows(workspace, match[0].rstrip("./-")) if not family or r["family"] in ("", family)]
        if rows:
            keys = {k for r in rows for k in r["values"]}
            return rows[0] if len(sources.distinct_values(rows, sorted(keys))) == 1 else None
    return _described_row(workspace, text, family)


def _described_row(workspace, text, family=""):
    """Session 28: "the supplier's 62 housing": one family named, one number, and exactly one current supplier row of that family
    recording that number. Anything less certain is not a choice."""
    from .. import sources
    numbers = re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?)(?![\w.-])", text)
    named = [k for k, w in q.lexicon(workspace).items() if re.search(
        r"\bsupplier(?:'s|s'|s)?\s+(?:\w+\s+){0,2}?\d+(?:\.\d+)?\s*(?:mm\s+)?(?:\w+\s+)?(?:" + "|".join(
            re.escape(n) for n in {w.label, w.plural, w.label.split()[-1], *w.names} if n) + r")\b", text, re.I)]
    if len(numbers) != 1 or len(named) != 1 or (family and named[0] != family):
        return None
    wanted = q.decimal(numbers[0])
    found = []
    for document in sources.current(workspace).iterator(chunk_size=20):
        for row in document.rows:
            kind = row.get("family") or sources.builtin_family(row, document.name)
            if kind == named[0] and any(q.decimal(str(v)) == wanted for v in row["values"].values() if q.decimal(str(v)) is not None):
                found.append({"document": str(document.pk), "name": document.name, "sheet": document.sheet, "row": row["row"],
                              "page": row.get("page"), "values": row["values"], "text": row.get("text", ""), "issues": row["issues"],
                              "gap": 0.0, "family": kind})
    return found[0] if len(found) == 1 else None


def roles(ctx, text):
    """{"products": [Item], "rows": [(token, rows)], "new": [(token, span)]} for the codes typed in a message."""
    from ..models import Item
    lexicons = q.lexicon(ctx.workspace)
    out = {"products": [], "rows": [], "new": []}
    for match in CODE.finditer(text):
        token = match[0].rstrip("./-")
        if re.search(r"\b(?:supplier|vendor|drawing|dwg)(?:'s)?\s+(?:stock\s+|product\s+)?(?:ref(?:erence)?|code|number|no\.?|is)?(?:'s|’s)?\s*(?:is\s+|to\s+|=|:)?\s*$",
                     text[:match.start()], re.I) and not supplier_rows(ctx.workspace, token):
            continue            # a value of the product ("supplier reference X", "drawing Y"), never a product or a new code
        numberish = re.fullmatch(r"\d+(?:\.\d+)?(?:mm|cm|in|s)?|[mM]?\d+(?:\.\d+)?[xX×].*|\d+(?:\.\d+)?[-/]\d+(?:\.\d+)?|"
                                 r"\d+(?:\.\d+)?-[a-z]+", token)
        if (numberish and not (token.isdigit() and len(token) >= 5)) or any(q.squash(token) in w.values for w in lexicons.values()):
            continue
        item = Item.objects.filter(workspace_id=ctx.workspace, material_id__iexact=token).first()
        if item is not None:
            if item not in out["products"]:
                out["products"].append(item)
            continue
        rows = supplier_rows(ctx.workspace, token)
        if rows:
            out["rows"].append((token, rows))
        elif re.search(r"[A-Za-z]", token) and (re.search(r"[-_./]", token) or len(token) >= 5) or (token.isdigit() and len(token) >= 5):
            out["new"].append((token, [match.start(), match.start() + len(token)]))
    return out


THE_NUMBER_ONE = re.compile(r"\b(?:use|take|go\s+(?:with|for)|start\s+(?:from|with)|from|off|want|need|add|get|bring\s+in)\b.{0,20}?\bthe\s+"
                            r"(?P<n>\d+(?:\.\d+)?)\s*(?:mm\s+)?(?:one|row|line|part)\b", re.I)


def shown_row_by_number(state, text):
    """The one supplier row listed in this conversation that records the number in "the 20 one", or None."""
    found = THE_NUMBER_ONE.search(text)
    if not state.sources:
        return None
    if found:
        wanted = q.decimal(found["n"])
        rows = [r for r in state.sources if any(q.decimal(str(v)) == wanted for v in r["values"].values() if q.decimal(str(v)) is not None)]
        if len(rows) == 1:
            return rows[0]
    # Session 29 (D-193): "set that up as GK-290025", "set up the flange one as HSG-62-F4" right after exactly one supplier row was
    # shown: that row. A described row must share the description's words with the row's values.
    from .objectives import CREATE_CUE
    starts = CREATE_CUE.search(text) or re.search(r"\bset\s+(?:that|it|this|them|those)\s+up\b|\b(?:add|use|take)\s+(?:that|it|theirs|this)\b",
                                                text, re.I)
    if len(state.sources) != 1 or not starts or "?" in text or state.planned or state.pending_create or state.draft:
        return None
    described = re.search(r"\bthe\s+((?:[\w-]+\s+){0,2}?[\w-]+)\s+one\b", text, re.I)
    if described:
        words = {w.casefold() for w in re.findall(r"[A-Za-z]{3,}", described[1])}
        values = " ".join(str(v) for v in state.sources[0]["values"].values()).casefold()
        return state.sources[0] if words and all(w in values for w in words) else None
    return state.sources[0] if re.search(r"\b(?:that|this|it|theirs|that\s+row|that\s+one|the\s+row)\b", text, re.I) else None


def _changes(text, family):
    from . import schema
    from .extract import RELATIVE_CHANGE
    spec = schema.for_family(family)
    if spec is None:
        return bool(RELATIVE_CHANGE.search(text))
    reading = schema.understand(text, spec)
    return bool(reading.claims or reading.relative)


def refine(ctx, conversation, message, state, u):
    """The local understanding, corrected by the roles of the codes the employee typed."""
    if u.intent in ("restricted", "action", "approval_workflow", "propose_term", "suitability", "restart", "batch") or state.draft:
        return u
    text = message.text
    found = roles(ctx, text)
    products, rows, new = found["products"], found["rows"], found["new"]
    claims = u.extraction["claims"]
    planning = state.planned is not None or state.pending_create is not None
    if not products and not rows and shown_row_by_number(state, text) is not None and (state.last or {}).get("intent") == "source":
        # Session 28: "use the 20 one but a pack of 25" right after supplier rows were listed: that row starts the product.
        return replace(u, intent="create", targets=[], source=True, reason="create from supplier row")
    asks_needs = bool(NEEDS.search(text))
    if not products and not rows and asks_needs and not planning:
        family = _family(ctx, text, u)
        if family:
            adding = ADDING.search(text) and (re.search(r"\b(?:i|we|i'm|i'd|we're|let'?s|me)\b", text, re.I) or _changes(text, family))
            general = re.search(r"\b(?:which|what)\s+(?:fields?|details|values|info\w*)\b[^?.!]{0,40}\b(?:can'?t|cannot|must|mandatory|"
                                r"compulsory|blank|empty)\b", text, re.I)
            return replace(u, intent="create" if adding and not general and not asks_only(text) else "fields", targets=[], reason="needs of a new product")
    if state.planned and not state.pending_create and not products and not rows and not new and state.reference and re.match(
            r"\W*(?:(?:no|nope|sorry|actually|oops|wait|not\s+that\s+one)[\s,.]+)+(?:i\s+meant\s+|make\s+it\s+|use\s+)?(?:the|that)\s+(?:[\w.]+\s+){1,4}one\b(?!s)", text, re.I):
        # "no, the 50 OD one" right after choosing from a list: another product of that list, never a size of the new product.
        from .interpretation import described
        fits = described(text, state.results or [])
        if len(fits) == 1 and any(r.get("material_id") == state.reference["material_id"] for r in state.results) and fits[0]["material_id"] != state.reference["material_id"]:
            return replace(u, intent="create", targets=[fits[0]], reason="reference changed")
    if state.planned and not state.pending_create and state.reference and not products and not rows and not asks_only(text) and re.search(
            r"\bsame\s+(?:sizes?|dimensions|measurements)\b", text, re.I) and re.search(r"\b(?:use|switch|swap|go\s+with|take|base)\b", text, re.I):
        # Session 27.1: "use the V75 compact with the same sizes instead": the product with those values and the present reference's sizes.
        words = q.lexicon(ctx.workspace).get(state.planned.get("family") or "")
        held = q.released_revisions(ctx.workspace).filter(item_id=state.reference["id"]).first() if words is not None and state.reference.get("id") else None
        said = [c for c in q.read(text, words).query.conditions if words.fields[c.field][1] == "choice"] if held is not None else []
        if said:
            sizes = [q.Condition(k, "in", (q.decimal(held.facts.get(k)),)) for k, f in words.fields.items() if f[1] in ("decimal", "integer") and q.decimal(held.facts.get(k)) is not None]
            fits = q.select(ctx.workspace, q.Query((words.key,), (*said, *sizes)))
            if len(fits) == 1:
                return replace(u, intent="create", targets=[{"id": str(fits[0].item_id), "material_id": fits[0].item.material_id, "family": words.key, "number": fits[0].number}],
                               reason="reference changed")
    position = BASE_POSITION.search(text) if state.results and not products and not rows and not asks_only(text) and not state.pending_create else None
    if position and not (state.sources and (state.last or {}).get("sources")):
        # "go off the first one, 5.5 thick, 56 outside": the position chooses; the sizes are the new product's.
        index = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4, "last": -1}[position["n"].lower()]
        if -1 <= index < len(state.results):
            return replace(u, intent="create", targets=[state.results[index]], reason="described reference")
    if u.intent == "choose_reference" and not products and not rows:
        # Several shown products fit part of the words; the whole description ("the widest of the 26 OD ones") may fit one.
        described = described_reference(ctx, text, state)
        if described is not None:
            return replace(u, intent="create" if len(described[1]) == 1 else u.intent, targets=described[1][:5],
                           reason="described reference" if len(described[1]) == 1 else u.reason)
    if not planning and not products and not rows and len(new) == 1 and not asks_only(text) and STRONG.search(text) and (re.search(
            r"\b(?:suppliers?|vendors?)\b", text, re.I) or (len(state.sources or []) == 1 and (state.last or {}).get("intent") == "source" and re.search(
                r"\b(?:it|that|this)\b", text, re.I))) and (claims.get("material_id") or {}).get("value") in (None, "", new[0][0]):
        # "there's a 36 tooth pulley on the supplier sheet - set it up as PLY-36-5-20": the row is described, the code is ours.
        token, span = new[0]
        return replace(u, intent="create", targets=[], source=True, reason="create from supplier row", extraction={
            **u.extraction, "claims": _store_code(message, _family(ctx, text, u) or (state.sources[0].get("family") if len(state.sources or []) == 1 else ""), {
                "value": token, "span": span}, claims)})
    if state.planned and not state.pending_create and not products and not rows and len(new) == 1 and len(text.split()) <= 6 \
            and not claims.get("material_id") and not asks_only(text) and (state.planned or {}).get("family"):
        # "do it, BRG-25-R-C3": the code of the product being planned, however it is introduced.
        token, span = new[0]
        return replace(u, intent="create", targets=[], reason="product code given", extraction={
            **u.extraction, "claims": _store_code(message, state.planned["family"], {"value": token, "span": span}, claims)})
    if not products and not rows and not planning and not QUESTION.match(text) and (NEW_ONE.search(text) or re.search(r"\bnew\s+one\b", text, re.I)) and not (
            FROM_SCREEN.search(text) and (state.focus or len(state.results) == 1)):
        family = _family_in_view(ctx, text, state)
        if family and not (claims.get("family") or {}).get("value"):
            return replace(u, intent="create", reason="family in view")
    if not products and not rows and not asks_only(text) and not re.search(r"\b(?:any|others?|anything|something|more)\b.{0,20}\blike\b", text, re.I) and FROM_SCREEN.search(text) and not NOT_A_PRODUCT.search(text) and not state.sources:
        # "use it as the starting point", "make a copy with C3", "copy that but 6 holes": the one product on screen.
        named = [r for r in (state.last or {}).get("subjects") or [] if r.get("id")]
        on_screen = state.focus or (state.results[0] if len(state.results) == 1 else None) or (named[0] if len(named) == 1 else None)
        if on_screen and on_screen.get("id") and on_screen.get("material_id") != (state.reference or {}).get("material_id") and not state.pending_create:
            described = described_reference(ctx, text, state)
            if described is None:
                return replace(u, intent="create", targets=[on_screen], reason="described reference")
    if NOT_A_PRODUCT.search(text) or (not products and not rows):
        return u
    question = asks_only(text)
    coded = (claims.get("material_id") or {}).get("value", "")
    own = None
    if len(new) == 1 and (products or rows) and not question:
        token, span = new[0]
        if not coded or coded.casefold() != token.casefold():
            try:
                validate_cell("material_id", token)
                own = {"value": token, "span": span}
            except ValueError:
                own = None
    strong, weak = STRONG.search(text), WEAK.search(text)
    return _with_product(ctx, message, state, u, text, products, rows, new, claims, planning, question, coded, own, strong, weak)


def _with_product(ctx, message, state, u, text, products, rows, new, claims, planning, question, coded, own, strong, weak):
    if len(products) == 1:
        item = products[0]
        current = (state.reference or {}).get("material_id", "")
        # Session 28: "BLT-M12X060-PL but 5 shorter", "BRG-17-M with the width up by 0.5", "X in A2 instead": the code first and a
        # change after it is a changed copy of that product, also without "new" or "like".
        shorthand = re.match(rf"\W*{re.escape(item.material_id)}\W+(?:but|except|only|just|with|again|knock|take|make|add|cut|drop|trim|shave|"
                             r"bump|go|change|swap|put)\b", text, re.I) or (
            re.match(rf"\W*{re.escape(item.material_id)}\b", text, re.I) and re.search(r"\binstead\b", text, re.I))
        wanted = not question and (strong or own or ((weak or shorthand) and _changes(text, item.family)) or (coded and coded != item.material_id))
        if planning and item.material_id != current and not question and (CORRECTION.search(text) or wanted):
            wanted = True
        elif planning and not own:
            wanted = wanted and item.material_id != current
        if wanted:
            if own:
                claims = _store_code(message, item.family, own, claims)
            claims = _place_size(ctx, message, item.family, claims)
            _place_number_choice(ctx, message, item.family)
            if item.family in q.BUILT_IN and not any(k in claims for k in ("grade", "classification")):
                # "the same as X except PU93 and 46 OD": the grade named as the change.
                # Session 29 (D-190): "copy X, 0.5 wider, HN85" names the grade without "in" or "make"; a changed copy reads it the same
                # way. Before, the grade was dropped while the reply said the reference's grade was copied.
                placed = _placed(ctx, message, item.family, replace(u, extraction={**u.extraction, "claims": claims}), "create",
                                 fields=("grade",))
                claims = placed.extraction["claims"] if placed is not None else claims
            target = {"id": str(item.pk), "material_id": item.material_id, "family": item.family}
            return replace(u, intent="create", targets=[target], extraction={**u.extraction, "claims": claims},
                           reason="reference changed" if planning else "described reference")
    if rows and not products and not question and (strong or own or coded or weak):
        family = next((r["family"] for _t, found_rows in rows for r in found_rows if r["family"]), "")
        if own:
            claims = _store_code(message, family, own, claims)
        if (claims.get("material_id") or {}).get("value") or strong or planning:
            return replace(u, intent="create", targets=[], extraction={**u.extraction, "claims": claims}, source=True,
                           reason="create from supplier row")
    return u


BASE_POSITION = re.compile(r"\b(?:go(?:ing)?|work(?:ing)?|bas(?:e|ed|ing)|start(?:ing)?|copy|build|model)\b.{0,25}?\b(?:off|from|on|with|copy)?\s*(?:the\s+)(?P<n>first|second|third|fourth|fifth|last)"
                           r"(?:\s+(?:one|product|result|seal|gasket))?(?=\s*(?:,|;|$|\.|but\b|and\b|with\b|at\b))", re.I)
FROM_SCREEN = re.compile(r"\b(?:copy|clone|duplicate|replicate)\b(?:\s+(?:it|that|this|of\s+(?:it|that|this)|with|but|in|as|for)\b|\W*$)|\b(?:make|do|create|want|need)\s+(?:me\s+)?a\s+copy\b|"
                         r"\b(?:use|take|base|start|work)\b.{0,20}\b(?:it|that|this|that\s+one|this\s+one)\b|\blike\s+(?:it|that|this|that\s+one|this\s+one)\b|"
                         r"\b(?:it|that|this|that\s+one|this\s+one)\b.{0,15}\b(?:starting\s+point|base|template|reference)\b|\bsame\s+(?:thing|again|one|product|\w+)\s+(?:again\s+)?but\b|"
                         r"\b(?:new|another)\s+(?:one|\w+)\s+(?:off|from|on|like)\s+(?:it|that|this)\b|"
                         r"\b(?:need|want|like|do|make)\s+(?:me\s+)?(?:it|that|this|that\s+one|this\s+one)\s+(?:with|but|in|only|just)\b|"
                         # Session 27: "do me the same but 110 long", "knock us up one like it in brass": making, not looking.
                         r"\b(?:do|make|set|knock|run|build|create|raise|add|put)\s+(?:(?:me|us)\s+)?(?:up\s+)?(?:(?:me|us)\s+)?(?:the\s+same|one|another)\b", re.I)


def _family_in_view(ctx, text, state):
    """The family of a "new one" the employee didn't name: every product on screen is of that family and its own fields explain
    the values given ("right, new one, 40 teeth, 5 pitch" under a list of pulleys)."""
    shown = {r.get("family") for r in state.results} - {None, ""}
    if len(shown) != 1:
        return ""
    family = next(iter(shown))
    words = q.lexicon(ctx.workspace).get(family)
    return family if words is not None else ""


def _store_code(message, family, code, claims):
    """Record the new product's code with its exact span, as for a code the model points at (interpretation.py)."""
    from . import interpretation
    previous = (message.data or {}).get("interpreted") or {}
    interpretation.store(message, family, previous.get("ops") or [], code, by="datadesk")
    kept = {k: c for k, c in claims.items() if k != "material_id" and c.get("value") != code["value"]}
    return {**kept, "material_id": {"id": "material_id", **code, "interpreted": True}}


def _family(ctx, text, u):
    """The one family the message names, by the business's own names (a misspelt name is repaired)."""
    lexicons = q.lexicon(ctx.workspace)
    claimed = (u.extraction["claims"].get("family") or {}).get("value")
    if claimed in lexicons:
        return claimed
    named = [k for k, w in lexicons.items() if q.read(text, w).family_named]
    if len(named) > 1:          # "bearing housing" also contains "bearing": the longest name said wins
        named.sort(key=lambda k: -max(len(n) for n in lexicons[k].names if n in q.normalise(text)) if any(
            n in q.normalise(text) for n in lexicons[k].names) else 0)
    return named[0] if named else ""


# ------------------------------------------------------------------------------------------------ described references
PHRASE = re.compile(r"\b(?:the|that|our)\s+", re.I)
BEFORE = re.compile(r"\b(?:from|off|on|like|copy(?:ing)?|clone|cloning|duplicate|replicate|using|use|take|with|as|of|to|based\s+on|match(?:ing)?)"
                    r"\s*$", re.I)
CUT = re.compile(r"\s*(?:[,;:!?]|\s-\s|\b(?:but|except|only|with|at|and|as|in|for|please|then|having|make|making|code[d]?|call(?:ed)?|"
                 r"change|changing|to|where)\b)", re.I)


def described_reference(ctx, text, state):
    """(phrase, [cards], tie) for a reference described in words, resolved by the catalogue query; None when no description is
    fully understood. The active search is the first place to look, then the whole catalogue when nothing is shown."""
    from . import answers
    for start in PHRASE.finditer(text):
        if not BEFORE.search(text[:start.start()]):
            continue
        rest = text[start.end():]
        ends = [m.start() for m in CUT.finditer(rest)] + [len(rest.rstrip(" .?!"))]
        one = re.search(r"\bones?\b(?!\s+(?:with|that|in|for)\b)", rest, re.I)
        if one and not CUT.search(rest[:one.start()]):
            ends = [one.end()]
        elif one:
            ends = [e for e in ends if e <= one.end()] + [one.end()]
        for end in sorted({e for e in ends if e > 0}, reverse=True):
            phrase = rest[:end].strip(" .,")
            found = answers.interpret(ctx, phrase, state)
            if found is None:
                continue
            _reading, lexicons, query, _kept, _repaired, items = found
            if items or not (query.conditions or query.extreme) or query.ask or query.count:
                continue
            if not _reading.query.conditions and not _reading.query.extreme:
                continue
            shown = [r["id"] for r in state.results if r.get("id") and r.get("family") in query.families]
            remembered = q.from_legacy(state.criteria, state.configured_search, lexicons)
            # With a search on screen that can't be restated exactly, the list itself is the pool, never the whole catalogue.
            pool = shown if shown and remembered is None and not _reading.family_named else None
            revisions = q.select(ctx.workspace, query, only=pool)
            tie = ""
            if query.extreme and revisions:
                key, sign, word = query.extreme
                values = [(q.decimal(r.facts.get(key)), r) for r in revisions if q.decimal(r.facts.get(key)) is not None]
                best = (max if sign > 0 else min)(v for v, _r in values) if values else None
                revisions = [r for v, r in values if v == best]
                label = lexicons[query.families[0]].label_of(key)
                tie = f"{answers.SUPERLATIVE_OF.get(word, word)} {label} ({q.plain(best)}{' mm' if key.endswith('_mm') else ''})" if best is not None else ""
            if revisions:
                return phrase, [q.card(r) for r in revisions], tie
    return None


# ------------------------------------------------------------------------------------------------ questions and small turns
ASKS_ONLY = re.compile(r"^\W*(?:(?:and|so|ok(?:ay)?|right|well|but|hmm+|um|hey|hi|sorry|actually|btw|also|wait|hang\s+on|quick\s+(?:one|question)|while\s+(?:i|we|you)'?(?:m|re)(?:\s+(?:here|at\s+it))?|by\s+the\s+way|one\s+more(?:\s+thing)?)[\s,.-]+)*"
                       r"(?:what(?:'?s|'?re|\s+(?!about\b|if\b))|which\b|how(?:'?s)?\s+(?!about\b)|why\b|where(?:'?s)?\b|who(?:'?s)?\b|when\b|is\b|are\b|was\b|were\b|"
                       r"any(?:thing)?\b.*\?|does\b|did\b|has\b|isn'?t\b|aren'?t\b|doesn'?t\b|don'?t\s+(?:we|you|i|they)\b|(?:do|have)\s+(?:we|you|i|they|those|these|any|our|washers|"
                       r"\w+s)\b)", re.I)
DISPOSE = re.compile(r"^\W*(?:(?:please|can\s+you|could\s+you|just|ok(?:ay)?|right)[\s,]+)*(?:bin|delete|remove|get\s+rid\s+of|scrap|ditch|drop|wipe|erase|take\s+(?:off|out)|kill\s+off)\b", re.I)
DIRECT_EDIT = re.compile(r"\b(?:change|update|edit|set|make|put|fix|correct)\b.*\b(?:in\s+the\s+(?:system|catalogue|database|records?)|directly|straight\s+away|right\s+now|"
                         r"(?:without|don'?t\s+(?:bother|need|want)(?:\s+with)?|no\s+need\s+for|skip)\s+(?:an?\s+|the\s+)?(?:draft|revision|approval|review))\b", re.I)
REQUEST_INSIDE = re.compile(r"(?<!what )(?<!which )(?<!how )(?<!much )(?<!else )\b(?:can|could|would|will)\s+you\b|\bplease\s+(?:make|set|change|use|add|create|start|plan)\b|(?:[.;?!]|\s-)\s*(?:please\s+|then\s+|and\s+)?"
                            r"(?:make|set|change|use|add|create|start|plan|base|copy|clone|call|name|code|put|drop|take|go\s+with)\b|"
                            r"\b(?:and|then)\s+(?:make|set|change|use|create|start|plan|base|copy|clone|call|put)\b", re.I)


def asks_only(text):
    """Session 26 (S26-05): the message is a question and contains no instruction. A question is answered; it never starts,
    changes or selects a product ("does M16 change the pitch?", "how are washers usually coded?")."""
    if REQUEST_INSIDE.search(text):
        return False
    # "and the housing that would take it?": a question by its mark, unless it proposes a change ("45 long?", "could it be C3?").
    marked = text.rstrip().endswith("?") and not STRONG.search(text) and not re.search(
        r"\d|\b(?:can|could|would|should|shall|may|how\s+about|what\s+about|what\s+if|make|set|use|change|copy|instead)\b", text, re.I)
    # Session 27.1: "customer has an old ROD-3116, do we still make it?": the situation first, then the question.
    last = re.split(r"[,;.]\s+|\s+-\s+", text.strip())[-1]
    return bool(ASKS_ONLY.match(text)) or marked or (last != text.strip() and last.endswith("?") and bool(
        ASKS_ONLY.match(last)) and not (STRONG.search(text[:-len(last)]) or WEAK.search(text[:-len(last)]) or NEW_ONE.search(text[:-len(last)])
                                        or re.search(r"\b(?:new|plan|add|start|set\s+up)\b", text[:-len(last)], re.I)))


CLOSING = re.compile(r"^\W*(?:(?:ok(?:ay)?|right|great|perfect|cool|good|thanks|cheers|ta|lovely|brilliant|sweet|all\s+good)[\s,.!]+)*(?:that'?s\s+me(?:\s+done)?|that'?ll\s+do|"
                     r"that\s+will\s+do|i'?m\s+(?:done|off|finished)|all\s+done|done\s+for|nothing\s+else|leave\s+(?:that|it|this)(?:\s+(?:for\s+now|there|at\s+that))?|all\s+good|signing\s+off|catch\s+you|see\s+(?:you|ya)|bye|talk\s+later|"
                     r"have\s+a\s+good)\b[^?]*$|^\W*(?:(?:ok(?:ay)?|right|great|perfect|cool|good|lovely)[\s,.!]+)*(?:thanks|thank\s+you|cheers|ta)(?:\s+(?:for\s+(?:that|this|"
                     r"your\s+help|the\s+help)|a\s+lot|heaps|so\s+much|again|mate))*[\s,.!]*(?:all\s+good)?\W*$", re.I)
SAVED = re.compile(r"\b(?:did|have|has|is|was|are)\b.{0,15}?\b(?:you|it|that|this|they|those)\b.{0,15}?\b(?:save|saved|stored?|create|created|recorded|gone\s+(?:in|through)|"
                   r"in\s+the\s+(?:system|catalogue|database)|live)\b", re.I)
GRADE_BACK = re.compile(r"\b(?:go\s+back\s+to|back\s+to|revert\s+to|restore|use|keep)\s+the\s+(?:reference|original|old|first)(?:'s|s)?\s+(?:(?:material\s+)?grade|material|compound|"
                        r"classification|type)\b", re.I)
RECAP = re.compile(r"\b(?:recap|read\s+(?:it|that|this|everything)(?:\s+all)?\s+back|(?:show|give|tell)\s+me\s+(?:the\s+(?:whole\s+)?lot|everything|all\s+of\s+it)\b(?!\s+\w)|go\s+over\s+(?:it|that|this)\s+(?:again|once)|summar(?:y|ise|ize)|run\s+(?:me\s+)?through|remind\s+me)\b|\bwhat\b.{0,12}\b(?:have\s+(?:we|you|i)|(?:we|you|i)'?ve|do\s+(?:we|you)\s+have|we|you)\b.{0,20}"
                   r"\b(?:so\s+far|up\s+to\s+now|prepared|planned|put\s+together|got\s+down|down\s+for\s+(?:it|that|this)|noted|set\s+up)\b|\bwhere\s+(?:are\s+we|have\s+we\s+got\s+to|did\s+we\s+get\s+to)\b|"
                   r"\bshow\s+me\s+(?:what|the\s+plan|where)\b.{0,30}\b(?:prepared|planned|so\s+far|got|plan|up\s+to|going\s+in|goes\s+in)\b", re.I)
SIGN_OFF = re.compile(r"\bwho(?:'?s)?\b.{0,30}\b(?:sign\w*|approv\w+|check\w*|review\w*|authoris\w+)\b|\b(?:why|can|could|may|should|am)\b.{0,20}\b(?:i|we)\b.{0,15}\b(?:approve|"
                      r"sign\s+(?:it|this|that|them)?\s*off|authorise|release)\b", re.I)
LIKE_THIS = re.compile(r"\b(?:same|identical|similar)\s+(?:as|to)\s+(?:anything|something|any\s+other|one)\b|\b(?:anything|something|one|any)\b.{0,20}\b(?:similar|like\s+(?:this|it|that)|the\s+same)\b.{0,25}(?:already|in\s+(?:there|the\s+system|our)|exist|\?)|"
                       r"\bis\s+(?:this|it|that)\s+(?:already|a\s+duplicate)\b", re.I)
PRICE_RANK = re.compile(r"\b(?:cheap(?:est|er)?|dear(?:est|er)|most\s+expensive|least\s+expensive|pric(?:i|e)est|costliest)\b", re.I)
BARE_NUMBER = re.compile(r"^\W*(?:(?:no|nah|nope|actually|sorry|wait|ok(?:ay)?|hmm+|oops)[\s,.]+)*(?:(?:make|change|put)\s+(?:it|that|this)(?:\s+to)?|call\s+it|go(?:\s+with|\s+for)?|say|"
                         r"let'?s\s+(?:say|go(?:\s+with|\s+for)?)|should\s+be|it'?s|try|i\s+meant|meant)?\s*(?P<n>\d+(?:\.\d+)?)\s*(?:mm|mil)?\s*(?:instead|then|please|sorry|actually)?\W*$",
                         re.I)


WHO_SEES = re.compile(r"\b(?:boss|owner|manager|reviewer|sales|others?)\b.{0,25}\bsee\b.{0,25}\b(?:i|we)\s+(?:can'?t|cannot|don'?t)\b|\b(?:can'?t|cannot)\s+(?:i|we)\s+see\b.{0,30}\b(?:boss|owner|manager)\b", re.I)
HOW_VERIFY = re.compile(r"\bhow\b.{0,20}\b(?:i|we|you|to|one)\b.{0,15}\bverif(?:y|ied|ying)\b", re.I)
ONE_OF_THOSE = re.compile(r"\b(?:use|base|start|copy|take|go\s+with)\b.{0,20}\b(?:one|any)\s+of\s+(?:those|these|them)\b", re.I)


def _given_fields(ctx, conversation, message, state):
    """Every field the employee has given or changed for the product in progress."""
    from . import schema
    from .engine import _plan_messages
    from .interpretation import ops_for
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    view = schema.for_family(family) if family else None
    start = (state.planned or {}).get("start") or ((state.pending_create.source or {}).get("plan_start") if state.pending_create else None)
    found = set()
    for earlier in _plan_messages(conversation, message, start) if view is not None else ():
        reading = schema.understand(earlier.text, view, ops_for(earlier, view, ctx.workspace))
        found |= {*reading.claims, *(r["field"] for r in reading.relative if r["field"])}
    return found


def _number_choice(ctx, message, number, family):
    """(field, value) when the number is exactly one allowed value of exactly one choice field and no size records it."""
    words = q.lexicon(ctx.workspace).get(family)
    if words is None or re.search(r"\b(?:mm|mil)\b", message.text, re.I):
        return None
    owners = [(k, v) for k, (_l, type_, _u, _a) in words.fields.items() if type_ == "choice" for v in words.recorded.get(k, ()) if v == number]
    reader = q._Reader("", words)
    return owners[0] if len(owners) == 1 and not reader.recorded_in([q.decimal(number)]) else None


def _place_number_choice(ctx, message, family):
    """"I need BLT-1 but 10.9 instead": a number that is exactly one allowed value of one choice field, when the schema rules read none."""
    from . import interpretation, schema
    if family in q.BUILT_IN:
        return
    view = schema.for_family(family)
    reading = schema.understand(message.text, view, interpretation.ops_for(message, view))
    for match in re.finditer(r"(?<![\w./-])\d+(?:\.\d+)?(?![\w/-]|\.\d|\s*(?:mm|mil|x)\b)", message.text):
        chosen = _number_choice(ctx, message, match[0], family)
        if chosen and chosen[0] not in reading.claims and not schema.excluded_at(message.text, match.start()) and not any(
                _in(match.span(), span) for span in reading.used):
            previous = (message.data or {}).get("interpreted") or {}
            interpretation.store(message, family, [*(previous.get("ops") or []), {"field": chosen[0], "kind": "set", "value": chosen[1], "raw": match[0],
                                                                                 "span": list(match.span())}], previous.get("code"), by="datadesk")
            return


def _in(inner, outer):
    return inner[0] < outer[1] and outer[0] < inner[1]


def _last_number_field(ctx, conversation, message, state, family):
    """The one numeric field the employee's latest product message (or DataDesk's last question) was about, or ""."""
    from . import schema
    from .engine import _plan_messages
    from .interpretation import ops_for
    view = schema.for_family(family)
    focus = (state.last or {}).get("field_focus")
    if view is None:
        return ""
    if focus and view.field(focus) is not None and view.field(focus).type in ("decimal", "integer"):
        return focus
    start = (state.planned or {}).get("start") or ((state.pending_create.source or {}).get("plan_start") if state.pending_create else None)
    for earlier in reversed([m for m in _plan_messages(conversation, message, start) if m.pk != message.pk]):
        reading = schema.understand(earlier.text, view, ops_for(earlier, view, ctx.workspace))
        fields = {k for k in reading.claims if view.field(k) is not None and view.field(k).type in ("decimal", "integer")} | {
            r["field"] for r in reading.relative if r["field"] and not r.get("rest")}
        if fields:
            return next(iter(fields)) if len(fields) == 1 else ""
    return ""


def converse(ctx, conversation, message, state, u, led=False):
    """(understanding, Result or None) for the short turns around the work: closing, "did you save it?", a recap, who signs
    off, "anything like this already?", a bare corrected number, a question about the product just shown."""
    from .engine import ISSUE_QUESTION, Result, lookup
    text = message.text.strip()
    working = bool(state.planned or state.pending_create)
    in_plan = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    if PRAISE.match(text) or CLOSING.match(text):
        return replace(u, intent="casual", targets=[], reason="closing remark"), None
    if (working or state.draft) and SAVED.search(text) and asks_only(text):
        return u, Result("status", saved_text(conversation, state), {"aside": True, "local_only": True})
    from .intent import MISSING
    if state.planned and not state.pending_create and in_plan in q.BUILT_IN and GRADE_BACK.search(text) and not asks_only(text):
        return replace(u, intent="create", targets=[], reason="relative change"), None       # withdraws the grade or type given earlier
    if working and state.reference and re.search(r"\bdid\s+you\s+(?:change|alter|touch)\b|\bwhat(?:'ve|\s+have|\s+did)\s+(?:i|we|you)\s+changed?\b|\bdifferent\b.{0,30}\b(?:original|reference|first\s+one|old\s+one|" + re.escape(
            state.reference.get("material_id") or "-") + r")\b|\bdiffers?\s+from\b", text, re.I) and asks_only(text):
        plan = plan_overview(ctx, conversation, message, state)
        if plan is not None:
            was = [f"{n} {t} (it has {plan['was'][k]})" for k, n, t, _o in plan["values"] if k in plan["was"]]
            same = [n for k, n, _t, o in plan["values"] if o == "reference"]
            open_ = [n for k, n in plan["needed"] if k not in ("material_id",)]
            parts = [f"Compared with {state.reference['material_id']}: " + (", ".join(was) if was else "nothing is different yet") + "."]
            parts += [f"The same: {', '.join(same)}."] if same else []
            parts += [f"Not decided yet: {', '.join(open_)}."] if open_ else []
            return u, Result("changes", " ".join(parts), {"aside": True, "local_only": True})
    if state.pending_create and THEIRS.search(text) and not asks_only(text) and not roles(ctx, text)["new"]:
        back = supplier_value_back(ctx, conversation, state, text)
        if back is not None:
            return u, back
    offered = [s for s in (state.last or {}).get("suggestions") or [] if re.fullmatch(r"(?=\S*\d)[\w./-]+", str(s))]
    if not offered and YES.match(text):
        before = conversation.messages.filter(author="assistant", pk__lt=message.pk).order_by("-pk").first()
        meant = re.search(r"[Dd]id you mean (?=\S*\d)([\w./-]*\w)", before.text if before else "")
        offered = [meant[1]] if meant else []
    if len(offered) == 1 and YES.match(text) and not working:
        found, _missing = _find_products(ctx, [{"material_id": offered[0]}])
        if found:
            return u, lookup(ctx, conversation, message, state, replace(u, intent="lookup", targets=found[:1]))
    from .intent import NEXT_CODE
    if led and NEXT_CODE.search(text) and asks_only(text) and not working:
        from .engine import conventions
        told = conventions(ctx, conversation, message, state, u)
        if "next unused" not in (told.text or ""):
            from .. import learning
            known = [k for k in q.lexicon(ctx.workspace) if learning.next_code(ctx.workspace, k)]
            if len(known) == 1:
                told = conventions(ctx, conversation, message, state, replace(u, extraction={**u.extraction, "claims": {
                    **u.extraction["claims"], "family": {"id": "family", "value": known[0], "span": [0, 0]}}}))
        if "next unused" in (told.text or ""):
            return u, told              # Session 27.1: DataDesk knows the next free code; the model only knew the pattern
    if re.search(r"\bhow\b.{0,15}\b(?:know|sure|certain|trust)\b.*\b(?:right|correct|true|trust|rely|accurate)\b|\bhow\s+(?:sure|certain)\b", text, re.I) and not working:
        told = approved_by(ctx, state, u)
        if told is not None and "was approved by" in told.text:
            told.text += " Before that, each value was checked against its source; the product page shows the source of every value. If you doubt one, record a data issue there."
            return u, told
    if state.pending_create and re.match(r"^\W*(?:(?:oops|sorry|no|actually|wait|hang\s+on)[\s,.]+)*(?:(?:that|it|the\s+code)\s+(?:should|was\s+meant\s+to|needs\s+to)\s+(?:be|have\s+been)|i\s+meant|"
                                           r"make\s+(?:that|it))\s+(?=\S*\d)(?=\S*[A-Za-z])\S+\W*$", text, re.I):
        found = roles(ctx, text)
        if len(found["new"]) == 1 and not found["products"] and not found["rows"]:
            # Session 27.1: "sorry, that should be RS-172002" right after a code: the corrected code, not another question.
            token, span = found["new"][0]
            return replace(u, intent="create", targets=[], reason="product code given", extraction={**u.extraction, "claims": _store_code(
                message, state.pending_create.family, {"value": token, "span": span}, u.extraction["claims"])}), None
    if WHO_APPROVED.search(text):
        told = approved_by(ctx, state, u)
        if told is not None:
            return u, told
    if re.search(r"\bhow\b.{0,20}\b(?:report|flag|log|raise)\b", text, re.I) and not working:
        from .agent import WORKFLOW
        return u, Result("knowledge", WORKFLOW["data_issues"], {"aside": True, "local_only": True})
    if re.match(r"^\W*(?:please\s+)?(?:remove|drop|clear|take\s+off|lose|reset)\s+(?:the\s+|all\s+)?(?:[\w.-]+\s+){0,3}filters?\W*$", text, re.I) and not (
            state.criteria or state.configured_search):
        return u, Result("clarify", "There's no filter in this conversation. Filters you set on the Catalogue page are changed there. What should I look for?",
                         {"aside": True, "local_only": True})
    if re.match(r"^\W*(?:and\s+)?when(?:\s+was\s+(?:that|it))?\W*$", text, re.I):
        told = approved_by(ctx, state, u)
        before = conversation.messages.filter(author="assistant", pk__lt=message.pk).order_by("-pk").first()
        if told is not None and before is not None and "was approved by" in before.text:
            return u, told
    if state.planned and in_plan not in q.BUILT_IN and re.search(r"\bwhy\b.*\b(?:empty|blank|missing|gone|not\s+(?:there|copied|filled))\b", text, re.I):
        from .engine import provenance
        told = provenance(ctx, conversation, message, state, u)
        if "isn't copied" in told.text:
            return u, told
    if re.search(r"\bwhy\b.*\b(?:carry|carries|carried|cop(?:y|ied|ies)|come|comes|kept|keep|bring|brought|follow)\b", text, re.I) and not working:
        told = why_not_copied(ctx, text)
        if told is not None:
            return u, told
    if CUSTOMER_SEES.search(text) and (asks_only(text) or text.rstrip().endswith("?")):
        shown = customer_view(ctx, conversation, message, state, u)
        if shown is not None:
            return u, shown
    if (state.pending_create or state.draft or state.planned) and SECOND_JOB.search(text) and not asks_only(text):
        other = next((w for k, w in q.lexicon(ctx.workspace).items() if k != in_plan and any(re.search(rf"\b{re.escape(n)}\b", text, re.I) for n in (w.label, *w.names))), None)
        if other is not None:
            # Session 27.1: "start a pulley as well": its own conversation, so neither product's details mix with the other's.
            return u, Result("switch_task", f"I can start the new {other.label} in a separate conversation and keep your current work here.",
                             {"switch_request": message.pk, "aside": True, "local_only": True})
    if working and RECAP.search(text) and not MISSING.search(text) and not re.search(r"\b(?:gaps?|missing|unsure|left)\b", text, re.I):
        found = recap(ctx, conversation, message, state)
        if found is not None:
            return u, found
    if working and re.search(r"\b(?:anything|something|what)\s+else\s+(?:\w+\s+)?chang", text, re.I):
        effect = _effect_question(ctx, state, text, _just_changed(ctx, conversation, message, state))
        if effect is not None:
            return u, effect
    if working and MISSING.search(text):
        return replace(u, intent="missing", targets=[], reason="missing-information question"), None
    if VERIFYING.search(text) and not asks_only(text) and re.match(r"\W*(?:(?:please|can\s+you|could\s+you|just)\s+)*(?:tick|check|mark|sign|clear)\b", text, re.I):
        return u, Result("action", "I can't verify or approve values for you. Verifying is your own check: open the product, compare each technical value with "
                                   "its source and tick Verify beside that value. Someone else then approves the revision.", {"local_only": True})
    from .engine import _resolve as _find
    gone = DISPOSE.search(text) if not working and not state.draft and not asks_only(text) else None
    named = _find(ctx, u.targets)[0] if gone and u.targets else []
    if len(named) == 1:
        # Session 27: "bin PLY-24-5-15, nobody buys it": products are withdrawn by a person and a second person, never deleted here.
        return u, Result("action", f"I can't remove {named[0]['material_id']}, and products are never deleted: they are withdrawn. Open its product page, choose "
                                   "“Request withdrawal” and give a reason; someone else with approval permission decides. Its history stays, and it is no longer offered.",
                         {"local_only": True, "focus": named[0]})
    direct = DIRECT_EDIT.search(text) if not working and not state.draft and not asks_only(text) else None
    named = _find(ctx, u.targets)[0] if direct and u.targets else []
    if len(named) == 1:
        return u, Result("action", f"I can't change {named[0]['material_id']} directly. An approved product only changes through a new revision: open its product page, "
                                   "choose “Change this product”, and the change is verified and approved by someone else. If you want a different product instead, say "
                                   f"“New one based on {named[0]['material_id']}” and what should differ.", {"local_only": True, "focus": named[0]})
    if SIGN_OFF.search(text) and not u.targets:
        return replace(u, intent="approval_workflow", reason="who approves"), None
    if working and re.search(r"\b(?:clash\w*|conflict\w*|overlap\w*|duplicat\w*)\b", text, re.I) and re.match(
            r"\W*(?:(?:and|so|ok(?:ay)?)[\s,]+)*(?:would|will|does|do|is|could|can|any)\b", text, re.I) and re.search(r"\b(?:we|have|existing|already|catalogue|system|other)\b|'ve", text, re.I) and re.search(
            r"\b(?:that|this|it|anything|something|existing|already)\b", text, re.I):
        return replace(u, intent="duplicates", targets=[], reason="duplicate check"), None
    if working and re.search(r"\b(?:what|how\s+much)\b.{0,20}\b(?:that|it|this)\b.{0,12}\b(?:come\s+(?:to|out\s+at)|work\s+out|end\s+up|make\s+(?:it|the))\b|\bwhat\s+does\s+(?:that|it)\s+make\b", text, re.I):
        found = recap(ctx, conversation, message, state)
        if found is not None:
            return u, found
    skipped = re.search(r"\bwhy\b.{0,30}\b(?:copy|copied|copying|take|taken|carry|carried|include|included|fill|filled|use|used)\b", text, re.I) if working and in_plan else None
    if skipped:
        words = q.lexicon(ctx.workspace).get(in_plan)
        asked = [k for k in q.read(text, words).query.ask] if words is not None else []
        changed = {c for c in _given_fields(ctx, conversation, message, state)}
        if len(asked) == 1:
            from .. import families
            label = words.label_of(asked[0])
            causes = [c for c in changed if c in words.fields and in_plan not in q.BUILT_IN and asked[0] in families.dependents(in_plan, {c})]
            if causes:
                return u, Result("fields", f"The {label} depends on the {words.label_of(causes[0])}, and you changed that, so the reference's {label} may no longer be "
                                           f"right. Give the new {label} from its drawing or data sheet.", {"aside": True, "local_only": True})
            if in_plan in q.BUILT_IN and asked[0] not in ("grade", "classification"):
                return u, Result("fields", f"For seals and gaskets I copy only the classification and grade from a reference; sizes such as the {label} are yours to give. "
                                           f"Say “keep the {label} as it was” to use the reference's value.", {"aside": True, "local_only": True})
    if WHO_SEES.search(text) and not u.targets:
        return u, Result("about", "Costs, supplier prices and other restricted details are shown only to people the owner gave that permission, on the product page. I don't "
                                  "show or use them here. What each role may do is set by the owner under Business setup.", {"aside": True, "local_only": True})
    if HOW_VERIFY.search(text) and not u.targets:
        return u, Result("about", "Open the product, compare each technical value with its source (the drawing, the supplier document or the part), correct what is wrong, "
                                  "then tick Verify beside each value and save. After that you can submit it for review; someone else approves it.",
                         {"aside": True, "local_only": True})
    if not working and not state.draft and len(state.results) > 1 and ONE_OF_THOSE.search(text) and not asks_only(text) and not u.targets:
        from .engine import choose_reference
        return u, choose_reference(ctx, conversation, message, state, replace(u, targets=state.results[:5]))
    if working and LIKE_THIS.search(text):
        return replace(u, intent="duplicates", targets=[], reason="duplicate check"), None
    if PRICE_RANK.search(text) and len(text.split()) <= 8 and not u.targets:
        return replace(u, intent="restricted", reason="asked for cost or price"), None
    subjects = [s for s in (state.last or {}).get("subjects") or [] if s.get("id")]
    if not working and not state.draft and len(subjects) > 1 and not u.targets and not asks_only(text) and STRONG.search(text) and re.search(
            r"\b(?:from|on|off|of|like|copy|use)\s+(?:it|that|this|that\s+one|this\s+one)\b", text, re.I):
        # "make a new one from it, 10 longer" after several products tied: asked, with the change kept for the answer.
        from .engine import choose_reference
        shown = {r.get("id"): r for r in state.results}
        return u, choose_reference(ctx, conversation, message, state, replace(u, targets=[shown.get(s["id"]) or s for s in subjects[:5]]))
    focus = state.focus or (state.results[0] if len(state.results) == 1 else None)
    pronoun = re.search(r"\b(?:it|its|it's|that|this|that\s+one|this\s+one)\b", text, re.I)
    if focus and pronoun and ISSUE_QUESTION.search(text) and not u.targets and not state.draft:
        return u, lookup(ctx, conversation, message, state, replace(u, intent="lookup", targets=[focus]))
    number = BARE_NUMBER.match(text)
    in_hand = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    just = _just_changed(ctx, conversation, message, state) if number and led and working else ()
    if number and led and len(just) == 1:
        return u, None      # Session 27: "hmm, make that 12.5" right after one size was given; the model says which, DataDesk shows it
    if number and state.planned and not state.pending_create and in_hand == "rod" and state.reference:
        # Session 26 (S26-13): a rod seal has three sizes, so "make it 5.5 mm" names none of them (it was taken as the nominal
        # diameter of an 18 mm seal). The sizes are offered, the nearest to the number first.
        release = q.rows_of(ctx.workspace, "rod").filter(item_id=state.reference["id"]).first()
        wanted = q.decimal(number["n"])
        sizes = [(abs((q.decimal(release.facts.get(k)) or wanted) - wanted), n, name) for n, (k, name) in enumerate((
            ("width_mm", "Width"), ("outer_mm", "Outer diameter"), ("nominal_mm", "Nominal diameter")))] if release is not None else []
        if sizes:
            given = _just_changed(ctx, conversation, message, state)
            first = {"width_mm": "Width", "outer_mm": "Outer diameter", "nominal_mm": "Nominal diameter"}.get(next(iter(given))) if len(given) == 1 else None
            names = sorted((name for _gap, _n, name in sorted(sizes)), key=lambda n: n != first)      # "no sorry, 6.5" corrects the size just given
            return u, Result("clarify", f"Which size is {number['n']} mm: {names[0].lower()}, {names[1].lower()} or {names[2].lower()}? Tap the right one, "
                                        "or say it with its name.", {"local_only": True, "suggestions": [f"{n} {number['n']} mm" for n in names]})
    if number and state.pending_create and in_hand == "rod" and not re.search(r"mm|mil", text, re.I) and re.match(r"\W*(?:no|nah|nope|actually|sorry|wait|oops|i\s+meant|meant)\b", text, re.I):
        # "no sorry, 6.5" right after one size was suggested: that size is offered first, never assumed (H46).
        names = {"width_mm": "Width", "outer_mm": "Outer diameter", "nominal_mm": "Nominal diameter"}
        given = [k for k in _just_changed(ctx, conversation, message, state) if k in names]
        if len(given) == 1:
            order = [names[given[0]], *[n for k, n in names.items() if k != given[0]]]
            return u, Result("update", f"Is {number['n']} mm the {order[0].lower()}? Tap the right one below, or say it with the name.",
                             {"suggestions": [f"{n} {number['n']} mm" for n in order], "field_focus": given[0], "local_only": True})
    chosen = _number_choice(ctx, message, number["n"], in_hand) if number and working and not state.draft and in_hand not in q.BUILT_IN else None
    if chosen:
        # Session 26: "8.8" after "length 100" is the strength grade this business records as 8.8, never a new length.
        from . import interpretation
        field, value = chosen
        offset = message.text.index(number["n"])
        interpretation.store(message, in_hand, [{"field": field, "kind": "set", "value": value, "raw": number["n"], "span": [offset, offset + len(number["n"])]}], by="datadesk")
        from . import schema
        claims = interpretation.claims_of(message, ctx.workspace)
        if any(op["field"] == field for op in interpretation.ops_for(message, schema.for_family(in_hand), ctx.workspace)):
            return replace(u, intent="update" if state.pending_create else "create", targets=[], reason="explicit configured values",
                           extraction={**u.extraction, "claims": claims, "notes": []}), None
    if number and working and not state.draft:
        family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
        # Seals and gaskets keep their stricter contract (H46): an unnamed size is always asked about.
        key = _last_number_field(ctx, conversation, message, state, family) if family and family not in q.BUILT_IN else ""
        if key:
            # The number replaces the value of the field just discussed; the employee's exact characters are the evidence,
            # recorded like a value the model places (interpretation.py) and re-checked when it is applied.
            from . import interpretation
            start, end = number.span("n")
            offset = message.text.index(text)
            unit = interpretation._unit_after(message.text, offset + end)
            interpretation.store(message, family, [{"field": key, "kind": "set", "value": q.plain(q.decimal(number["n"])), "raw": number["n"],
                                                    "span": [offset + start, offset + end], "unit": unit}], by="datadesk")
            claims = interpretation.claims_of(message, ctx.workspace)
            return replace(u, intent="update" if state.pending_create else "create", targets=[], reason="explicit configured values",
                           extraction={**u.extraction, "claims": claims, "notes": []}), None
    last = (state.last or {}).get("intent")
    from .answers import LIST_INTENTS
    if working and not asks_only(text) and (not u.targets or u.intent == "suitability"):
        placed = _place_choice(ctx, message, state, u)
        if placed is not None:
            return placed, None
        words = q.lexicon(ctx.workspace).get(in_hand) if in_hand in q.BUILT_IN and len(text.split()) <= 4 else None
        alone = re.sub(r"^\W*(?:(?:and|ok(?:ay)?|it'?s|an?|the)[\s,]+)*|\W+$|\s+(?:please|then|one|type)\W*$", "", text, flags=re.I)
        known = words.values.get(q.squash(alone), ()) if words is not None else ()
        if {f for f, _v in known} == {"classification"} and len({q.squash(v) for _f, v in known}) == 1 and "classification" not in u.extraction["claims"]:
            # "compact" on its own while planning: the approved spelling is offered with one tap.
            value = words.display.get(q.squash(next(iter(known))[1])) or next(iter(known))[1]
            said = re.search(r"(?<![\w-])" + r"[\s-]+".join(re.escape(w) for w in value.split()) + r"(?![\w-])", message.text, re.I)
            if said and not re.search(r"\b(?:not|isn'?t|no)\b", text, re.I):
                # Session 27: "it's a flat gasket" names the recorded classification in full: nothing is left to ask.
                from . import interpretation
                previous = (message.data or {}).get("interpreted") or {}
                spelt = next((f for f in interpretation.fields_for(ctx.workspace, in_hand) if f.key == "classification"), None)
                value = (interpretation._choice_span(message.text, spelt, value)[0] if spelt else None) or value
                interpretation.store(message, in_hand, [*[op for op in previous.get("ops") or [] if op["field"] != "classification"], {
                    "field": "classification", "kind": "set", "value": value, "span": list(said.span()), "raw": said[0]}], previous.get("code"), by="datadesk")
                claims = interpretation.claims_of(message, ctx.workspace)
                if "classification" in claims:
                    return replace(u, intent="update" if state.pending_create else "create", targets=[], reason="explicit configured values",
                                   extraction={**u.extraction, "claims": claims}), None
            return u, Result("clarify", f"Should the classification be {value}?", {"local_only": True, "suggestions": [f"Classification {value}"]})
    if state.pending_create and (NEW_ONE.search(text) or FROM_SCREEN.search(text)) and last in LIST_INTENTS and state.results and not asks_only(text):
        # "set one up the same but in A2" about the washers just listed, while a bolt is waiting to be applied: new work, never a
        # change to the bolt.
        label = q.lexicon(ctx.workspace).get(state.results[0].get("family"))
        return u, Result("switch_task", f"I can start the new {label.label if label else 'product'} in a separate conversation and keep your current "
                                        "work here.", {"switch_request": message.pk, "aside": True})
    if working and not asks_only(text):
        from . import schema
        from .engine import RELATIVE_VAGUE
        family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
        view = schema.for_family(family) if family else None
        change = schema.understand(text, view) if view is not None else None
        if change is not None and (change.relative or change.restored) and u.intent in ("unclear", "lookup", "search", "casual", "off_topic", "general", "explain"):
            # "leave the OD how it was": a change of the plan in words the label rules don't list.
            return replace(u, intent="update" if state.pending_create else "create", targets=[], reason="relative change"), None
        vague = RELATIVE_VAGUE.search(text)
        if vague and not re.search(r"\d", text) and u.intent in ("unclear", "update", "create", "casual", "off_topic", "general"):
            # "make it a bit longer": the amount is the employee's to give; the current value helps them give it.
            words = q.lexicon(ctx.workspace).get(family)
            hint = schema.GROW.get(vague[1].lower(), ("", 1))[0]
            key = q._Reader("", words).field_hint(hint) if hint and words is not None else None
            release = q.rows_of(ctx.workspace, family).filter(item_id=state.reference["id"]).first() if state.reference else None
            now = release.facts.get(key) if key and release is not None else ""
            return u, Result("clarify", f"How much {vague[1].lower()}, in millimetres?" + (
                f" {state.reference['material_id']} has {words.label_of(key)} {now} mm." if now else ""), {"local_only": True, **({"field_focus": key} if key else {})})
    more = (MORE.match(text) or FEWER.match(text)) if working and state.planned and state.reference and not state.pending_create else None
    if more:
        # Session 28: "and another half", "forget the extra half": a further change to the size changed last, added to that change
        # (79 + 1, then + 0.5, then − 0.5 again). Stored as DataDesk's reading of this message; the total is still calculated from the
        # reference by DataDesk, and the reply shows the calculation.
        last = _last_relative(ctx, conversation, message, state)
        if last is not None:
            from . import interpretation, schema
            field, sign = last[0], last[1]
            view = schema.for_family(in_hand)
            fields = {f.key: f for f in (view.fields if view is not None else ())}
            unit = interpretation._unit_after(text, more.end("n"))
            amount, _note = interpretation._convert(more["n"], unit, fields[field]) if field in fields else (None, "")
            if amount is not None:
                from decimal import Decimal
                sign = -sign if more.re is FEWER else sign
                step = ("-" if sign < 0 else "") + amount
                # The stored change is the new total from the reference; "step" is this message's own amount, which is what its words say.
                total = format((Decimal(last[2]) + Decimal(step)).normalize(), "f")
                interpretation.store(message, in_hand, [{"field": field, "kind": "delta", "delta": total, "step": step,
                                                         "span": [more.start("n"), more.end("n")], "raw": more["n"], "unit": unit, "more": True}], by="datadesk")
                return replace(u, intent="create", targets=[], reason="relative change", extraction={**u.extraction, "claims": {}, "further": True}), None
    from .intent import CORRECTION_PAIR
    pair = CORRECTION_PAIR.search(text) if working and state.planned and state.reference and not state.pending_create else None
    if pair and not re.search(r"[a-z]{3,}er\b|\b(?:up|down|more|less|off|on)\b", text[pair.start():], re.I):
        # Session 29 (D-189): "sorry, 1 not 0.5" right after "0.5 wider" replaces the amount of the last change, in the same direction.
        # A comparative in the correction ("3 wider not 2") was already read by the schema (Session 28); an absolute value
        # ("54 not 52") still goes to correct_pair.
        new, old = (pair[1], pair[2]) if pair[1] else (pair[4], pair[3])
        last = _last_relative(ctx, conversation, message, state)
        from decimal import Decimal
        if last is not None and Decimal(last[2].lstrip("-")) == Decimal(old):
            from . import interpretation
            field, sign = last[0], last[1]
            start = pair.start(1) if pair[1] else pair.start(4)
            step = ("-" if sign < 0 else "") + format(Decimal(new).normalize(), "f")
            interpretation.store(message, in_hand, [{"field": field, "kind": "delta", "delta": step, "step": step,
                                                     "span": [start, start + len(new)], "raw": new, "unit": "", "more": True}], by="datadesk")
            return replace(u, intent="create", targets=[], reason="relative change",
                           extraction={**u.extraction, "claims": {}, "further": True}), None
        # "I meant 6.5, not 6" after "with the width at 6": exactly one value the employee stated in this plan was 6.
        from .engine import _claims_since
        stated = {k: c.get("value") for k, (_m, c) in _claims_since(conversation, message, state.planned.get("start")).items()}
        if not any(q.decimal(v) is not None and q.decimal(v) == q.decimal(old) for v in stated.values()):
            # Owner-configured families keep stated values in DataDesk's reading of each message; the plan preview before this
            # message has them. Only a value that differs from the reference counts as one the employee gave.
            from .engine import _plan_preview, _approved_reference, copied_values
            before = conversation.messages.filter(author="employee", pk__lt=message.pk).order_by("-pk").first()
            if before is not None:
                facts, _w, _p = _plan_preview(ctx, conversation, before, state, in_hand)
                target = state.planned.get("reference")
                reference = _approved_reference(ctx, target, in_hand)[0] if target else None
                copied = copied_values(ctx, reference) if reference else {}
                stated = {**{k: v for k, v in facts.items() if str(copied.get(k)) != str(v)}, **stated}
        same = [k for k, v in stated.items() if q.decimal(v) is not None and q.decimal(v) == q.decimal(old)]
        if len(same) == 1 and q.decimal(new) is not None:
            from . import interpretation
            start = pair.start(1) if pair[1] else pair.start(4)
            interpretation.store(message, in_hand, [{"field": same[0], "kind": "set", "value": new, "span": [start, start + len(new)],
                                                     "raw": new}], by="datadesk")
            claims = interpretation.claims_of(message, ctx.workspace)
            if same[0] in claims:
                return replace(u, intent="create", targets=[], reason="explicit configured values",
                               extraction={**u.extraction, "claims": claims}), None
    if working and UNDO.match(text):
        # "undo that": the field changed last is named and put back with one tap, so the employee sees what is undone.
        words = q.lexicon(ctx.workspace).get(in_hand)
        fields = [k for k in _just_changed(ctx, conversation, message, state) if words is not None and k in words.fields]
        if len(fields) == 1 and state.planned and state.reference and not state.pending_create:
            # Session 27.1: one change, one thing to undo: it goes back at once and the reply names it.
            from . import interpretation
            interpretation.store(message, in_hand, [{"field": fields[0], "kind": "keep", "span": [0, 0], "raw": "", **(
                {"choice": True} if words.fields[fields[0]][1] == "choice" else {})}], by="datadesk")
            return replace(u, intent="create", targets=[], reason="relative change", extraction={**u.extraction, "claims": {}}), None
        if fields:
            names = [words.label_of(k) for k in fields]
            return u, Result("clarify", f"Your last change was the {' and the '.join(names)}. Tap to put {'it' if len(names) == 1 else 'one'} back to the "
                                        "reference's value.", {"local_only": True, "suggestions": [f"Keep the {n} as it was" for n in names[:4]]})
    if not state.draft and len(u.targets or []) == 1 and EDITING.match(text) and not asks_only(text) and (
            not working or (u.targets[0].get("material_id") not in ((state.reference or {}).get("material_id"), getattr(state.pending_create, "value", None))
                            and not re.search(r"\b(?:reference|base)\b", text, re.I))):
        from .engine import _resolve
        from ..models import Item
        target = (_resolve(ctx, u.targets)[0] or [None])[0]
        item = Item.objects.filter(pk=target["id"]).first() if target and target.get("id") else None
        words = q.lexicon(ctx.workspace).get(item.family) if item is not None and item.status == "approved" else None
        reading = q.read(re.sub(EDITING.pattern, " ", text, flags=re.I), words, [item.material_id]) if words is not None else None
        if reading is not None and reading.query.conditions and reading.complete and not roles(ctx, text)["new"]:
            from .answers import describe
            request = f"New {words.label} based on {item.material_id}, {describe(reading.query.conditions, words)}"
            return u, Result("clarify", f"{item.material_id} is approved, so I don't change it here. To correct it, change it on its product page: that starts "
                                        "a new revision, which is verified and approved again. For a different product, say "
                                        f"“{request}”." + (" The product you are preparing is unchanged." if working else ""),
                             {"local_only": True, "aside": working, **({} if working else {"suggestions": [request], "focus": target})})
    if not led and working and not asks_only(text) and not state.draft and u.intent in ("unclear", "off_topic", "casual", "general") and not re.search(r"\d", text):
        words = q.lexicon(ctx.workspace).get(in_hand)
        asked = [k for k in q.read(text, words).query.ask if words.fields[k][1] in ("decimal", "integer")] if words is not None else []
        if len(asked) == 1:
            label = words.label_of(asked[0])
            return u, Result("clarify", f"What should the {label} be? Give the number, for example “{label} 45 mm”, or the change, for example "
                                        f"“{label} 2 mm less”.", {"local_only": True, "field_focus": asked[0]})
    if led and asks_only(text) and len({m[0].rstrip("./-").casefold() for m in CODE.finditer(text) if re.search(r"[A-Za-z]", m[0]) and re.search(r"\d", m[0])
                                        and re.search(r"[-_]", m[0])}) > 1:
        return u, None          # Session 27: "is X-OLD the same as X?" is about both products
    if asks_only(text):
        from .engine import _resolve
        targets = _resolve(ctx, u.targets)[0] if u.targets else []
        if working and not targets:
            effect = _effect_question(ctx, state, text, _just_changed(ctx, conversation, message, state))
            if effect is not None:
                return u, effect
        if targets and u.intent in ("create", "update") and len(targets) == 1 and not USABLE.search(text):
            found = lookup(ctx, conversation, message, state, replace(u, intent="lookup", targets=targets))
            found.text = "Here is everything recorded for it. " + found.text
            return u, found
        if targets and u.intent in ("create", "update") and len(targets) == 1:
            # "is GSK-0467 still alright to use?", "is X ok to copy": the record and its lifecycle answer it; nothing is started.
            from ..models import Item
            found = lookup(ctx, conversation, message, state, replace(u, intent="lookup", targets=targets, reason="lifecycle question"))
            if Item.objects.filter(pk=targets[0]["id"], lifecycle="active").exists() and found.data.get("suggestions"):
                found.text = f"Yes, {targets[0]['material_id']} is approved and in use, so it can be a reference. " + found.text
            return u, found
        if not targets and u.intent in ("create", "update", "correct_pair"):
            return replace(u, intent="unclear", targets=[], reason="question about the product in progress"), None
        if focus and pronoun and not led and not targets and u.intent in ("unclear", "search", "lookup", "off_topic", "general") and (last in LIST_INTENTS or not (
                working or state.draft)) and not OFF_RECORD.search(text):
            # A question about the one product on screen in words DataDesk doesn't record ("how many bolts hold it on"): everything
            # recorded for it is shown, and it is said that this is all there is.
            found = lookup(ctx, conversation, message, state, replace(u, intent="lookup", targets=[focus]))
            found.text = "Here is everything recorded for it. " + found.text
            return u, found
    return u, None


def _place_size(ctx, message, family, claims):
    """"do BLT-M10X070-PL at 75 mm": one size without its name in a request about a configured product. It is placed only when
    exactly one size field of the family records values in that range in the approved records (a 75 mm pitch does not exist);
    otherwise DataDesk asks as before. Stored like a value the model places: the typed number is the evidence, re-checked later."""
    from . import interpretation, schema
    if family in q.BUILT_IN:
        return claims
    view = schema.for_family(family)
    reading = schema.understand(message.text, view, interpretation.ops_for(message, view)) if view is not None else None
    if reading is None or len(reading.unplaced) != 1 or re.search(r"cm|in|m\b|\"", reading.unplaced[0]["value"].replace("mm", "")):
        return claims
    start, _end = reading.unplaced[0]["span"]
    match = re.compile(r"\d+(?:\.\d+)?").match(message.text, start)
    value = q.decimal(match[0]) if match else None
    if value is None:
        return claims
    fits = []
    for f in view.fields:
        if f.type == "decimal" and f.access == "public" and f.key not in reading.claims and not any(r["field"] == f.key for r in reading.relative):
            recorded = [n for n in (q.decimal(v) for v in q.rows_of(ctx.workspace, family).order_by().values_list(f"facts__{f.key}", flat=True).distinct()[:400])
                        if n is not None]
            if recorded and min(recorded) <= value <= max(recorded) * 2:
                fits.append(f.key)
    if len(fits) != 1:
        return claims
    previous = (message.data or {}).get("interpreted") or {}
    interpretation.store(message, family, [*(previous.get("ops") or []), {
        "field": fits[0], "kind": "set", "value": q.plain(value), "raw": match[0], "span": [match.start(), match.end()],
        "unit": interpretation._unit_after(message.text, match.end())}], previous.get("code"), by="datadesk")
    return claims


UNDO = re.compile(r"^\W*(?:(?:no|ok(?:ay)?|actually|sorry|wait|oops|please|can\s+you)[\s,]+)*(?:undo|reverse|revert|take\s+back|take\s+(?:that|it)\s+back|scrap|cancel)\s*(?:the\s+)?"
                  r"(?:(?:that|it|this|my|last)\s*){0,2}(?:change|one|bit)\W*$|^\W*(?:(?:no|ok(?:ay)?|actually|sorry|wait|oops|please|can\s+you)[\s,]+)*(?:undo|reverse|revert)\s+(?:that|it|this)\W*$|"
                  r"^\W*take\s+(?:that|it)\s+back\W*$", re.I)
_SMALL = r"(?P<n>half|quarter|\d+(?:[.,]\d+)?)"
MORE = re.compile(r"^\W*(?:(?:and|plus|then|ok(?:ay)?|right|now|hmm+|um+|actually|oh)[\s,]+)*(?:another|a\s+further|one\s+more|an\s+extra|add\s+(?:on\s+)?(?:another|a\s+further|an\s+extra))\s+"
                  + _SMALL + r"(?:\s*(?:mm|mils?|millimet\w*))?(?:\s+(?:on\s+(?:top|that|it)|more|again|please))?\W*$", re.I)
FEWER = re.compile(r"^\W*(?:(?:no|nah|actually|sorry|ok(?:ay)?|wait|hmm+|um+|ah|oh|right|on\s+second\s+thoughts?)[\s,]+)*(?:forget|scrap|drop|lose|ignore|skip|remove|take\s+(?:away|off))\s+"
                   r"(?:the|that)\s+(?:extra|additional|last|further|other|second)\s+" + _SMALL
                   + r"(?:\s*(?:mm|mils?|millimet\w*))?(?:\s+(?:bit|one|then|after\s+all|please))?\W*$", re.I)
EDITING = re.compile(r"^\W*(?:(?:please|can\s+you|could\s+you|i\s+(?:need|want)\s+to)\s+)*(?:change|update|edit|amend|alter|correct|fix|set)\b", re.I)
VERIFYING = re.compile(r"\b(?:tick|check|mark|sign|clear)\b.{0,25}\b(?:off|checks?|boxes|verified|done|complete)\b", re.I)
PRAISE = re.compile(r"^\W*(?:(?:ok(?:ay)?|cheers|thanks|thank\s+you|ta|great|ah|oh)[\s,.!]+)*(?:that'?s|that\s+is|you'?re|very|really|so)\s+(?:\w+\s+)?(?:handy|great|helpful|useful|"
                    r"perfect|good|nice|brilliant|quick|clever|awesome|lovely|neat)\W*$", re.I)
CHANGING = re.compile(r"\b(?:swap|switch|change|make|use|go\s+(?:with|for)|put|set|want|in|but|except|apart\s+from|with|instead|actually)\b", re.I)


def _place_choice(ctx, message, state, u):
    """"swap it to HN85", "make it V75" while a seal or gasket is planned: a grade or type of this business named without its
    field. Only an exact recorded value, only one, never an excluded one; its exact span is the evidence."""
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    claims = u.extraction["claims"]
    if family not in q.BUILT_IN or "material_id" in claims or ("grade" in claims and "classification" in claims):
        return None
    if "grade" in claims or "classification" in claims:
        # Session 28: "it's a ring gasket, grade CNAF-1": the labelled grade is read; the type said without its field is placed too.
        return _placed(ctx, message, family, u, "update" if state.pending_create else "create",
                       fields=tuple(f for f in ("classification", "grade") if f not in claims))
    return _placed(ctx, message, family, u, "update" if state.pending_create else "create")


def _placed(ctx, message, family, u, intent, fields=None):
    """The grade or type of a seal or gasket named without its field, recorded with the employee's exact words as evidence, or None."""
    from . import interpretation
    alone = re.sub(r"^\W*(?:(?:and|ok(?:ay)?|in|it'?s|an?|yes|yeah)[\s,]+)*|\W+$|\s+(?:please|then|one|type)\W*$", "", message.text, flags=re.I)
    words = q.lexicon(ctx.workspace).get(family)
    if words is None:
        return None
    found = []
    for field in fields or (("grade",) if CHANGING.search(message.text) or q.squash(alone) in words.values else ()):
        for value in words.recorded.get(field, ()):
            for match in re.finditer(r"(?<![\w-])" + re.escape(value) + r"(?![\w-])", message.text, re.I):
                from .schema import excluded_at
                if not excluded_at(message.text, match.start()) and not re.search(r"\bthe\s+$", message.text[:match.start()], re.I):
                    found.append((field, value, match.span()))
    if len({(f, v) for f, v, _s in found}) != 1:
        return None
    field, value, span = found[0]
    previous = (message.data or {}).get("interpreted") or {}
    ops = [op for op in previous.get("ops") or [] if op["field"] != field]
    interpretation.store(message, family, [*ops, {"field": field, "kind": "set", "value": value, "span": list(span),
                                                  "raw": message.text[span[0]:span[1]]}], previous.get("code"), by="datadesk")
    claims = interpretation.claims_of(message, ctx.workspace)
    if field not in claims:
        return None
    claims = {**({k: c for k, c in u.extraction["claims"].items()} if fields else {}),
              **{k: c for k, c in claims.items() if c.get("value") != value or k == field}}
    return replace(u, intent=intent, targets=[], reason="explicit configured values", extraction={**u.extraction, "claims": claims})


USABLE = re.compile(r"\b(?:use|using|copy|copied|base|reference|current|still|valid|active|ok(?:ay)?|alright|fine|good)\b", re.I)
NEW_ONE = re.compile(r"\b(?:set|make|create|start|do|build|plan|put)\s+(?:me\s+|us\s+)?(?:one|another|a\s+new\s+one)\b", re.I)
OFF_RECORD = re.compile(r"\b(?:weather|time|day|lunch|coffee|weekend|you|your|suitab\w*|suit|safe|ok(?:ay)?|good|better|best|cost|price|cheap\w*|pay|mean|stand\s+for)\b",
                        re.I)


def _last_relative(ctx, conversation, message, state):
    """(field, +1 or -1, delta) of the latest relative change in the plan before this message, or None."""
    from . import schema
    from .engine import _plan_messages
    from .interpretation import ops_for
    family = (state.planned or {}).get("family") or ""
    view = schema.for_family(family) if family else None
    start = (state.planned or {}).get("start")
    for earlier in reversed([m for m in _plan_messages(conversation, message, start) if m.pk != message.pk]) if view is not None else ():
        reading = schema.understand(earlier.text, view, ops_for(earlier, view, ctx.workspace))
        changes = [r for r in reading.relative if r["field"] and str(r.get("delta", "0")).lstrip("-") not in ("0", "")]
        if changes:
            return changes[-1]["field"], -1 if str(changes[-1]["delta"]).startswith("-") else 1, str(changes[-1]["delta"])
        if reading.claims:
            return None
    return None


def _just_changed(ctx, conversation, message, state):
    """Fields the employee's latest product message gave or changed."""
    from . import schema
    from .engine import _plan_messages
    from .interpretation import ops_for
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    view = schema.for_family(family) if family else None
    start = (state.planned or {}).get("start") or ((state.pending_create.source or {}).get("plan_start") if state.pending_create else None)
    for earlier in reversed([m for m in _plan_messages(conversation, message, start) if m.pk != message.pk]) if view is not None else ():
        reading = schema.understand(earlier.text, view, ops_for(earlier, view, ctx.workspace))
        found = {*reading.claims, *(r["field"] for r in reading.relative if r["field"])}
        if found:
            return found
    return set()


def _effect_question(ctx, state, text, changed=()):
    """"does M16 change the pitch?" while planning: whether one recorded field depends on another, from the family's own rules."""
    from .. import families
    from .engine import Result
    match = re.search(r"\b(?:chang\w*|affect\w*|alter\w*|depend\w*|make\s+a\s+difference|matter)\b", text, re.I)
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else "")
    words = q.lexicon(ctx.workspace).get(family)
    if not match or words is None or family in q.BUILT_IN:
        return None
    reading = q.read(text[:match.start()] + " " + text[match.end():], words)
    causes, asked = {c.field for c in reading.query.conditions}, list(reading.query.ask)
    if not causes and len(asked) == 2:
        causes, asked = {asked[0]}, asked[1:]
    if not causes and changed and re.search(r"\b(?:that|this|it)\b", text, re.I):
        causes = set(changed) & set(words.fields)       # "does that change the width?": the change just made
    if causes and not asked and re.search(r"\b(?:anything|something|what)(?:\s+else)?\b", text, re.I):
        # Session 27: "does anything else change because of the C3?": every recorded field that depends on it.
        cause = words.label_of(next(iter(causes)))
        others = [words.label_of(k) for k in families.dependents(family, causes) if k in words.fields]
        told = (f"Yes: the {' and the '.join(others)} depend{'s' if len(others) == 1 else ''} on the {cause} here, so I don't copy the reference's value; you give the new one."
                if others else f"Not in what we record: no other {words.label} field depends on the {cause}, so the rest stays as planned.")
        return Result("fields", told + " Whether the product suits its application is a separate check.", {"aside": True, "local_only": True})
    if not causes or len(asked) != 1 or asked[0] in causes:
        return None
    cause, field = words.label_of(next(iter(causes))), words.label_of(asked[0])
    if asked[0] in families.dependents(family, causes):
        text = (f"Yes. The {field} depends on the {cause}, so if you change the {cause} I won't copy the reference's {field}; you'd give the new one. "
                "I haven't changed anything.")
    else:
        text = f"Not by any rule recorded for {words.plural}: the {field} doesn't depend on the {cause} here. I haven't changed anything."
    return Result("fields", text, {"aside": True, "local_only": True})


THEIRS = re.compile(r"\b(?:go(?:ing)?|stick(?:ing)?|stay)\s+with\s+(?:theirs|(?:the\s+)?suppliers?'?s?\b(?!\s+(?:row|document|sheet|file)))|"
                    r"\b(?:use|take|keep|back\s+to|put\s+(?:it\s+)?back\s+to)\s+(?:theirs|(?:the\s+)?supplier'?s\b(?!\s+(?:row|document|sheet|file|code|ref|part|number))|"
                    r"what\s+(?:the\s+supplier|they)\s+(?:say|said|says|have|has))", re.I)


def supplier_value_back(ctx, conversation, state, text):
    """Session 27: "make the width 15" - "no, go with theirs". A prepared product that started from a supplier row goes back to the
    row's own value for what the employee changed. DataDesk used to start a second plan and left the 15 in the suggestions."""
    from . import proposals, schema
    from .engine import Result
    parent = state.pending_create
    mine = conversation.proposals.filter(kind="field", draft_proposal=parent)
    taken = {}
    for p in mine.filter(origin="imported").order_by("pk"):
        taken[p.field] = p
    if not taken:
        return None
    words = q.lexicon(ctx.workspace).get(parent.family)
    asked = set(q.read(THEIRS.sub(" ", text), words).query.ask) if words is not None else set()
    over = [p for p in mine.filter(status="pending", origin="supplied") if p.field in taken and p.value != taken[p.field].value
            and (not asked or p.field in asked)]
    spec = schema.for_family(parent.family)
    said = lambda key, value: f"{words.label_of(key) if words and key in words.fields else key} {value}" + (
        f" {spec.field(key).unit}" if spec and spec.field(key) and spec.field(key).unit else "")
    if not over:
        return Result("status", f"{parent.value} already uses the supplier's values. Nothing was changed.", {"aside": True, "local_only": True})
    told = []
    for p in over:
        row = taken[p.field]
        mine.filter(status="pending", field=p.field).update(status="stale")
        proposals.store(conversation, "field", field=row.field, value=row.value, family=row.family, origin="imported", draft_proposal=parent,
                        base_number=row.base_number, source=row.source)
        told.append(f"{said(row.field, row.value)} (I've withdrawn your {p.value})")
    return Result("update", f"Back to the supplier's value: {', '.join(told)}. It still needs your verification.", {"local_only": True, "configured": True})


WHO_APPROVED = re.compile(r"\b(?:who|when)\b.{0,20}\b(?:approved|signed\s+off|released)\b(?!\s+(?:products?|records?|ones?))", re.I)


def approved_by(ctx, state, u):
    """"who approved BRG-17-M?": the approval on record, as the product page shows it."""
    from .. import services
    from ..models import Item
    from .engine import Result, _resolve
    named = _resolve(ctx, u.targets[:1])[0] if u.targets else []
    focus = named[0] if named else state.focus or (state.results[0] if len(state.results) == 1 else None)
    item = Item.objects.filter(pk=focus["id"], workspace_id=ctx.workspace).first() if focus and focus.get("id") else None
    release = services.latest_release(item) if item else None
    if item is None:
        return None
    if release is None:
        return Result("status", f"{item.material_id} hasn't been approved yet.", {"aside": True, "local_only": True})
    from .. import services
    return Result("status", f"{item.material_id} revision {services.revision_no(item.pk, release.number)} was approved by {release.approval.reviewer.get_username()} on "
                            f"{release.approval.created:%-d %B %Y}. {release.actor.get_username()} prepared it. The full history is on its product page.",
                  {"aside": True, "local_only": True, "focus": {"id": str(item.pk), "material_id": item.material_id, "family": item.family, "number": release.number}})


YES = re.compile(r"^\W*(?:yes|yeah|yep|yup|ya|sure|correct|right|ok(?:ay)?|that'?s\s+(?:it|the\s+one|right)|(?:i\s+meant?\s+)?that\s+one)(?:[\s,.!]+(?:that(?:'?s)?|the|it|one|please|right|"
                 r"i\s+meant|is|thanks|ta))*\W*$", re.I)


def _find_products(ctx, targets):
    from .engine import _resolve
    return _resolve(ctx, targets)


CUSTOMER_SEES = re.compile(r"\bwhat\b.{0,25}\bcustomers?\b.{0,12}\b(?:see|get|receive|read)\b|\bwhat(?:'s|\s+is|\s+goes|\s+would\s+be|\s+will\s+be|\s+ends\s+up)?\b.{0,20}\b(?:customer'?s?|their)\s+"
                           r"(?:sheet|workbook|file|copy|export|spreadsheet|version|list)\b|\bcustomer\s+(?:view|version)\b", re.I)
SECOND_JOB = re.compile(r"\b(?:start|set\s+up|do|make|add|create|need|want|plan)\b.{0,30}\b(?:as\s+well|too|also|while\s+(?:i'?m|we'?re)\s+(?:here|at\s+it))\b|\b(?:also|as\s+well)\b.{0,20}\b(?:start|set\s+up|need|want|"
                        r"make|add|create|plan)\b", re.I)


def why_not_copied(ctx, text):
    """"why doesn't the strength carry over when I change the material?": the family's own rule, in words."""
    from .. import families
    from .engine import Result
    for key, words in q.lexicon(ctx.workspace).items():
        if key in q.BUILT_IN:
            continue
        named = [k for k in words.fields if any(re.search(rf"\b{re.escape(w)}\b", text, re.I) for w in words.label_of(k).split() if len(w) > 4 and w not in ("grade", "class", "outside"))]
        for k in named:
            basis = [b for b in families.dependencies(key).get(k, ()) if b in named]
            if basis:
                return Result("fields", f"Because the {words.label_of(k)} of a {words.label} depends on its {words.label_of(basis[0])}. When you change the {words.label_of(basis[0])}, the "
                                        f"reference's {words.label_of(k)} may no longer be true, so DataDesk leaves it open and asks you for the right one. "
                                        "The owner sets these rules under Business setup.", {"aside": True, "local_only": True})
    return None


def customer_view(ctx, conversation, message, state, u):
    """"what would a customer see?": the customer workbook's columns with this product's approved values, or the plan's so far."""
    from .. import families, profiles, services
    from ..contract import PUBLIC_FIELDS
    from ..models import Item
    from .engine import Result, _resolve
    named = _resolve(ctx, u.targets[:1])[0] if u.targets else []
    working = state.draft or state.pending_create or state.planned
    focus = named[0] if named else None if working else state.focus or (state.results[0] if len(state.results) == 1 else None)
    never = "Never drawings, supplier references, notes or costs."
    if focus and focus.get("id"):
        item = Item.objects.filter(pk=focus["id"], workspace_id=ctx.workspace).first()
        release = services.latest_release(item) if item else None
        if release is None:
            return Result("status", f"{focus['material_id']} has no approved revision yet, so a customer can't receive it.", {"aside": True, "local_only": True})
        keys = PUBLIC_FIELDS if item.family in services.FAMILIES else families.export_keys(item.family, ("public",), release.approval.family_version)
        labels = {**services.TERMS, **families.labels(item.family)}
        facts = {k: release.facts.get(k) for k in keys if k not in ("material_id", "family") and release.facts.get(k) not in services.EMPTY}
        text = services._description(item.family, {**facts, "material_id": item.material_id, "family": item.family}, workspace=ctx.workspace,
                                     version=release.approval.knowledge_version, family_version=release.approval.family_version)
        name = lambda k: re.sub(r"\s*\(.*?\)", "", str(labels.get(k, k))).lower()
        told = ", ".join(f"{name(k)} {v}{' mm' if k.endswith('_mm') else ''}" for k, v in facts.items())
        return Result("status", f"In the standard customer workbook, {item.material_id} has: {told}, and the description “{text.get('short') or text.get('long')}”. {never}",
                      {"aside": True, "local_only": True, "focus": {"id": str(item.pk), "material_id": item.material_id, "family": item.family, "number": release.number}})
    family = (state.planned or {}).get("family") or (state.pending_create.family if state.pending_create else (state.draft or {}).get("family", ""))
    if not family:
        return None
    allowed = [k for k in profiles.ceiling(family, "customer") if not k.endswith("description")]
    labels = {**services.TERMS, **families.labels(family), "material_id": "product code", "family": "product family"}
    names = [re.sub(r"\s*\(.*?\)", "", str(labels.get(k, k))).lower() for k in allowed]
    return Result("status", f"Nothing until someone else has approved it. After that the standard customer workbook shows the {', '.join(names)} and the customer "
                            f"descriptions. {never}", {"aside": True, "local_only": True})


def saved_text(conversation, state):
    if state.draft:
        waiting = conversation.proposals.filter(status="pending").count()
        return (f"The draft {state.draft['material_id']} is saved." + (f" {waiting} suggestion{'s are' if waiting != 1 else ' is'} still waiting for you "
                "to apply." if waiting else "") + " It isn't approved until you verify it and someone else approves it.")
    if state.pending_create:
        return (f"Not yet. The suggestions for {state.pending_create.value} are prepared under Suggested changes; the draft is created when you apply "
                "them.")
    return "Not yet. It's only a plan in this conversation: nothing is saved until you give it a product code and apply the suggestions."


def plan_overview(ctx, conversation, message, state):
    """The product in progress as DataDesk holds it: {"family", "label", "code", "reference", "values": [(field, name, text, origin)],
    "needed": [(field, name)]}, or None. The conversation panel and the spoken recap show the same thing."""
    from .engine import FAMILY_NAMES, _label, _plan_preview, outstanding
    from .disclosure import copied_values
    from .. import families
    info = outstanding(ctx, conversation, state)
    if info is None or not info.get("family"):
        return None
    family = info["family"]
    labels = {} if family in FAMILY_NAMES else families.labels(family)
    restricted = set() if family in FAMILY_NAMES else {f["key"] for f in (families.spec(family) or {"fields": []})["fields"] if f["access"] == "restricted"}
    name = lambda k: _label(k) if family in FAMILY_NAMES else re.sub(r"\s*\(.*?\)", "", labels.get(k, k)).lower()
    origin = {}
    if state.pending_create:
        copied = copied_values(ctx, state.pending_create.reference) if state.pending_create.reference_id else {}
        facts = {**copied}
        origin = {k: "reference" for k in copied}
        for p in conversation.proposals.filter(kind="field", status="pending"):
            facts[p.field] = p.value
            origin[p.field] = "supplier" if p.origin == "imported" else "calculated" if (p.source or {}).get("relative") else "you"
        code = state.pending_create.value
    else:
        facts, workings, _problem = _plan_preview(ctx, conversation, message, state, family)
        release = q.rows_of(ctx.workspace, family).filter(item_id=state.reference["id"]).first() if state.reference else None
        row = {}
        if (state.planned or {}).get("source"):
            from .. import sources
            row = (sources.confirmed_row(ctx.workspace, state.planned["source"]["document"], state.planned["source"]["row"]) or {}).get("values", {})
        for k, v in facts.items():
            origin[k] = "calculated" if k in workings else "reference" if release is not None and release.facts.get(k) == v else \
                "supplier" if row.get(k) == v else "you"
        code = (state.planned or {}).get("material_id")
    order = list(labels) if labels else ["classification", "grade", "nominal_mm", "outer_mm", "width_mm", "pack", "supplier", "drawing", "drawing_rev"]
    values = [(k, name(k), f"{facts[k]}{' mm' if k.endswith('_mm') else ''}", origin.get(k, "you")) for k in order if facts.get(k) and k not in restricted]
    base = q.rows_of(ctx.workspace, family).filter(item_id=state.reference["id"]).first() if (state.reference or {}).get("id") else None
    # Session 27: the panel shows what a changed value replaces, marks the newest change and offers the next free code.
    was = {k: f"{base.facts[k]}{' mm' if k.endswith('_mm') else ''}" for k, _n, _t, o in values if base is not None and o != "reference"
           and base.facts.get(k) not in (None, "", "?", "N/A") and base.facts.get(k) != facts[k]}
    from ..learning import next_code
    suggestion = next_code(ctx.workspace, family) if not code else None
    return {"family": family, "label": FAMILY_NAMES.get(family) or ((families.spec(family) or {}).get("label") or family).lower(), "code": code or "",
            "reference": state.reference, "values": values, "was": was, "changed": list((state.last or {}).get("changed_fields") or []),
            "next_code": (suggestion or {}).get("code", ""),
            "sizes_open": bool(base is not None and family in FAMILY_NAMES and any(k in ("nominal_mm", "outer_mm", "width_mm", "pack") for k in info["needed"])),
            "needed": [(k, "product code" if k == "material_id" else name(k)) for k in info["needed"]],
            "private": [facts[k] for k in ("supplier", "supplier_code", "drawing") if facts.get(k)]}


def recap(ctx, conversation, message, state):
    """What the product in progress holds so far, value by value with its origin, and what is still needed."""
    from .answers import join
    from .engine import Result
    plan = plan_overview(ctx, conversation, message, state)
    if plan is None:
        return None
    reference = (plan["reference"] or {}).get("material_id")
    groups = (("you", "From you: "), ("calculated", "Calculated: "), ("supplier", "From the supplier row: "), ("reference", f"From {reference}: "))
    parts = [lead + join([f"{name} {text}" for _k, name, text, origin in plan["values"] if origin == kind]) + "." for kind, lead in groups if any(
        v[3] == kind for v in plan["values"])]
    lead = f"So far: a new {plan['label']}" + (f", {plan['code']}" if plan["code"] else "") + (f", based on {reference}" if reference else "") + "."
    tail = f" Still needed: {join([n for _k, n in plan['needed']])}." if plan["needed"] else " Nothing required is missing."
    return Result("status", " ".join([lead, *parts]) + tail + (" Nothing is saved until you apply the suggestions." if not state.draft else ""),
                  {"aside": True, "local_only": True, "missing": [k for k, _n in plan["needed"]], "private": plan["private"]})


def answers_family_question(ctx, conversation, message, state):
    """True while DataDesk's own question "what kind of product is it?" is the last thing said and this message names the kind,
    gives the code or a value for it, or chooses a product."""
    previous = conversation.messages.filter(author="assistant", pk__lt=message.pk).order_by("-pk").first()
    if previous is None or (previous.data or {}).get("intent") not in ("create", "clarify", "resume") or asks_only(message.text):
        return False
    planned = (previous.data or {}).get("planned")
    if planned is not None and (planned or {}).get("family"):
        return False
    if len(message.text.split()) > 14:
        return True             # a full request of its own is read by the ordinary rules, with the plan's start
    words = q.lexicon(ctx.workspace)
    named = any(q.read(message.text, w).family_named for w in words.values())
    found = roles(ctx, message.text)
    labelled = re.search(r"\b(?:supplier|vendor|drawing)\b", message.text, re.I)
    return bool(named or found["products"] or found["rows"] or (found["new"] and not labelled) or re.search(
        r"\b(?:first|second|third|last|one|it|that|this)\b", message.text, re.I))
