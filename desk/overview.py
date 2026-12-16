"""Role-aware work summaries. Every count and row comes from data the caller may already open."""
from django.db.models import F, Count, Exists, Max, OuterRef, Q

from . import services
from . import families
from .catalogue import details, visible_revisions
from .models import Audit, Export, Item, Revision

PUBLISHER_EVENTS = ("approved", "exported", "downloaded", "reconciled")


def activity(user, workspace, limit=50):
    role = services.role_for(user, workspace)
    events = Audit.objects.filter(item__workspace_id=workspace).select_related("item", "actor")
    if services.public_view(role):
        # Only events about revisions the publisher can open, and only release-related kinds.
        # Approvals of released revisions, plus the publisher's own export work. Other users'
        # exports and downloads (including internal ones) are not shown.
        events = events.filter(kind__in=PUBLISHER_EVENTS).filter(Q(kind="approved") | Q(actor=user)).filter(Exists(
            services.eligible_revisions().filter(item_id=OuterRef("item_id"), number=OuterRef("number"))))
    return [{
        "kind": e.kind, "number": e.number, "created": e.created, "actor": e.actor.get_username(),
        "item_id": e.item_id, "material_id": e.item.material_id,
        "correction": "" if services.public_view(role) else e.correction,
    } for e in events.order_by("-created", "-pk")[:limit]]


def in_words(role, family, facts, names):
    """"Compact rod seal · PT-B · 60 × 75 × 8 mm": what a row is about, from fields this person may see."""
    kind = [facts.get("classification"), facts.get("grade")] if family in families.BUILT_IN else [names.get(family, family)]
    return " · ".join(x for x in (*kind, details(role, family, facts)) if x and x not in ("?", "N/A")) or names.get(family, family)


def review_queue(user, workspace, limit=100):
    """Revisions awaiting a decision, flagged by whether this user may decide them."""
    role = services.role_for(user, workspace)
    if services.public_view(role):
        return []
    # Session 17: newest submissions first, so fresh work is never hidden behind the display limit.
    items = (Item.objects.filter(workspace_id=workspace, status="review")
             .annotate(last_approved=Max("revisions__number", filter=Q(revisions__approval__isnull=False)),
                       last_submitted=Max("events__created", filter=Q(events__kind="submitted")))
             .order_by(F("last_submitted").desc(nulls_last=True), "material_id")[:limit])
    rows, names = [], dict(families.workspace_families(workspace))
    facts = {r.item_id: r.facts for r in Revision.objects.filter(item__in=list(items), number=F("item__number"))}
    for item in items:
        start = item.last_approved or 0
        submitted = item.events.filter(kind="submitted", number=item.number).order_by("-pk").first()
        involved = (item.revisions.filter(number__gt=start, actor=user).exists()
                    or item.events.filter(number__gt=start, kind="submitted", actor=user).exists())
        rows.append({
            "id": item.pk, "material_id": item.material_id, "family": item.family, "number": item.number,
            "details": in_words(role, item.family, facts.get(item.pk, {}), names),
            "submitted_by": submitted.actor.get_username() if submitted else "",
            "submitted": submitted.created if submitted else None,
            "can_decide": "approve" in services.caps_of(role) and not involved,
            "reason": "" if "approve" not in services.caps_of(role) or not involved else "You contributed to this revision",
        })
    return rows


def worklist(user, workspace, statuses, limit=10):
    role, revs = visible_revisions(user, workspace)
    if services.public_view(role):
        return []
    rows = revs.filter(item__status__in=statuses).order_by("-created")[:limit]
    return [{"id": r.item_id, "material_id": r.item.material_id, "family": r.item.family,
             "number": r.number, "status": r.item.status, "issues": len(r.issues), "updated": r.created}
            for r in rows]


def pending_exports(user, workspace, limit=20):
    role = services.role_for(user, workspace)
    if "export" not in services.caps_of(role):
        return []
    exports = services.eligible_exports(workspace).filter(reconciled=False).select_related("approval__revision__item", "profile")
    if "export_internal" not in services.caps_of(role):
        exports = exports.filter(audience="customer")
    # Continuation: exports made with this workspace's versioned profiles wait for reconciliation too.
    listed = [e for e in exports.order_by("-created") if e.profile_version == services.PROFILE or (
        e.profile_id and e.profile.workspace_id == workspace and e.profile_version == e.profile.label)]
    return [{"id": e.pk, "audience": e.audience, "created": e.created,
             "item_id": e.approval.revision.item_id, "material_id": e.approval.revision.item.material_id,
             "number": e.approval.revision.number} for e in listed[:limit]]


def summary(user, workspace):
    role, revs = visible_revisions(user, workspace)
    if services.public_view(role):
        counts = {"approved": revs.count()}
        names = dict(families.workspace_families(workspace))
        newest = [{"id": r.item_id, "material_id": r.item.material_id, "text": in_words(role, r.item.family, r.facts, names)}
                  for r in revs.order_by("-created", "-pk")[:8]]
    else:
        counts = dict(Item.objects.filter(workspace_id=workspace).values_list("status")
                      .annotate(n=Count("pk")).values_list("status", "n"))
    data = {
        "role": role, "newest": newest if services.public_view(role) else [],
        "counts": {k: counts.get(k, 0) for k in ("historical", "draft", "review", "returned", "approved")},
        "total": sum(counts.values()),
        "pending_exports": pending_exports(user, workspace, limit=5),
        "recent": activity(user, workspace, limit=8),
    }
    if "edit" in services.caps_of(role):
        data["attention"] = worklist(user, workspace, ("returned", "draft"), limit=6)
    if services.caps_of(role) & {"approve", "approve_knowledge"}:
        data["queue"] = review_queue(user, workspace, limit=6)
    return data
