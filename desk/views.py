from functools import wraps
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse, HttpResponseNotAllowed, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import access, catalogue, families, overview, services
from .contract import HEADERS
from .ai import orchestrator, proposals
from .ai.extract import canonical, extract
from .ai.providers import AIConfig, ProviderUnavailable, get_provider
from .models import (ImportBatch, Item, Membership, Message, ProductIssue, ProductRelation, Proposal, Retirement,
                     Workspace)

FAMILIES = {"rod": "Manufactured rod seal", "gasket": "Purchased gasket"}
ROLE_LABELS = {"owner": "Owner", "employee": "Employee", "operator": "Product data", "reviewer": "Reviewer",
               "publisher": "Export only", "steward": "Data steward"}
LABELS = {
    "material_id": "Product code", "family": "Product family",
    "classification": "Classification", "grade": "Material grade", "nominal_mm": "Nominal diameter (mm)",
    "outer_mm": "Outer diameter (mm)", "width_mm": "Width (mm)", "drawing": "Drawing reference",
    "drawing_rev": "Drawing revision", "supplier": "Supplier reference", "pack": "Pack quantity",
    "notes": "Internal notes", "cost": "Internal cost",
}
HELP = {
    "classification": "Catalogue classification. May be copied from an approved reference.",
    "grade": "Exact material grade code. May be copied from an approved reference.",
    "nominal_mm": "Millimetres, up to three decimal places. Exact spelling is kept.",
    "outer_mm": "Millimetres. Must exceed the nominal diameter.",
    "width_mm": "Millimetres, up to three decimal places.",
    "drawing": "Required together with the drawing revision.",
    "drawing_rev": "Revision of the drawing reference above.",
    "supplier": "The supplier's reference for this purchased part.",
    "pack": "Whole units per pack, 1 to 999999.",
    "notes": "Internal only. Never in customer output.",
    "cost": "Restricted: steward and reviewer only. NZD, up to two decimals.",
}
GROUPS = (
    ("Identification", ("classification", "grade")),
    ("Dimensions", ("nominal_mm", "outer_mm", "width_mm")),
    ("Manufacturing", ("drawing", "drawing_rev")),
    ("Purchasing", ("supplier", "pack")),
    ("Internal and commercial", ("notes", "cost")),
)
KIND_LABELS = {"missing": "Missing", "unknown": "Unknown", "not_applicable": "Marked N/A", "incompatible": "Not applicable",
               "conflict": "Conflict", "length": "Too long", "unverified": "Unverified",
               "same_description": "Same customer description", "technical_duplicate": "Possible duplicate"}
# Capabilities required by each group of views (see desk/access.py).
EDIT_ROLES = {"edit"}
EXPORT_ROLES = {"export"}
REVIEW = {"approve"}
IMPORT = {"import"}
CATALOGUE_KEYS = {"q", "family", "classification", "grade", "status", "nominal_min", "nominal_max", "nominal_mm",
                  "sort", "page", "lifecycle"}


def scoped(methods, roles=None, section=""):
    def decorate(view):
        @never_cache
        @login_required
        @wraps(view)
        def wrapped(request, workspace, *args, **kwargs):
            if request.method not in methods:
                return HttpResponseNotAllowed(methods)
            role = services.role_for(request.user, workspace)
            if roles and not set(roles) & services.caps_of(role):
                raise PermissionDenied
            request.desk_role = role
            request.desk_workspace = workspace
            request.desk_section = section
            try:
                return view(request, workspace, *args, **kwargs)
            except ValidationError as exc:
                back = _same_site_referrer(request)
                if request.method == "POST" and back:
                    # Session 13: show the problem on the page the employee was using, with their place kept.
                    for problem in exc.messages:
                        messages.error(request, f"Not saved: {problem}")
                    return redirect(back)
                return page(request, "error", {"problems": exc.messages, "item_id": kwargs.get("item_id"),
                                               "back": back}, status=400)
        return wrapped
    return decorate


def page(request, template, context=None, status=200):
    role = getattr(request, "desk_role", None)
    workspace = getattr(request, "desk_workspace", None)
    shell = {}
    if workspace is not None:
        shell = {
            "workspace_name": Workspace.objects.filter(pk=workspace).values_list("name", flat=True).first(),
            "review_count": (Item.objects.filter(workspace_id=workspace, status="review").count()
                             if services.caps_of(role) & {"approve", "approve_knowledge"} else 0),
            "section": getattr(request, "desk_section", ""),
            "ai_mode": _provider_status()["mode"] if "edit" in services.caps_of(role) else "",
        }
    caps = services.caps_of(role) if role else frozenset()
    family_choices = dict(FAMILIES)
    if workspace is not None:
        family_choices = dict(families.workspace_families(workspace))
    return render(request, f"desk/{template}.html", {
        "workspace": workspace, "role": role, "caps": caps, "public_only": bool(role) and services.public_view(role),
        "can_edit": "edit" in caps, "can_import": "import" in caps,
        "can_review": "approve" in caps, "can_export": "export" in caps,
        "can_export_internal": "export_internal" in caps, "can_knowledge": bool(caps & {"propose_knowledge",
                                                                                    "approve_knowledge"}),
        "can_manage": "manage" in caps, "role_label": ROLE_LABELS.get(role, str(role).title()),
        "families": family_choices, **shell, **(context or {}),
    }, status=status)


def positive_number(data, key="number"):
    try:
        value = int(data.get(key, ""))
        if not 0 < value < 2**31:
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ValidationError("Reload the product to get its current revision.") from None


def checked_keys(data, permitted, repeated=()):
    """Only expected fields, each once; `repeated` names fields sent once per ticked box (Session 31: verify)."""
    if any(k not in permitted or (len(data.getlist(k)) != 1 and k not in repeated) for k in data if k != "csrfmiddlewaretoken"):
        raise ValidationError("The form contains an unsupported field. Reload the page and try again.")


def _uuid(value):
    try:
        return UUID(value)
    except (TypeError, ValueError):
        raise Http404 from None


@never_cache
@login_required
@require_GET
def home(request):
    memberships = list(access.memberships(request.user).select_related("workspace").order_by("workspace__name"))
    if not memberships:
        raise PermissionDenied
    if len(memberships) == 1:
        workspace = memberships[0].workspace_id
        # Bookmarked catalogue searches keep working. Address parameters that are not catalogue
        # filters or product fields (a sign-in "next" value, browser or link-tracking parameters)
        # are ignored rather than treated as a submitted form.
        if any(key in CATALOGUE_KEYS or key in HEADERS for key in request.GET):
            return catalogue_view(request, workspace)
        return overview_view(request, workspace)
    return render(request, "desk/workspaces.html", {"memberships": memberships})


@scoped(["GET"], section="overview")
def overview_view(request, workspace):
    provider = _provider_status()
    return page(request, "overview", {"data": overview.summary(request.user, workspace), "examples": _examples(provider, workspace)})


@scoped(["GET"], section="catalogue")
def catalogue_view(request, workspace):
    # Product field names that are not filters (for example a restricted field) and repeated
    # filters are rejected. Other unknown address parameters are ignored: they cannot reach a query.
    if any((key in HEADERS and key not in CATALOGUE_KEYS) or (key in CATALOGUE_KEYS and len(request.GET.getlist(key)) != 1)
           for key in request.GET):
        raise ValidationError("The search contains an unsupported filter. Clear the filters and try again.")
    get = {key: request.GET.get(key, "").strip() for key in CATALOGUE_KEYS}
    if get["nominal_mm"]:
        get["nominal_min"] = get["nominal_max"] = get["nominal_mm"]
    try:
        number = int(get["page"] or 1)
    except ValueError:
        number = 1
    extra = {key: request.GET.get(key, "").strip() for key in request.GET if key.startswith(("v_", "min_", "max_")) and get["family"]}
    values = {key[2:]: value for key, value in extra.items() if key.startswith("v_") and value}
    ranges = {key: (extra.get("min_" + key, ""), extra.get("max_" + key, "")) for key in {k[4:] for k, v in extra.items() if k[:4] in (
        "min_", "max_") and v}}
    query = catalogue.CatalogueQuery(
        values=values, ranges=ranges, q=get["q"], family=get["family"], classification=get["classification"], grade=get["grade"],
        status=get["status"], nominal_min=get["nominal_min"], nominal_max=get["nominal_max"], sort=get["sort"],
        page=max(number, 1), lifecycle=get["lifecycle"])
    found = catalogue.search(request.user, workspace, query)
    params = QueryDict(mutable=True)
    params.update({k: v for k, v in get.items() if v and k != "page"})
    params.update({k: v for k, v in extra.items() if v})
    return page(request, "catalogue", {
        "found": found, "query": query, "querystring": params.urlencode(), "statuses": catalogue.STATUSES,
        "filtered": bool(values or ranges) or any(get[k] for k in ("q", "family", "classification", "grade", "status", "nominal_min", "nominal_max",
                                         "lifecycle")),
    })


@scoped(["GET"], section="catalogue")
def compare_view(request, workspace):
    if set(request.GET) - {"ids"}:
        raise ValidationError("The comparison link contains an unsupported field.")
    ids = [_uuid(v) for v in request.GET.getlist("ids")]
    if len(set(ids)) < 2:
        # Session 21: opening Compare without a selection explains how to choose products instead of an error.
        return page(request, "compare", {"result": None, "chosen": len(set(ids))})
    result = catalogue.compare(request.user, workspace, ids)
    labels = {}
    for family in {p["family"] for p in result["products"]} - set(FAMILIES):
        labels.update(families.labels(family))          # Session 27: "Thread size", not "thread"
    for row in result["rows"]:
        row["label"] = LABELS.get(row["field"]) or labels.get(row["field"], row["field"])
    return page(request, "compare", {"result": result})


@scoped(["GET"], section="queue")
def queue_view(request, workspace):
    if services.public_view(request.desk_role):
        raise PermissionDenied
    return page(request, "queue", {
        "queue": overview.review_queue(request.user, workspace),
        "queue_total": Item.objects.filter(workspace_id=workspace, status="review").count(),
        "returned": overview.worklist(request.user, workspace, ("returned",), limit=50),
        "drafts": overview.worklist(request.user, workspace, ("draft",), limit=50),
        "historical": overview.worklist(request.user, workspace, ("historical",), limit=50),
        # Session 23: governance decisions waiting for someone (approvers decide; requesters only see their own).
        "retirements": Retirement.objects.filter(workspace_id=workspace, status="requested")
        .select_related("item", "requested_by").order_by("created")[:50],
        "relations": ProductRelation.objects.filter(workspace_id=workspace, status="proposed")
        .select_related("item", "other", "proposed_by").order_by("created")[:50],
        "blocking_issues": ProductIssue.objects.filter(workspace_id=workspace, severity="blocking",
                                                       status__in=ProductIssue.OPEN_STATES)
        .select_related("item", "assignee").order_by("created")[:50],
    })


@scoped(["GET"], section="activity")
def activity_view(request, workspace):
    return page(request, "activity", {"events": overview.activity(request.user, workspace, limit=100)})


@scoped(["GET"], EXPORT_ROLES, section="transfers")
def transfers_view(request, workspace):
    batches = []
    if "import" in services.caps_of(request.desk_role):
        batches = list(ImportBatch.objects.filter(workspace_id=workspace).order_by("-created")
                       .values("id", "status", "created", "sha256")[:20])
    return page(request, "transfers", {
        "batches": batches, "pending": overview.pending_exports(request.user, workspace, limit=50),
    })


def families_of(workspace):
    return [key for key, _label in families.workspace_families(workspace)]


@scoped(["GET", "POST"], EDIT_ROLES, section="new")
def new(request, workspace):
    data = request.POST if request.method == "POST" else request.GET
    reference = data.get("reference", "")
    source = None
    if reference:
        source = services.detail(request.user, workspace, _uuid(reference))
        if not source["released_number"]:
            raise ValidationError("Choose a product that has an approved revision.")
    if request.method == "POST":
        checked_keys(data, {"material_id", "family", "reference", "reference_number"})
        try:
            item = services.create(request.user, workspace, data.get("material_id", ""), data.get("family", ""), reference_id=reference or None,
                                   reference_number=positive_number(data, "reference_number") if reference else None)
        except ValidationError as exc:
            # Keep what the employee typed so a duplicate or invalid identifier is easy to correct.
            return page(request, "new", {"source": source, "problems": exc.messages,
                                         "entered": {"material_id": data.get("material_id", ""), "family": data.get("family", "")}}, status=400)
        messages.success(request, "Draft created.")
        return redirect("item", workspace, item.pk)
    from . import learning
    patterns = {key: found for key in families_of(workspace) if (found := learning.code_suggestion(workspace, key))}
    for key, found in patterns.items():
        found["next"] = (learning.next_code(workspace, key) or {}).get("code")
    return page(request, "new", {"source": source, "entered": {"family": data.get("family", "")}, "patterns": patterns})


def editor_data(request, workspace, item_id, submitted=None, errors=None, ticked=None):
    item = services.detail(request.user, workspace, item_id)
    values = item["facts"]
    family = item["family"]
    editable = services.editable_fields(request.user, workspace, family) if "edit" in services.caps_of(request.desk_role) else ()
    configured = family not in services.FAMILIES
    labels = {**LABELS, **families.labels(family)}
    required = set(families.required(family)) if configured else set(services.COMMON) | set(services.FAMILY_FIELDS[family])
    entered = submitted or {}
    errors = errors or {}
    verified = set(item.get("verified_fields", ())) if ticked is None else set(ticked)
    fields = {key: {"key": key, "label": labels[key], "value": entered.get(key, values.get(key, "")),
                    "saved": values.get(key, ""), "source": item["evidence"].get(key, ""),
                    "error": " ".join(errors.get(key, ())), "verified": key in verified,
                    "help": HELP.get(key, "") if not configured else "", "required": key in required}
              for key in editable if key in labels}
    group_list = (("Product details", tuple(fields)),) if configured else GROUPS
    groups = [{"name": name, "fields": [fields[k] for k in keys if k in fields]} for name, keys in group_list]
    for group in groups:
        group["filled"] = any(f["value"] for f in group["fields"])
    if configured and len(fields) > 12:
        # Session 31 (D-202): a long record stays usable. Required values first, then the optional values the record
        # already holds, then the remaining optional values folded away. Each group keeps its own verify controls.
        ordered = list(fields.values())
        groups = [{"name": "Required details", "fields": [f for f in ordered if f["required"]]},
                  {"name": "Optional details in use", "fields": [f for f in ordered if not f["required"] and f["saved"]]},
                  {"name": "Other optional details", "fields": [f for f in ordered if not f["required"] and not f["saved"]],
                   "folded": True}]
        for group in groups:
            group["filled"] = any(f["value"] for f in group["fields"])
    to_verify = [f for f in fields.values() if f["saved"] not in ("", None) and f["saved"] not in services.EMPTY]
    facts = [{"label": labels[key], "value": value, "source": item["evidence"].get(key, "")}
             for key, value in values.items() if key in labels]
    for diff in item["differences"]:
        diff["label"] = labels.get(diff["field"], diff["field"])
    checks = [{**a, "label": KIND_LABELS[a["kind"]]} for a in item["assessment"]]
    conventions = []
    if not services.public_view(request.desk_role) and item["status"] in ("draft", "returned", "review"):
        from . import learning
        conventions = learning.advice(workspace, family, item["material_id"], values)
    duplicates, nearby = [], []
    if not services.public_view(request.desk_role) and item["status"] in ("draft", "returned", "review"):
        for match in catalogue.possible_duplicates(request.user, workspace, item["id"], include_near=True):
            if match["duplicate"]:
                duplicates.append(match)
            else:
                difference = match["near_duplicate"]
                nearby.append({**match, **difference, "label": labels.get(difference["field"], difference["field"]),
                               "matched": [labels.get(key, key) for key in match["matches"]]})
    from . import profiles as export_profiles
    governance = _governance(request, workspace, item, duplicates + nearby)
    for event in item.get("history", []):
        event["label"] = EVENT_LABELS.get(event["kind"], event["kind"].replace("_", " ").capitalize())
    if governance.get("retired"):
        fields = {}
    return {"item": item, "fields": list(fields.values()), "groups": [g for g in groups if g["fields"]],
            "to_verify": to_verify, "all_verified": bool(to_verify) and all(f["verified"] for f in to_verify),
            "governance": governance,
            "export_profiles": [] if governance.get("retired") else (
                export_profiles.active_for(workspace, family, "customer")
                + (export_profiles.active_for(workspace, family, "internal")
                   if "export_internal" in services.caps_of(request.desk_role) else [])),
            "facts": facts, "family_name": FAMILIES.get(family) or (families.spec(family) or {}).get("label", family), "checks": checks,
            "duplicates": duplicates, "nearby": nearby, "corrections": services.CORRECTIONS, "conventions": conventions,
            "short_over": len(item["descriptions"].get("short", "")) > 40}


EVENT_LABELS = {"retirement_requested": "Withdrawal requested", "retired": "Withdrawn", "reinstated": "Reinstated",
                "retirement_declined": "Withdrawal declined", "retirement_cancelled": "Withdrawal request cancelled",
                "issue_recorded": "Data issue recorded", "issue_updated": "Data issue updated",
                "duplicate_decided": "Duplicate decision recorded", "relation_proposed": "Relationship proposed",
                "relation_confirmed": "Relationship confirmed", "relation_ended": "Relationship ended"}


def _governance(request, workspace, item, matches):
    """Session 23: lifecycle, issues, duplicate decisions and relationships for the product page."""
    from . import lifecycle
    from .models import DuplicateDecision, Item as ItemModel, ProductIssue, ProductRelation, Retirement
    obj = ItemModel.objects.get(pk=item["id"], workspace_id=workspace)
    caps = services.caps_of(request.desk_role)
    public = services.public_view(request.desk_role)
    data = {"retired": obj.lifecycle == "retired", "notice": lifecycle.retired_notice(obj), "public": public}
    if public:
        return data
    for match in matches:
        other = ItemModel.objects.filter(pk=match["id"]).first()
        other_release = services.latest_release(other) if other else None
        if other_release is None:
            continue
        decision, current = lifecycle.standing_decision(obj, other, item["facts"], other_release.facts)
        if decision:
            match["decision"] = DuplicateDecision.DECISIONS[decision.decision]
            match["decision_current"] = current
            match["decision_note"] = decision.justification
    requests = list(obj.retirements.select_related("replacement", "requested_by", "decided_by").order_by("-created")[:5])
    issues = list(obj.data_issues.select_related("assignee").order_by("-created")[:25])
    labels = {"open": "Open", "under_review": "Under review", "resolution_proposed": "Resolution proposed",
              "resolved": "Resolved", "accepted": "Accepted exception", "closed": "Not an issue"}
    for issue in issues:
        issue.label = labels[issue.status]
    data.update({
        "requests": requests, "open_request": next((r for r in requests if r.status == "requested"), None),
        "reasons": list(Retirement.REASONS.items()), "issues": issues,
        "open_issues": [i for i in issues if i.status in ProductIssue.OPEN_STATES],
        "categories": list(ProductIssue.CATEGORIES.items()), "severities": list(ProductIssue.SEVERITIES.items()),
        "issue_labels": ProductIssue.CATEGORIES, "relations": lifecycle.relations_of(obj),
        "relation_kinds": list(ProductRelation.KINDS.items()),
        "decisions": list(obj.duplicate_decisions.select_related("other").order_by("-created")[:5]),
        "duplicate_choices": list(DuplicateDecision.DECISIONS.items()),
        "can_request": "edit" in caps or request.desk_role in services.EDITORS,
        "can_decide": "approve" in caps or request.desk_role == "reviewer",
        "user_id": request.user.pk, "released": bool(item.get("released_number")),
    })
    return data


@scoped(["POST"])
def governance(request, workspace, item_id):
    """Session 23: one endpoint for lifecycle and data-governance actions; every rule is in desk/lifecycle.py."""
    from django.contrib.auth import get_user_model
    from . import lifecycle
    action = request.POST.get("action", "")
    checked_keys(request.POST, {"action", "reason", "note", "replacement", "effective", "request", "decision",
                                "category", "severity", "field", "description", "issue", "to", "assignee", "other",
                                "kind", "relation", "justification"})
    post = request.POST
    if action == "retire_request" or action == "reinstate_request":
        lifecycle.request_retirement(request.user, workspace, item_id, action.split("_")[0], post.get("reason", ""),
                                     post.get("note", ""), post.get("replacement", ""), post.get("effective", ""))
        done = "Request recorded. Someone else with approval permission decides it."
    elif action == "retire_decide":
        lifecycle.decide_retirement(request.user, workspace, _int(post.get("request")), post.get("decision") == "approve",
                                    post.get("note", ""))
        done = "Decision recorded."
    elif action == "retire_cancel":
        lifecycle.cancel_retirement(request.user, workspace, _int(post.get("request")))
        done = "Request cancelled."
    elif action == "issue_record":
        _issue, new = lifecycle.record_issue(request.user, workspace, item_id, post.get("category", ""),
                                            post.get("severity", ""), post.get("description", ""),
                                            field=post.get("field", ""),
                                            source="review" if request.desk_role == "reviewer" else "employee")
        done = "Issue recorded." if new else "That issue is already open for this product."
    elif action == "issue_move":
        assignee = None
        if post.get("assignee"):
            from .models import Membership
            member = Membership.objects.filter(workspace_id=workspace, user__username=post["assignee"]).first()
            if member is None:
                raise ValidationError("Choose a person in this business.")
            assignee = member.user
        lifecycle.move_issue(request.user, workspace, _int(post.get("issue")), post.get("to", ""), post.get("note", ""),
                             assignee)
        done = "Issue updated."
    elif action == "issue_scan":
        from .models import Item as ItemModel
        obj = ItemModel.objects.filter(pk=item_id, workspace_id=workspace).first()
        if obj is None:
            raise PermissionDenied
        found = lifecycle.scan_item(request.user, workspace, obj)
        done = f"{found} new issue(s) recorded from the current revision's checks." if found else             "No new issues: every current finding is already recorded."
    elif action == "duplicate_decide":
        lifecycle.decide_duplicate(request.user, workspace, item_id, post.get("other", ""), post.get("decision", ""),
                                   post.get("justification", ""))
        done = "Duplicate decision recorded."
    elif action == "relation_propose":
        lifecycle.propose_relation(request.user, workspace, item_id, post.get("other", ""), post.get("kind", ""),
                                   post.get("note", ""))
        done = "Relationship proposed. Someone else with approval permission confirms it."
    elif action == "relation_decide":
        lifecycle.decide_relation(request.user, workspace, _int(post.get("relation")), post.get("decision", ""))
        done = "Relationship updated."
    else:
        raise ValidationError("Choose an action.")
    messages.success(request, done)
    return redirect("item", workspace, item_id)


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationError("That request is no longer available. Reload the page.") from None


@scoped(["GET"], section="catalogue")
def item(request, workspace, item_id):
    return page(request, "item", editor_data(request, workspace, item_id))


def _assistant_return(request, workspace, item_id):
    """Optional return to an assistant conversation the employee owns for this same item."""
    target = request.POST.get("return_to", "")
    if not target:
        return None
    conversation = orchestrator.owned(request.user, workspace, _uuid(target))
    if conversation.item_id != item_id:
        raise PermissionDenied
    return redirect("conversation", workspace, conversation.pk)


@scoped(["POST"], EDIT_ROLES)
def save(request, workspace, item_id):
    current = services.detail(request.user, workspace, item_id)
    editable = services.editable_fields(request.user, workspace, current["family"])
    checked_keys(request.POST, {"number", "verify", "verify_all", "return_to", *editable}, repeated={"verify"})
    values = {key: request.POST[key] for key in editable if key in request.POST}
    # Session 31 (D-200): one Verify box per value. "Verify all shown values" is confirmed on a list of every value and
    # its source; it verifies only values that are unchanged in this save, like the individual boxes.
    ticked = set(editable) if request.POST.get("verify_all") == "yes" else set(request.POST.getlist("verify"))
    if ticked - set(editable):
        raise PermissionDenied
    back = _assistant_return(request, workspace, item_id)  # authorize the return target before writing
    try:
        services.save(request.user, workspace, item_id, positive_number(request.POST), values, False,
                      verified_fields=ticked)
    except ValidationError as exc:
        if not hasattr(exc, "error_dict"):
            raise
        # Field problems: redisplay the employee's own entries with each problem beside its field.
        context = editor_data(request, workspace, item_id, submitted=values, errors=exc.message_dict, ticked=ticked)
        context.update(problems=[f"{LABELS.get(k, k)}: {' '.join(v)}" for k, v in exc.message_dict.items()])
        return page(request, "item", context, status=400)
    messages.success(request, "Draft saved.")
    return back or redirect("item", workspace, item_id)


@scoped(["POST"], EDIT_ROLES)
def submit(request, workspace, item_id):
    checked_keys(request.POST, {"number", "return_to", "shared_description"})
    back = _assistant_return(request, workspace, item_id)
    services.submit(request.user, workspace, item_id, positive_number(request.POST),
                    shared_description_confirmed=request.POST.get("shared_description") == "confirmed")
    messages.success(request, "Revision submitted for independent review.")
    return back or redirect("item", workspace, item_id)


@scoped(["POST"], REVIEW)
def review(request, workspace, item_id):
    checked_keys(request.POST, {"number", "decision", "reason", "correction"})
    decision = request.POST.get("decision")
    if decision not in {"approve", "return"}:
        raise ValidationError("Choose an approval decision.")
    reason = request.POST.get("reason", "").strip()
    if decision == "return" and not reason:
        raise ValidationError("Enter a reason for returning this revision.")
    correction = request.POST.get("correction", "") if decision == "return" else ""
    services.review(request.user, workspace, item_id, positive_number(request.POST), approve=decision == "approve",
                    reason=reason, correction=correction)
    messages.success(request, "Revision approved." if decision == "approve" else "Revision returned for correction.")
    return redirect("item", workspace, item_id)


@scoped(["GET", "POST"], IMPORT, section="transfers")
def upload(request, workspace):
    if request.method == "POST":
        checked_keys(request.POST, set())
        uploads = request.FILES.getlist("workbook")
        if len(uploads) != 1 or set(request.FILES) != {"workbook"}:
            raise ValidationError("Choose a single XLSX file.")
        upload_file = uploads[0]
        from .workbook import MAX_BYTES
        if upload_file.size > MAX_BYTES:
            raise ValidationError("The workbook exceeds the upload size limit.")
        batch = services.stage(request.user, workspace, upload_file.read(MAX_BYTES + 1))
        return redirect("preview", workspace, batch.pk)
    return page(request, "upload")


@scoped(["GET", "POST"], IMPORT, section="transfers")
def preview(request, workspace, batch_id):
    if request.method == "POST":
        checked_keys(request.POST, {"confirm"})
        if request.POST.get("confirm") != "yes":
            raise ValidationError("Confirm the displayed mapping before importing.")
        services.confirm(request.user, workspace, batch_id)
        messages.success(request, "Import confirmed. Imported products are historical references.")
        return redirect("catalogue", workspace)
    batch = services.preview(request.user, workspace, batch_id)
    headers = batch["headers"]
    rows = [[record.get(key, "") for key in headers] for record in batch["rows"][:25]]
    return page(request, "preview", {"batch": batch, "columns": [(key, LABELS[key]) for key in headers if key in LABELS], "rows": rows, "count": len(batch["rows"])})


@scoped(["POST"], EXPORT_ROLES)
def publish(request, workspace, item_id):
    checked_keys(request.POST, {"number", "audience", "profile"})
    profile = request.POST.get("profile", "")
    services.publish(request.user, workspace, item_id, positive_number(request.POST), request.POST.get("audience", ""),
                     profile_id=_int(profile) if profile else None)
    messages.success(request, "Export generated. Download the workbook and check the external result.")
    return redirect("item", workspace, item_id)


@scoped(["GET"], EXPORT_ROLES)
def download(request, workspace, export_id):
    name, payload = services.release_file(request.user, workspace, export_id)
    response = HttpResponse(payload, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


@scoped(["POST"], EXPORT_ROLES)
def reconcile(request, workspace, export_id):
    checked_keys(request.POST, {"confirmed"})
    if request.POST.get("confirmed") != "yes":
        raise ValidationError("Confirm that you checked the external result.")
    services.reconcile(request.user, workspace, export_id)
    messages.success(request, "External result reconciled.")
    return redirect("catalogue", workspace)


# Assistant workspace -------------------------------------------------------------------------

def _provider_status():
    """Which assistant mode is active, so employees never confuse real AI, simulation and manual work."""
    try:
        provider = get_provider(AIConfig.load())
    except ProviderUnavailable:
        if AIConfig.load().provider == "openai" and orchestrator_engine():
            return {"available": True, "label": "AI unavailable. DataDesk can still help locally.",
                    "simulated": False, "name": "local", "mode": "simulated"}
        return {"available": False, "label": "Assistant unavailable", "simulated": False, "name": "off", "mode": "off"}
    if provider.name in ("disabled", "live"):
        mode = "off"
    elif provider.name == "openai":
        mode = "live"
    elif provider.name == "structured":
        mode = "fixture"
    else:
        mode = "simulated"
    return {"available": mode != "off", "label": provider.label or "Assistant", "simulated": provider.simulated,
            "name": provider.name, "mode": mode,
            "extracted": mode in ("live", "fixture") and getattr(settings, "DATADESK_AI_SYNTHETIC", False) is True}


EXAMPLES = (
    "Create a rod seal similar to DEMO-REF-01 with nominal diameter 45 mm, outer 60, width 5. Call it DEMO-NEW-45.",
    "Purchased gasket, grade G-9, nominal 18.75, supplier SOURCE-DEMO-5, pack 8, call it GK-DEMO-01",
)
PILOT_EXAMPLES = (
    "What can you help me with?",
    "Do we have any rod seals around 18 mm?",
    "Find gaskets between 15 and 25 mm",
    "Create a new rod seal",
)


def _recent(request, workspace):
    rows = list(request.user.conversation_set.filter(workspace_id=workspace).select_related("item")
                .order_by("-updated")[:20])
    from .ai.intent import GREETING, HELP
    texts = {}
    for conv_id, text in Message.objects.filter(conversation__in=rows, author="employee").order_by("pk") \
            .values_list("conversation_id", "text")[:400]:
        if conv_id not in texts and not GREETING.match(text) and not (HELP.search(text) and len(text) < 60):
            texts[conv_id] = text
    creates = dict(Proposal.objects.filter(conversation__in=rows, kind="create", status="pending")
                   .values_list("conversation_id", "value"))
    for row in rows:
        text = texts.get(row.pk, "")
        if row.item_id:
            row.title = row.item.material_id
        elif row.pk in creates:
            row.title = f"New product {creates[row.pk]}"
        else:
            row.title = (text[:56] + ("…" if len(text) > 56 else "")) or "New conversation"
    return rows


def _examples(provider, workspace=None):
    if provider.get("extracted") or orchestrator_engine():
        return families.examples(workspace) if workspace is not None else PILOT_EXAMPLES
    return EXAMPLES if provider["simulated"] else ()


def orchestrator_engine():
    return getattr(settings, "DATADESK_AI_SYNTHETIC", False) is True


@scoped(["GET", "POST"], EDIT_ROLES, section="assistant")
def assistant(request, workspace):
    if request.method == "POST":
        checked_keys(request.POST, {"text", "item", "submission"})
        item_id = _uuid(request.POST["item"]) if request.POST.get("item") else None
        submission = _uuid(request.POST["submission"]) if request.POST.get("submission") else None
        conv, _ = orchestrator.start(request.user, workspace, item_id, submission=submission)
        return _send_turn(request, workspace, conv, request.POST.get("text", ""), submission)
    provider = _provider_status()
    return page(request, "chat", {"recent": _recent(request, workspace), "provider": provider,
                                  "examples": _examples(provider, workspace), "conversation_messages": [], "submission": uuid4()})


def _same_site_referrer(request):
    """The page the employee came from, when it is a page of this site (for a 'go back' link)."""
    from urllib.parse import urlsplit

    try:
        referrer = urlsplit(request.META.get("HTTP_REFERER", ""))
    except ValueError:
        return ""
    path = referrer.path
    if (referrer.scheme in {"http", "https"} and referrer.netloc == request.get_host()
            and path.startswith("/") and not path.startswith("//") and "\\" not in path and path != request.path):
        return path + (("?" + referrer.query) if referrer.query else "")
    return ""


def _proposal_labels(proposals_list):
    """Field labels for every family that appears in the conversation's suggestions."""
    import re as _re
    labels = {k: _re.sub(r"\s*\(mm\)", "", v) for k, v in LABELS.items()}
    for family in {p.family for p in proposals_list if p.family}:
        labels.update({k: _re.sub(r"\s*\(.*?\)", "", v) for k, v in families.labels(family).items()})
    return labels


@scoped(["GET"], EDIT_ROLES, section="assistant")
def conversation(request, workspace, conversation_id):
    conv = orchestrator.owned(request.user, workspace, conversation_id)
    current = proposals.refresh(conv)
    provider = _provider_status()
    history = list(conv.messages.order_by("pk"))
    if provider.get("extracted"):
        for message in history:
            if message.author == "employee":
                message.sent = canonical(extract(message.text))
    pending = [p for p in current if p.status == "pending"]
    recent = _recent(request, workspace)
    title = next((r.title for r in recent if r.pk == conv.pk), "Conversation")
    pending_create = next((p for p in reversed(pending) if p.kind == "create"), None)
    context = {"conversation": conv, "conversation_messages": history, "provider": provider, "recent": recent,
               "title": title, "pending": pending, "pending_create": pending_create, "submission": uuid4(),
               "decided": [p for p in current if p.status != "pending"][-12:], "labels": _proposal_labels(current),
               "show_panel": bool(conv.item_id or pending), "examples": _examples(provider, workspace)}
    if not pending and not conv.item_id and history:
        # Session 26: the product being planned is visible before it has a code (the same overview the assistant reads back).
        from .ai import requests as assistant_requests
        from .ai.engine import load_state
        from .ai.tools import ToolContext
        state = load_state(conv)
        last = next((m for m in reversed(history) if m.author == "employee"), None)
        if state.planned and state.planned.get("family") and last is not None:
            context["plan"] = assistant_requests.plan_overview(
                ToolContext(request.user, workspace, services.role_for(request.user, workspace)), conv, last, state)
            context["show_panel"] = bool(context["plan"])
    if pending_create and not conv.item_id:
        from .ai.disclosure import copied_values, required_fields
        from .ai.tools import ToolContext
        proposed = {p.field for p in pending if p.kind == "field"}
        family = pending_create.family
        role = services.role_for(request.user, workspace)
        copied = set(copied_values(ToolContext(request.user, workspace, role), pending_create.reference)) \
            if pending_create.reference_id else set()
        labels = context["labels"]
        context["planned_missing"] = [labels.get(f, services.TERMS.get(f, f)) for f in required_fields(family)
                                      if f not in proposed | copied]
        context["create_family"] = FAMILIES.get(family) or (families.spec(family) or {}).get("label", family)
        context["create_copies"] = ", ".join(labels.get(f, f).lower() for f in sorted(copied)) if copied else ""
        context["kept_sizes"] = any(p.kind == "field" and ((p.source or {}).get("boundary") or {}).get("delta") == "0" for p in pending)
        context["configured_create"] = family not in services.FAMILIES
    if conv.item_id:
        context.update(editor_data(request, workspace, conv.item_id))
        item = context["item"]
        context["outstanding"] = [c for c in context["checks"] if c["kind"] != "unverified"]
        context["needs_verification"] = any(c["kind"] == "unverified" for c in context["checks"])
        context["can_submit"] = item["status"] in ("draft", "returned") and not context["checks"]
        context["status_label"] = STATUS_LABELS.get(item["status"], item["status"].title())
        if item["status"] == "review":
            context["approvers"] = _approvers(request, workspace, item["id"])
    return page(request, "chat", context)


def _approvers(request, workspace, item_id):
    from .access import capabilities
    names = []
    for member in Membership.objects.filter(workspace_id=workspace).select_related("user"):
        if "approve" in capabilities(member) and member.user_id != request.user.pk and member.user.is_active:
            names.append(member.user.get_username())
    return ", ".join(sorted(names)[:3])


STATUS_LABELS = {"draft": "Draft", "review": "In review", "returned": "Returned for correction",
                 "approved": "Approved", "historical": "Imported, not verified"}


def _send_turn(request, workspace, conv, text, submission):
    try:
        if text.strip():
            answer = orchestrator.respond(request.user, workspace, conv, text, submission=submission,
                                          allow_continuation=True)
            return redirect("conversation", workspace, answer.conversation_id)
    except orchestrator.TurnInProgress:
        return HttpResponse("A reply is already in progress. Open the conversation again to see it.",
                            status=409, headers={"Location": reverse("conversation", args=[workspace, conv.pk])})
    return redirect("conversation", workspace, conv.pk)


@scoped(["POST"], EDIT_ROLES)
def conversation_message(request, workspace, conversation_id):
    checked_keys(request.POST, {"text", "submission"})
    conv = orchestrator.owned(request.user, workspace, conversation_id)
    text = request.POST.get("text", "")
    if not text.strip():
        raise ValidationError("Type a request for the assistant.")
    submission = _uuid(request.POST["submission"]) if request.POST.get("submission") else None
    return _send_turn(request, workspace, conv, text, submission)


@scoped(["POST"], EDIT_ROLES)
def conversation_switch(request, workspace, conversation_id):
    checked_keys(request.POST, {"request", "submission"})
    original = orchestrator.owned(request.user, workspace, conversation_id)
    try:
        source_id = int(request.POST.get("request", ""))
    except ValueError:
        raise ValidationError("Choose a new task from the conversation.") from None
    if not original.messages.filter(author="assistant", data__intent="switch_task",
                                    data__switch_request=source_id).exists():
        raise PermissionDenied()
    source = original.messages.get(pk=source_id, author="employee")
    submission = _uuid(request.POST.get("submission", ""))
    conv, _ = orchestrator.start(request.user, workspace, submission=submission)
    return _send_turn(request, workspace, conv, source.text, submission)


@scoped(["POST"], EDIT_ROLES)
def conversation_decide(request, workspace, conversation_id):
    if set(request.POST) - {"csrfmiddlewaretoken", "accept"}:
        raise ValidationError("The form contains an unsupported field. Reload the page and try again.")
    conv = orchestrator.owned(request.user, workspace, conversation_id)
    try:
        chosen = [int(v) for v in request.POST.getlist("accept")]
    except ValueError:
        raise ValidationError("Select suggestions from the list.") from None
    try:
        proposals.decide(request.user, workspace, conv, chosen)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, "Suggestions applied to the draft." if chosen else "Suggestions dismissed.")
    return redirect("conversation", workspace, conv.pk)
