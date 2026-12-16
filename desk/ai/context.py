"""Local retrieval and context projection for the synthetic pilot ("extracted" disclosure mode).

Everything here runs inside DataDesk before any provider request:

1. The current and recent employee messages are reduced to extracted claims (`extract.py`).
2. Named identifiers are resolved locally against the workspace catalogue. Only the latest
   approved revision of a product can become a reference.
3. Numeric search hints run through the existing similarity ranking (`catalogue.similar`).
4. The draft, its open issues and any pending suggestions are projected to permitted fields.

The provider receives a bounded, minimal projection and result handles. It never receives raw
employee text, drawing or supplier values, notes, costs, descriptions or restricted fields.
Similarity is labelled as similarity: the model is told it does not establish interchangeability.
"""
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from .. import catalogue, services
from ..models import Item
from .disclosure import EXTERNAL_FIELDS, MANUAL, approved_record, copied_values, family_schema
from .extract import canonical, extract, field_of, wire_claims

MAX_REFERENCES = 6
REFERENCE_ROLES = ("reference", "compare", "mention")


def _number(value):
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError):
        return None


class Builder:
    def __init__(self, ctx, message, profile, history_limit):
        self.ctx = ctx
        self.message = message
        self.profile = profile
        self.conversation = message.conversation
        self.current = extract(message.text)
        self.earlier = list(self.conversation.messages.filter(author="employee", pk__lt=message.pk)
                            .order_by("-pk")[:history_limit])
        self.issued = {}
        self.handles = {key: (message, key) for key in wire_claims(self.current)}
        self.references = []
        self.lookups = []

    def build(self, draft, instructions, output_limit, target):
        history = []
        earlier_extractions = []
        for old in reversed(self.earlier):
            extraction = extract(old.text)
            earlier_extractions.insert(0, extraction)
            claims = {}
            for key, claim in wire_claims(extraction).items():
                handle = f"h{old.pk}_{key}"
                self.handles[handle] = (old, key)
                claims[handle] = {"id": handle, "value": claim["value"]}
            history.append({"text": canonical(extraction), "claims": claims})
        pending = self.conversation.proposals.filter(status="pending").select_related("reference__item").order_by("pk")
        create = next((p for p in reversed(pending) if p.kind == "create"), None)
        family = self._family(draft, create, earlier_extractions)

        names = []
        for extraction in (self.current, *earlier_extractions):
            names += [c["value"] for key, c in extraction["claims"].items() if field_of(key) in REFERENCE_ROLES]
        if create and create.reference_id:
            names.append(create.reference.item.material_id)
        for name in dict.fromkeys(names):
            if len(self.references) + len(self.lookups) >= MAX_REFERENCES:
                break
            self._named(name)
        search = self._search(family)

        request = {
            "protocol": "datadesk-provider-v1", "mode": "extracted", "instructions": instructions,
            "request": {"text": canonical(self.current), "claims": wire_claims(self.current),
                        "notes": self.current["notes"]},
            "history": history,
            "target": {"id": target, **self._draft(draft)},
            "pending": self._pending(pending, create),
            "references": self.references,
            "lookups": self.lookups,
            "tools": [], "output_token_limit": output_limit, "results": [],
        }
        if search is not None:
            request["search"] = search
        if family:
            from .tools import get_approved_rules
            request["family_schema"] = family_schema(family)
            request["rules"] = get_approved_rules(self.ctx, family)["rules"]
        return request

    def _family(self, draft, create, earlier):
        if draft:
            return draft["family"]
        if "family" in self.current["claims"]:
            return self.current["claims"]["family"]["value"]
        if create:
            return create.family
        for extraction in earlier:
            if "family" in extraction["claims"]:
                return extraction["claims"]["family"]["value"]
        return None

    def _issue(self, source, match, **extra):
        handle = uuid4().hex
        facts = copied_values(self.ctx, source)
        allowed = services._fields(self.ctx.role, source.item.family)
        dimensions = {k: source.facts[k] for k in EXTERNAL_FIELDS
                      if k not in facts and k in allowed and source.facts.get(k, "") not in services.EMPTY}
        self.issued[handle] = {"kind": "approved", "product": str(source.item_id), "revision": source.number,
                               "family": source.item.family, "facts": facts,
                               "material_id": source.item.material_id}
        self.references.append({"result": handle, "material_id": source.item.material_id,
                                "family": source.item.family, "revision": source.number, "match": match,
                                "reusable": facts, "dimensions": dimensions, **extra})

    def _named(self, name):
        if any(r["material_id"] == name for r in self.references):
            return
        item = Item.objects.filter(workspace_id=self.ctx.workspace, material_id=name).first()
        source = approved_record(self.ctx, self.profile, str(item.pk)) if item else None
        if source is None:
            self.lookups.append({"material_id": name, "found": item is not None, "approved": False})
        else:
            self._issue(source, "named by employee")

    def _search(self, family):
        hint = self.current["search"]
        if not hint:
            return None
        low, high = _number(hint.get("nominal_min")), _number(hint.get("nominal_max"))
        near = _number(hint.get("near"))
        centre = near if near is not None else (low + high) / 2 if low is not None and high is not None else None
        if centre is None:
            return None
        families = [family] if family else list(services.FAMILIES)
        found = 0
        for fam in families:
            for row in catalogue.similar(self.ctx.user, self.ctx.workspace, fam, {"nominal_mm": str(centre)}, limit=5):
                if any(r["material_id"] == row["material_id"] for r in self.references):
                    continue
                source = approved_record(self.ctx, self.profile, str(row["id"]))
                nominal = _number(source.facts.get("nominal_mm")) if source else None
                if source is None or nominal is None:
                    continue
                if low is not None and not low <= nominal <= high:
                    continue
                if near is not None and abs(nominal - near) > max(Decimal(3), near * Decimal("0.2")):
                    continue
                self._issue(source, "similar by nominal diameter",
                            nominal_gap_mm=str(abs(nominal - centre).normalize()))
                found += 1
        return {"filters": {k: v for k, v in hint.items()}, "approved_matches": found,
                "note": "Similar dimensions do not establish technical interchangeability."}

    def _draft(self, draft):
        if not draft:
            return {}
        item = Item.objects.get(pk=draft["id"], workspace_id=self.ctx.workspace)
        revision = item.revisions.get(number=draft["number"])
        family = item.family
        allowed = services._fields(self.ctx.role, family)
        values = {k: revision.facts[k] for k in EXTERNAL_FIELDS
                  if k in allowed and revision.facts.get(k, "") not in ("",)}
        issues = [{"field": i["field"], "kind": i["kind"]}
                  for i in services.assess(family, {k: v for k, v in revision.facts.items() if k in allowed},
                                           revision.verified)]
        local = {k: ("supplied locally" if revision.facts.get(k, "") not in services.EMPTY else "missing")
                 for k in MANUAL[family]}
        return {"family": family, "number": draft["number"], "status": draft["status"],
                "material_id": item.material_id, "values": values, "issues": issues, "local_fields": local,
                "verified": revision.verified}

    @staticmethod
    def _pending(pending, create):
        fields = [{"field": p.field, "value": "(local value)" if p.source.get("local") else p.value}
                  for p in pending if p.kind == "field"]
        if create is None and not fields:
            return {}
        result = {"fields": fields}
        if create is not None:
            result["create"] = {"material_id": create.value, "family": create.family,
                                "reference": create.reference.item.material_id if create.reference_id else None}
        return result
