"""The outbound boundary: the last check on every request body before it can reach the AI provider (Session 29, D-188).

Every earlier disclosure fault (hidden classifications, supplier references in error text, drawing revision letters) was a
path that put a private value into a request in a way the path-specific filters did not expect. This check does not know
about paths. It runs inside the one method every provider request passes through (`StructuredProvider._request`), before
anything is reserved or sent, and compares the whole serialised request with this workspace's private identifiers:

- every product code (approved, draft or withdrawn), because the model only ever sees opaque handles;
- drawing numbers, supplier references and supplier codes recorded on any revision, and internal notes;
- confirmed supplier documents: their names and each row's supplier, supplier code and item number.

Both sides are compared after Unicode normalisation (NFKC), case folding and removal of everything that is not a letter or
a digit, so "RS-100177", "rs 100177", "RS‑100177" (a non-breaking hyphen), "R.S.100177" and "RS100177" are the same value.
A match blocks the request (fail closed): DataDesk answers with its own rules and logs the kind of value, never the value.

Costs, prices and other numbers cannot be recognised this way (a bare number is everywhere in a request); they are kept out
structurally by the projections, which never read those fields. Values shorter than six characters after normalisation
are not checked, because they are too likely to occur by chance. This is defence in depth, not a proof of confidentiality.
"""
import logging
import re
import unicodedata

from django.db.models.fields.json import KT

from .providers import ProviderUnavailable

log = logging.getLogger("desk.ai")
BLOCKED = "DataDesk stopped a request that would have included private information."
REVISION_FIELDS = ("drawing", "supplier", "supplier_code")
ROW_FIELDS = ("supplier", "supplier_code", "item_no")
SEPARATORS = re.compile(r"[\W_]+", re.UNICODE)


def squash(text):
    return SEPARATORS.sub("", unicodedata.normalize("NFKC", str(text)).casefold())


def _identifier(squashed):
    # A code-like value: long enough not to occur by chance, and either letters with digits or a long all-digit code.
    return len(squashed) >= 6 and bool(re.search(r"\d", squashed)) and (
        bool(re.search(r"[^\W\d_]", squashed)) or len(squashed) >= 7)


def private_identifiers(workspace):
    """{squashed value: kind} for one workspace."""
    from ..models import Item, Revision
    from .. import sources
    found = {}

    def add(value, kind, note=False):
        if not value:
            return
        squashed = squash(value)
        if (note and len(squashed) >= 16) or _identifier(squashed):
            found.setdefault(squashed, kind)

    for code in Item.objects.filter(workspace_id=workspace).values_list("material_id", flat=True):
        add(code, "product code")
    rows = Revision.objects.filter(item__workspace_id=workspace).values_list(
        *(KT(f"facts__{name}") for name in (*REVISION_FIELDS, "notes")))
    for *values, notes in rows:
        for name, value in zip(REVISION_FIELDS, values):
            add(value, name.replace("_", " "))
        add(notes, "internal note", note=True)
    for document in sources.current(workspace):
        add(document.name, "supplier document", note=True)
        for row in document.rows or []:
            for name in ROW_FIELDS:
                add((row.get("values") or {}).get(name), "supplier reference")
    return found


def check(workspace, content):
    """Raise ProviderUnavailable when the request content carries a private identifier of this workspace."""
    from .query import memo
    if workspace is None:
        return
    private = memo("outbound-private", workspace, lambda: private_identifiers(workspace))
    if not private:
        return
    body = squash(content if isinstance(content, str) else repr(content))
    permitted = memo("outbound-permitted", workspace, lambda: _permitted(workspace))
    for value, kind in private.items():
        if value in body and not any(value in allowed for allowed in permitted):
            log.warning("outbound boundary blocked a provider request carrying a %s", kind)
            raise ProviderUnavailable(BLOCKED)


def _permitted(workspace):
    """What the owner's own disclosure profile explicitly allows (the administrator-selected messages, the pinned approved
    records and their public text). The synthetic masking mode allows nothing here: the model only ever sees handles."""
    from .disclosure import profile_for
    from ..models import Item
    try:
        profile = profile_for(workspace)
    except ProviderUnavailable:
        return ()
    if profile.extracted:
        return ()
    pinned = {product for product, _number in (*profile.approved, *profile.imported)}
    codes = Item.objects.filter(workspace_id=workspace, pk__in=pinned).values_list("material_id", flat=True)
    return tuple(squash(text) for text in (*profile.messages, *codes, *(value for _field, value in profile.public_text)))
