"""Workspace business knowledge: learned from approved records, approved by people, versioned.

What DataDesk learns (never technical values):

- term:        preferred classification wording and the variant spellings seen in approved records
               or in approved corrections. Used to normalise search and descriptions.
- code:        the product-code pattern a family usually follows. Used to warn about unusual codes.
- alias:       a word employees use for exact grade or classification values ("nitrile" -> N70, N90).
               Proposed by an employee (often from a search DataDesk didn't understand), approved by
               someone else. Used by search.
- description: customer short/long description templates. Used for descriptions and exports.
- relation:    (Session 17) an observed co-occurrence between two categorical fields. Only ever an
               advisory check on a draft (learning.advice); never a value.

Session 17 (D-71): analysis covers every family, including owner-configured ones (desk/learning.py).

Lifecycle: analyse()/propose() create *proposed* items with evidence (approved revisions, counts,
exceptions). approve() needs the approve_knowledge capability and a person other than the
proposer (also a database constraint). Every activation, retirement or rollback writes an
immutable KnowledgeVersion snapshot. Approvals freeze the version they used, so a released
description never changes when knowledge changes later. Rejected and proposed items have no
effect anywhere. Everything is scoped to one workspace.
"""
import re
from collections import Counter, defaultdict

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Max
from django.utils import timezone

from . import access
from .contract import PUBLIC_FIELDS
from .models import KnowledgeItem, KnowledgeVersion, Message, Revision

FAMILY_WORDS = {"rod": "Rod seal", "gasket": "Gasket"}
DEFAULT_TEMPLATES = {"short": "{family} {grade} {nominal} mm", "long": "{family}, grade {grade}, nominal size {nominal} mm."}
PLACEHOLDERS = {"family", "classification", "grade", "nominal"}
MIN_SUPPORT = 3
KIND_NAMES = {"alias": "Search term", "term": "Preferred wording", "code": "Product code pattern",
              "description": "Description format", "relation": "Observed relationship"}


# Reading ------------------------------------------------------------------------------------

def current_version(workspace):
    return KnowledgeVersion.objects.filter(workspace_id=workspace).aggregate(n=Max("number"))["n"] or 0


def snapshot(workspace, number=None):
    """Active knowledge as of a version (default: current). Version 0 is the built-in defaults."""
    from .families import MEMO
    memo = MEMO.get()
    if memo is not None and number is not None:
        key = ("knowledge", workspace, number)
        if key not in memo:
            memo[key] = _snapshot(workspace, number)
        return memo[key]
    return _snapshot(workspace, number)


def _snapshot(workspace, number=None):
    number = current_version(workspace) if number is None else number
    if not number:
        return []
    row = KnowledgeVersion.objects.filter(workspace_id=workspace, number=number).first()
    return row.snapshot if row else []


def active(workspace):
    return list(KnowledgeItem.objects.filter(workspace_id=workspace, status="active").order_by("kind", "key"))


def _normal(text):
    return re.sub(r"[\s_-]+", "", text.lower())


def resolve_words(workspace, words, family=""):
    """Split description words into (unresolved words, {word: alias}) using active aliases and terms."""
    aliases, remaining = {}, []
    items = [i for i in snapshot(workspace) if i["kind"] in ("alias", "term")]
    for word in words:
        hit = None
        for item in items:
            if item["family"] and family and item["family"] != family:
                continue
            payload = item["payload"]
            if item["kind"] == "alias" and _normal(item["key"]) == _normal(word):
                hit = {"id": item["id"], "field": payload["field"], "values": payload["values"], "family": item["family"]}
            elif item["kind"] == "term" and _normal(word) in {_normal(v) for v in [payload["preferred"],
                                                                                      *payload["variants"]]}:
                hit = {"id": item["id"], "field": "classification", "values": [payload["preferred"], *payload["variants"]],
                       "family": item["family"]}
            if hit:
                break
        if hit:
            aliases[word] = hit
        else:
            remaining.append(word)
    if aliases:
        KnowledgeItem.objects.filter(pk__in=[a["id"] for a in aliases.values()]).update(uses=F("uses") + 1)
    return words, aliases


def _templates(items, family):
    found = dict(DEFAULT_TEMPLATES)
    for item in items:
        if item["kind"] == "description" and item["family"] in ("", family):
            found.update({k: v for k, v in item["payload"].items() if k in ("short", "long") and v})
    return found


def _preferred(items, family, value, field="classification"):
    for item in items:
        if item["kind"] == "term" and item["family"] in ("", family) and item["payload"].get("field",
                                                                                             "classification") == field:
            payload = item["payload"]
            if _normal(value) in {_normal(v) for v in [payload["preferred"], *payload["variants"]]}:
                return payload["preferred"]
    return value


def render(template, values):
    text = template
    for key in PLACEHOLDERS:
        text = text.replace("{" + key + "}", values.get(key, ""))
    return re.sub(r"\s+", " ", re.sub(r"\s+([,.])", r"\1", text)).strip()


def describe(workspace, family, facts, internal=False, version=None):
    """Customer short/long (and internal) descriptions with the knowledge version used."""
    number = current_version(workspace) if version is None else version
    items = snapshot(workspace, number)
    public = {k: facts.get(k, "") for k in PUBLIC_FIELDS}
    values = {"family": FAMILY_WORDS[family], "grade": _preferred(items, family, public.get("grade", ""), "grade"),
              "nominal": public.get("nominal_mm", ""),
              "classification": _preferred(items, family, public.get("classification", ""))}
    templates = _templates(items, family)
    result = {"short": render(templates["short"], values), "long": render(templates["long"], values)}
    if internal:
        if family == "rod":
            result["internal"] = " · ".join(p for p in (
                FAMILY_WORDS[family], f"drawing {facts.get('drawing', '')}, revision {facts.get('drawing_rev', '')}",
                facts.get("notes", "")) if p)
        else:
            result["internal"] = " · ".join(p for p in (
                FAMILY_WORDS[family], f"supplier {facts.get('supplier', '')}, pack {facts.get('pack', '')}",
                facts.get("notes", "")) if p)
    return result, number


def code_hint(workspace, family, code):
    """A gentle warning when a new code doesn't follow the approved pattern for the family."""
    from .learning import family_label
    for item in snapshot(workspace):
        if item["kind"] == "code" and item["family"] == family:
            if not re.fullmatch(item["payload"]["regex"], code):
                return (f"New {family_label(family).lower()} codes here usually look like {item['payload']['example']}. "
                        f"{code} doesn't follow that pattern; check it before applying.")
    return ""


def configured_description(workspace, family, values, version):
    """An approved description format for a configured family at a knowledge version, rendered, or None."""
    for item in snapshot(workspace, version):
        if item["kind"] == "description" and item["family"] == family and item["payload"].get("short"):
            text = item["payload"]["short"]
            for key, value in values.items():
                text = text.replace("{" + key + "}", value if value not in ("?", "N/A") else "")
            return re.sub(r"\s+", " ", text).strip()
    return None


def sentence(item):
    from .learning import family_label, field_label
    payload = item.payload if hasattr(item, "payload") else item["payload"]
    kind = item.kind if hasattr(item, "kind") else item["kind"]
    key = item.key if hasattr(item, "key") else item["key"]
    family = item.family if hasattr(item, "family") else item["family"]
    if kind == "alias":
        return f"“{key}” means {payload['field'].replace('_', ' ')} {', '.join(payload['values'])}."
    if kind == "term":
        field = field_label(family, payload.get("field", "classification")).capitalize() if family else "Classification"
        return f"{field} is written “{payload['preferred']}” (not {', '.join(payload['variants'])})."
    if kind == "code":
        return f"{family_label(family) if family else 'Product'} codes follow {payload['example']}."
    if kind == "relation":
        return (f"{family_label(family)} records with {field_label(family, payload['if_field'])} {payload['if_value']} "
                f"use {field_label(family, payload['then_field'])} {payload['then_value']} "
                f"({payload['support']} of {payload['total']}). Advisory check only.")
    return f"Short description format: {payload.get('short', DEFAULT_TEMPLATES['short'])}."


# Learning -----------------------------------------------------------------------------------

def _released(workspace):
    from .catalogue import released_revisions
    return released_revisions(workspace)


@transaction.atomic
def analyse(user, workspace):
    """Propose conventions found in approved records and approved corrections, for every family
    (desk/learning.py). Returns the new proposals; findings already proposed or active are skipped."""
    access.require(user, workspace, "propose_knowledge")
    from . import learning
    created = []
    for found in learning.findings(workspace):
        item = _propose_once(user, workspace, found["kind"], found["key"], found["family"], found["payload"],
                             "analysis", found["evidence"], found["support"], found["exceptions"], found["reason"])
        if item:
            created.append(item)
    return created


def unmatched_searches(workspace, limit=10):
    """Words employees searched for that DataDesk didn't recognise (candidates for an alias)."""
    counts = Counter()
    for data in Message.objects.filter(conversation__workspace_id=workspace, author="assistant",
                                       data__has_key="unmatched").values_list("data", flat=True)[:2000]:
        counts.update(w.lower() for w in data.get("unmatched", []))
    known = {_normal(i.key) for i in KnowledgeItem.objects.filter(workspace_id=workspace, kind="alias",
                                                                   status__in=("proposed", "active"))}
    return [(w, n) for w, n in counts.most_common(limit * 2) if _normal(w) not in known][:limit]


def _propose_once(user, workspace, kind, key, family, payload, origin, evidence, support, exceptions, reason):
    exists = KnowledgeItem.objects.filter(workspace_id=workspace, kind=kind, key=key, family=family,
                                          status__in=("proposed", "active")).exists()
    if exists:
        return None
    return KnowledgeItem.objects.create(workspace_id=workspace, kind=kind, key=key, family=family, payload=payload,
                                        origin=origin, evidence=evidence, support=support, exceptions=exceptions,
                                        proposed_by=user, reason=reason[:300])


def validate_template(text, field_name, family=""):
    if not isinstance(text, str) or not 0 < len(text) <= 120:
        raise ValidationError(f"The {field_name} format must be 1 to 120 characters.")
    names = set(re.findall(r"{([^{}]*)}", text))
    stray = re.sub(r"{[a-z_]+}", "", text)
    if family and family not in FAMILY_WORDS:
        from . import families
        public = {f["key"] for f in (families.spec(family) or {"fields": []})["fields"] if f["access"] == "public"}
        if names - public - {"label"} or "{" in stray or "}" in stray:
            raise ValidationError("Use only {label} and this family's customer-visible fields: "
                                  + ", ".join("{" + k + "}" for k in sorted(public)) + ".")
        if not names & public:
            raise ValidationError("A description format must include at least one product field.")
        return text
    if names - PLACEHOLDERS or "{" in stray or "}" in stray:
        raise ValidationError("Use only {family}, {classification}, {grade} and {nominal} in description formats.")
    if "{grade}" not in text and "{nominal}" not in text:
        raise ValidationError("A description format must include the grade or the nominal size.")
    return text


def _families(workspace):
    from .families import workspace_families
    return {key for key, _label in workspace_families(workspace)}


@transaction.atomic
def propose(user, workspace, kind, key, family="", payload=None, reason=""):
    """An employee proposal: a search alias or a description format. It has no effect until approved."""
    access.require(user, workspace, "propose_knowledge")
    if family and family not in _families(workspace):
        raise ValidationError("Choose a product family.")
    payload = payload or {}
    if kind == "alias":
        key = key.strip().lower()
        if not re.fullmatch(r"[a-zà-ž][a-zà-ž' -]{1,30}", key):
            raise ValidationError("A search term is one or two ordinary words.")
        if payload.get("field") not in ("grade", "classification"):
            raise ValidationError("Choose whether the term means a grade or a classification.")
        values = [v for v in payload.get("values", []) if isinstance(v, str) and v.strip()]
        from .catalogue import facets
        known = set(facets(_released(workspace))[payload["field"]])
        unknown = [v for v in values if v not in known]
        if not values or unknown:
            raise ValidationError("Choose values that exist in approved records"
                                  + (f" ({', '.join(unknown)} not found)." if unknown else "."))
        payload = {"field": payload["field"], "values": values}
        evidence = [{"value": v} for v in values]
        support = len(values)
    elif kind == "description":
        if family and family not in FAMILY_WORDS:
            short = validate_template(payload.get("short", ""), "short", family)
            payload = {"short": short, "long": validate_template(payload.get("long") or short, "long", family)}
        else:
            payload = {"short": validate_template(payload.get("short", ""), "short"),
                       "long": validate_template(payload.get("long", ""), "long")}
        key = key or f"{family or 'all'} descriptions"
        evidence, support = [], 0
    else:
        raise ValidationError("Choose a supported kind of knowledge.")
    existing = KnowledgeItem.objects.filter(workspace_id=workspace, kind=kind, key=key, family=family,
                                            status="active").first()
    item = KnowledgeItem.objects.create(workspace_id=workspace, kind=kind, key=key, family=family, payload=payload,
                                        origin="employee", evidence=evidence, support=support, proposed_by=user,
                                        reason=(reason or "Proposed by an employee.")[:300],
                                        supersedes=existing, version=(existing.version + 1) if existing else 1)
    return item


@transaction.atomic
def propose_learned_description(user, workspace, family, template, support, total, examples, column):
    """A description format DataDesk inferred from an imported workbook (onboarding). Proposed only."""
    access.require(user, workspace, "propose_knowledge")
    if family not in _families(workspace) or family in FAMILY_WORDS:
        raise ValidationError("Choose a configured product family.")
    template = validate_template(template, "short", family)
    key = f"{family} descriptions"
    if KnowledgeItem.objects.filter(workspace_id=workspace, kind="description", family=family, status="proposed").exists():
        raise ValidationError("A description format for this family is already waiting for approval.")
    existing = KnowledgeItem.objects.filter(workspace_id=workspace, kind="description", key=key, family=family,
                                            status="active").first()
    return KnowledgeItem.objects.create(
        workspace_id=workspace, kind="description", key=key, family=family,
        payload={"short": template, "long": template}, origin="workbook",
        evidence=[{"value": f"{e['code']}: {e['text']}"} for e in examples[:8]], support=support,
        proposed_by=user, supersedes=existing, version=(existing.version + 1) if existing else 1,
        reason=(f"{support} of {total} rows in the imported workbook's “{column}” column follow this format. "
                f"The imported records are not yet verified.")[:300])


@transaction.atomic
def revise(user, workspace, item_id, preferred="", reason=""):
    """Propose a revised version of an active preferred-wording item (choose another spelling as
    preferred). The active version stays in use until someone else approves the revision."""
    access.require(user, workspace, "propose_knowledge")
    try:
        current = KnowledgeItem.objects.select_for_update().get(pk=item_id, workspace_id=workspace, status="active")
    except (KnowledgeItem.DoesNotExist, ValueError):
        raise PermissionDenied() from None
    if current.kind != "term":
        raise ValidationError("Only preferred wording can be revised here; retire other conventions instead.")
    spellings = [current.payload["preferred"], *current.payload["variants"]]
    if preferred not in spellings or preferred == current.payload["preferred"]:
        raise ValidationError("Choose one of the other recorded spellings.")
    if KnowledgeItem.objects.filter(workspace_id=workspace, supersedes=current, status="proposed").exists():
        raise ValidationError("A revision of this convention is already waiting for approval.")
    payload = {**current.payload, "preferred": preferred, "variants": sorted(v for v in spellings if v != preferred)}
    return KnowledgeItem.objects.create(
        workspace_id=workspace, kind="term", key=preferred, family=current.family, payload=payload,
        origin="employee", evidence=current.evidence, support=current.support, exceptions=current.exceptions,
        proposed_by=user, supersedes=current, version=current.version + 1,
        reason=(reason or f"Revision: write “{preferred}” instead of “{current.payload['preferred']}”.")[:300])


# Decisions ----------------------------------------------------------------------------------

def _snapshot_now(workspace):
    return [{"id": i.pk, "kind": i.kind, "key": i.key, "family": i.family, "payload": i.payload,
             "version": i.version} for i in active(workspace)]


def _new_version(user, workspace, change):
    number = current_version(workspace) + 1
    return KnowledgeVersion.objects.create(workspace_id=workspace, number=number, snapshot=_snapshot_now(workspace),
                                           actor=user, change=change[:200])


def _lock(workspace, item_id):
    try:
        return KnowledgeItem.objects.select_for_update().get(pk=item_id, workspace_id=workspace)
    except (KnowledgeItem.DoesNotExist, ValueError):
        raise PermissionDenied() from None


@transaction.atomic
def approve(user, workspace, item_id):
    access.require(user, workspace, "approve_knowledge")
    item = _lock(workspace, item_id)
    if item.status != "proposed":
        raise ValidationError("Only a proposed item can be approved.")
    if item.proposed_by_id == user.pk:
        raise ValidationError("Someone other than the proposer must approve this.")
    now = timezone.now()
    if item.supersedes_id:
        KnowledgeItem.objects.filter(pk=item.supersedes_id, status="active").update(
            status="retired", retired_by=user, retired_at=now)
    clash = KnowledgeItem.objects.filter(workspace_id=workspace, kind=item.kind, key=item.key, family=item.family,
                                         status="active").exclude(pk=item.pk)
    clash.update(status="retired", retired_by=user, retired_at=now)
    item.status, item.decided_by, item.decided_at = "active", user, now
    item.save(update_fields=["status", "decided_by", "decided_at"])
    return _new_version(user, workspace, f"Approved {KIND_NAMES[item.kind].lower()} “{item.key}”")


@transaction.atomic
def reject(user, workspace, item_id, reason=""):
    access.require(user, workspace, "approve_knowledge")
    item = _lock(workspace, item_id)
    if item.status != "proposed":
        raise ValidationError("Only a proposed item can be rejected.")
    if item.proposed_by_id == user.pk:
        raise ValidationError("Someone other than the proposer must decide this.")
    item.status, item.decided_by, item.decided_at = "rejected", user, timezone.now()
    if reason:
        item.reason = (item.reason + " Rejected: " + reason)[:300]
    item.save(update_fields=["status", "decided_by", "decided_at", "reason"])
    return item


@transaction.atomic
def retire(user, workspace, item_id):
    access.require(user, workspace, "approve_knowledge")
    item = _lock(workspace, item_id)
    if item.status != "active":
        raise ValidationError("Only active knowledge can be retired.")
    item.status, item.retired_by, item.retired_at = "retired", user, timezone.now()
    item.save(update_fields=["status", "retired_by", "retired_at"])
    return _new_version(user, workspace, f"Retired {KIND_NAMES[item.kind].lower()} “{item.key}”")


@transaction.atomic
def rollback(user, workspace, number):
    """Make an earlier version's active set current again. History is kept; nothing is deleted."""
    access.require(user, workspace, "approve_knowledge")
    if not 0 <= number < current_version(workspace):
        raise ValidationError("Choose an earlier knowledge version.")
    wanted = {entry["id"] for entry in snapshot(workspace, number)}
    now = timezone.now()
    KnowledgeItem.objects.filter(workspace_id=workspace, status="active").exclude(pk__in=wanted).update(
        status="retired", retired_by=user, retired_at=now)
    KnowledgeItem.objects.filter(workspace_id=workspace, pk__in=wanted).update(status="active", retired_by=None,
                                                                               retired_at=None)
    return _new_version(user, workspace, f"Rolled back to version {number}")


def history(workspace, limit=20):
    return list(KnowledgeVersion.objects.filter(workspace_id=workspace).select_related("actor")
                .order_by("-number")[:limit])
