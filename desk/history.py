from django.shortcuts import get_object_or_404

from . import services
from .views import LABELS, page, scoped


@scoped(["GET"])
def released_snapshot(request, workspace, item_id, number):
    """Only explicitly approved snapshots from the currently supported policy are readable."""
    revision = get_object_or_404(
        services.eligible_revisions().select_related("item", "approval"),
        item__workspace_id=workspace, item_id=item_id, number=number,
    )
    item = revision.item
    allowed = services._fields(request.desk_role, item.family)
    from . import families
    labels = {**LABELS, **families.labels(item.family)}
    facts = [(labels.get(key, key), revision.facts[key]) for key in allowed if key in revision.facts]
    return page(request, "snapshot", {
        "item": item, "revision_number": services.revision_no(item.pk, revision.number), "approved_at": revision.approval.created, "facts": facts,
    })

