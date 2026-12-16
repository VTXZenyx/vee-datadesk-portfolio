"""Business knowledge and team pages."""
import secrets
from uuid import UUID

import re

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect

from . import access, knowledge, services
from .catalogue import facets, released_revisions
from .models import KnowledgeItem, Membership
from .views import checked_keys, page, scoped

KNOWLEDGE_CAPS = {"propose_knowledge", "approve_knowledge"}
SAMPLE = 3


def _preview(workspace, payload, family):
    """Show a proposed description format on a few approved records, beside the current output."""
    rows = released_revisions(workspace).filter(item__family__in=knowledge.FAMILY_WORDS)
    if family:
        rows = rows.filter(item__family=family)
    out = []
    for rev in rows.order_by("item__material_id")[:SAMPLE]:
        before, _ = knowledge.describe(workspace, rev.item.family, rev.facts)
        values = {"family": knowledge.FAMILY_WORDS[rev.item.family], "grade": rev.facts.get("grade", ""),
                  "nominal": rev.facts.get("nominal_mm", ""), "classification": rev.facts.get("classification", "")}
        after = knowledge.render(payload.get("short", ""), values)
        out.append({"material_id": rev.item.material_id, "before": before["short"], "after": after,
                    "over": len(after) > 40})
    return out


@scoped(["GET"], KNOWLEDGE_CAPS, section="knowledge")
def knowledge_view(request, workspace):
    items = list(KnowledgeItem.objects.filter(workspace_id=workspace).select_related("proposed_by", "decided_by")
                 .order_by("-created")[:200])
    from .learning import family_label
    for item in items:
        item.sentence = knowledge.sentence(item)
        item.kind_name = knowledge.KIND_NAMES[item.kind]
        item.family_label = family_label(item.family) if item.family else ""
        item.effect = USES.get(item.kind, "")
        if item.kind == "term":
            item.spellings = [item.payload["preferred"], *item.payload["variants"]]
        if item.kind == "description":
            item.preview = _preview(workspace, item.payload, item.family)
    caps = services.caps_of(request.desk_role)
    vocab = facets(released_revisions(workspace))
    return page(request, "knowledge", {
        "proposed": [i for i in items if i.status == "proposed"],
        "active": [i for i in items if i.status == "active"],
        "past": [i for i in items if i.status in ("retired", "rejected")][:30],
        "versions": knowledge.history(workspace), "current": knowledge.current_version(workspace),
        "misses": knowledge.unmatched_searches(workspace), "vocab": vocab,
        "can_propose": "propose_knowledge" in caps, "can_approve": "approve_knowledge" in caps,
        "defaults": knowledge.DEFAULT_TEMPLATES,
    })


USES = {
    "code": "Checked on every new product code; the editor shows the highest code in use.",
    "term": "Descriptions use the preferred wording; drafts with a variant get a check.",
    "alias": "Search understands the word.",
    "description": "Customer descriptions of newly approved products use this format.",
    "relation": "Drafts that differ get an advisory check. Values are never filled in.",
}


@scoped(["POST"], KNOWLEDGE_CAPS)
def knowledge_action(request, workspace, action):
    user = request.user
    try:
        if action == "analyse":
            checked_keys(request.POST, set())
            found = knowledge.analyse(user, workspace)
            messages.success(request, f"Analysis finished: {len(found)} new proposal(s) from approved records."
                             if found else "Analysis finished: no new conventions found.")
        elif action in ("approve", "reject", "retire"):
            checked_keys(request.POST, {"item", "reason"})
            item_id = int(request.POST.get("item", "0"))
            if action == "approve":
                version = knowledge.approve(user, workspace, item_id)
                messages.success(request, f"Approved. Business knowledge is now version {version.number}.")
            elif action == "reject":
                knowledge.reject(user, workspace, item_id, request.POST.get("reason", "")[:200])
                messages.success(request, "Rejected. It has no effect.")
            else:
                version = knowledge.retire(user, workspace, item_id)
                messages.success(request, f"Retired. Business knowledge is now version {version.number}.")
        elif action == "rollback":
            checked_keys(request.POST, {"version"})
            version = knowledge.rollback(user, workspace, int(request.POST.get("version", "-1")))
            messages.success(request, f"Rolled back. Business knowledge is now version {version.number}.")
        elif action == "alias":
            checked_keys(request.POST, {"word", "field", "values", "family"})
            values = [v for v in request.POST.get("values", "").split(",")]
            knowledge.propose(user, workspace, "alias", request.POST.get("word", ""), request.POST.get("family", ""),
                              {"field": request.POST.get("field", ""), "values": [v.strip() for v in values if v.strip()]},
                              "Search term proposed by an employee.")
            messages.success(request, "Proposed. Someone with approval permission must approve it before it is used.")
        elif action == "revise":
            checked_keys(request.POST, {"item", "preferred"})
            knowledge.revise(user, workspace, int(request.POST.get("item", "0")), request.POST.get("preferred", ""))
            messages.success(request, "Revision proposed. The current version stays in use until someone else approves it.")
        elif action == "description":
            checked_keys(request.POST, {"short", "long", "family"})
            knowledge.propose(user, workspace, "description", "", request.POST.get("family", ""),
                              {"short": request.POST.get("short", ""), "long": request.POST.get("long", "")},
                              "Description format proposed by an employee.")
            messages.success(request, "Proposed. Check the preview; someone else must approve it.")
        else:
            raise PermissionDenied
    except ValueError:
        raise ValidationError("Choose an item from the list.") from None
    return redirect("knowledge", workspace)


@scoped(["GET", "POST"], {"manage"}, section="team")
def team_view(request, workspace):
    created = None
    if request.method == "POST":
        checked_keys(request.POST, {"action", "member", "username", "capability"})
        action = request.POST.get("action")
        with transaction.atomic():
            if action == "add":
                username = request.POST.get("username", "").strip()
                if not username or len(username) > 40 or not username.replace("_", "").replace(".", "").isalnum():
                    raise ValidationError("Use letters, numbers, dots or underscores for the username.")
                User = get_user_model()
                if User.objects.filter(username=username).exists():
                    raise ValidationError("That username is already taken.")
                password = secrets.token_urlsafe(12)
                user = User.objects.create_user(username=username, password=password)
                Membership.objects.create(workspace_id=workspace, user=user, role="employee",
                                          capabilities=list(access.EMPLOYEE_DEFAULT))
                created = {"username": username, "password": password}
            else:
                member = Membership.objects.select_for_update().filter(
                    workspace_id=workspace, pk=request.POST.get("member", "0")).first()
                if member is None or member.role != "employee":
                    raise ValidationError("Only employee accounts can be changed here.")
                capability = request.POST.get("capability", "")
                if action in ("grant", "revoke") and capability not in access.CAPABILITIES:
                    raise ValidationError("Choose a listed permission.")
                current = set(member.capabilities)
                if action == "grant":
                    current.add(capability)
                elif action == "revoke":
                    current.discard(capability)
                elif action == "deactivate":
                    member.user.is_active = False
                    member.user.save(update_fields=["is_active"])
                elif action == "activate":
                    member.user.is_active = True
                    member.user.save(update_fields=["is_active"])
                else:
                    raise ValidationError("Choose an action.")
                member.capabilities = sorted(current - {"manage"})
                member.save(update_fields=["capabilities"])
        if not created:
            messages.success(request, "Team updated.")
            return redirect("team", workspace)
    members = []
    for member in Membership.objects.filter(workspace_id=workspace).select_related("user").order_by("user__username"):
        members.append({"pk": member.pk, "username": member.user.get_username(), "role": member.role,
                        "active": member.user.is_active, "caps": access.capabilities(member),
                        "editable": member.role == "employee"})
    return page(request, "team", {"members": members, "capabilities": access.CAPABILITIES, "created": created})


@scoped(["GET", "POST"], {"import", "view"}, section="transfers")
def sources_view(request, workspace, document_id=None):
    from . import sources
    from .models import SourceDocument
    if request.method == "POST":
        if "confirm" in request.POST:
            checked_keys(request.POST, {"confirm"})
            document = sources.confirm(request.user, workspace, request.POST["confirm"])
            messages.success(request, "Supplier document confirmed. The assistant can now use its rows as suggestions.")
            return redirect("source", workspace, document.pk)
        if "replaces" in request.POST:
            checked_keys(request.POST, {"document", "replaces", "note"})
            summary = sources.supersede(request.user, workspace, request.POST["replaces"],
                                        request.POST.get("document", ""), request.POST.get("note", ""))
            messages.success(request, "Recorded as the current version. "
                             f"{summary['changed_total']} changed value(s), {summary['added_total']} new and "
                             f"{summary['removed_total']} removed supplier reference(s). Records approved earlier "
                             "keep their original evidence.")
            return redirect("source", workspace, request.POST.get("document", ""))
        checked_keys(request.POST, set())
        uploads = request.FILES.getlist("document")
        if len(uploads) != 1 or set(request.FILES) != {"document"}:
            raise ValidationError("Choose one CSV or XLSX file.")
        upload = uploads[0]
        if upload.size > sources.MAX_BYTES:
            raise ValidationError("The file is larger than 1 MiB.")
        document = sources.stage(request.user, workspace, upload.name, upload.read(sources.MAX_BYTES + 1))
        return redirect("source", workspace, document.pk)
    document = sources.get(request.user, workspace, document_id) if document_id else None
    rows = []
    columns = [sources.LABELS[f].capitalize() for f in sources.USABLE]
    configured_doc = bool(document and any(row.get("family") not in (None, "", "rod", "gasket")
                                           for row in document.rows))
    if configured_doc:
        from . import families
        keys = []
        for row in document.rows:
            keys += [k for k in row["values"] if k not in keys]
        labels = {"item_no": "Supplier item no"}
        for family in {r["family"] for r in document.rows if r["family"]}:
            labels.update(families.labels(family))
        columns = ["Type"] + [labels.get(k, k) for k in keys]
        for row in document.rows[:100]:
            rows.append({**row, "cells": [row["family"]] + [row["values"].get(k, "") for k in keys]})
    elif document:
        columns.insert(0, "Product type")
        for row in document.rows[:100]:
            family = sources.builtin_family(row, document.name)
            label = {"rod": "Rod seal", "gasket": "Gasket"}.get(family, "Unclassified")
            rows.append({**row, "cells": [label] + [row["values"].get(f, "") for f in sources.USABLE]})
    replaceable, suggested, history, summary = [], None, [], None
    if document is not None:
        history = sources.lineage(document)
        if document.superseded_by_id:
            summary = sources.changes(document, document.superseded_by)
        elif history:
            summary = sources.changes(history[0], document)
        if document.current:
            replaceable = list(sources.current(workspace).exclude(pk=document.pk).order_by("-created")[:50])
            suggested = sources.likely_predecessor(workspace, document)
    documents = list(SourceDocument.objects.filter(workspace_id=workspace).select_related("superseded_by")
                     .order_by("-created")[:50])
    return page(request, "sources", {
        "documents": documents, "replaceable": replaceable, "suggested": suggested, "history": history,
        "summary": summary, "current_count": sum(1 for d in documents if d.current),
        "document": document, "rows": rows, "columns": columns,
        "can_upload": "import" in services.caps_of(request.desk_role),
        "issue_rows": sum(1 for r in document.rows if r["issues"]) if document else 0,
    })


@scoped(["GET", "POST"], {"manage"}, section="onboarding")
def onboarding_view(request, workspace, batch_id=None):
    from . import families, onboarding, policy
    from .models import ImportBatch
    if request.method == "POST":
        action = request.POST.get("action", "")
        with transaction.atomic():
            if action == "template":
                checked_keys(request.POST, {"action", "template"})
                if request.POST.get("template") not in families.TEMPLATES:
                    raise ValidationError("Choose a listed template.")
                families.install(workspace, families.TEMPLATES[request.POST["template"]])
                messages.success(request, "Product families installed. Review the fields below.")
            elif action == "policy":
                if set(request.POST) - {"csrfmiddlewaretoken", "action", "share"}:
                    raise ValidationError("The form contains an unsupported field.")
                shared = policy.set_ai_share(workspace, request.POST.getlist("share"))
                messages.success(request, f"AI disclosure policy saved (version {shared['version']}).")
            elif action == "upload":
                checked_keys(request.POST, {"action", "mapping_profile"})
                upload = request.FILES.get("catalogue")
                if not upload or set(request.FILES) != {"catalogue"}:
                    raise ValidationError("Choose one CSV or XLSX file.")
                profile = request.POST.get("mapping_profile")
                try:
                    profile_id = UUID(profile) if profile else None
                except ValueError:
                    raise ValidationError("Choose a listed workbook mapping.") from None
                batch = onboarding.stage(request.user, workspace, upload.name, upload.read(onboarding.IMPORT_BYTES + 1),
                                         profile_id=profile_id)
                return redirect("onboarding_batch", workspace, batch.pk)
            elif action in ("remap", "confirm", "learn") and batch_id:
                batch = get_object_or_404(ImportBatch, pk=batch_id, workspace_id=workspace, profile_version=onboarding.PROFILE)
                if action == "learn":
                    checked_keys(request.POST, {"action", "family"})
                    found = next((c for c in batch.mapping.get("conventions", [])
                                  if c["family"] == request.POST.get("family")), None)
                    if found is None:
                        raise ValidationError("Choose a description format found in this workbook.")
                    from . import knowledge
                    knowledge.propose_learned_description(request.user, workspace, found["family"], found["template"],
                                                          found["support"], found["total"], found["examples"],
                                                          found["column"])
                    messages.success(request, "Description format proposed. Someone else approves it on the Business "
                                              "knowledge page; until then nothing changes.")
                    return redirect("onboarding_batch", workspace, batch.pk)
                if action == "confirm":
                    checked_keys(request.POST, {"action"})
                    count = onboarding.confirm(request.user, workspace, batch.pk)
                    messages.success(request, f"Imported {count} products as unverified historical records. "
                                              "Each needs verification and approval before reuse or export.")
                    return redirect("catalogue", workspace)
                allowed = ({"csrfmiddlewaretoken", "action", "sheet", "every"}
                           | {f"map_{i}" for i in range(len(batch.mapping["headers"]))})
                if set(request.POST) - allowed:
                    raise ValidationError("The form contains an unsupported field.")
                sheet = request.POST.get("sheet") or batch.mapping.get("sheet") or None
                if sheet and sheet not in batch.mapping.get("sheets", []):
                    raise ValidationError("Choose one of the worksheets in this workbook.")
                mapping = None
                if sheet == (batch.mapping.get("sheet") or None):
                    mapping = {i: request.POST.get(f"map_{i}", "") for i in range(len(batch.mapping["headers"]))}
                batch = onboarding.stage(request.user, workspace, batch.mapping["name"], bytes(batch.original), mapping,
                                         sheet=sheet, every=request.POST.get("every") if mapping is not None else None)
                return redirect("onboarding_batch", workspace, batch.pk)
            else:
                raise ValidationError("Choose an action.")
        return redirect("onboarding", workspace)
    configured = onboarding.configured(workspace)
    batch = None
    if batch_id:
        batch = get_object_or_404(ImportBatch, pk=batch_id, workspace_id=workspace, profile_version=onboarding.PROFILE)
    targets = [("", "Ignore"), ("material_id", "Product code"), ("family", "Product type")] + sorted(
        {(f["key"], f["label"]) for s in configured for f in s["fields"]}, key=lambda x: x[1])
    return page(request, "onboarding", {
        "families": configured, "templates": list(families.TEMPLATES), "batch": batch, "targets": targets,
        "profiles": onboarding.mapping_profiles(workspace).order_by("-created")[:20],
        "share": policy.ai_share(workspace), "categories": policy.AI_CATEGORIES,
        "columns": [(i, h, (batch.mapping["columns"].get(str(i)) or batch.mapping["columns"].get(i) or ""))
                    for i, h in enumerate(batch.mapping["headers"])] if batch else [],
        "type_column": bool(batch) and "family" in batch.mapping["columns"].values(),
        "valid": sum(1 for r in batch.rows if not r["errors"]) if batch else 0,
        "invalid_count": sum(1 for r in batch.rows if r["errors"]) if batch else 0,
        "invalid": [r for r in batch.rows if r["errors"]][:50] if batch else [],
        "sample": [{**r, "type": next((s["label"] for s in configured if s["key"] == r["family"]), r["family"]),
                    "said": [(families.labels(r["family"]).get(k, k), v) for k, v in r["values"].items() if v]}
                   for r in batch.rows if not r["errors"]][:10] if batch else [],
    })


@scoped(["GET", "POST"], {"manage"}, section="onboarding")
def family_editor(request, workspace, key=None):
    from . import families, onboarding
    from .family_forms import FamilyFieldForm, FamilyFields, FamilyForm

    current = next((spec for spec in onboarding.configured(workspace) if spec["key"] == key), {})
    if key and not current:
        raise Http404()
    data = request.POST if request.method == "POST" else None
    form = FamilyForm(data, initial=FamilyForm.initial_for(current))
    form.fields["key"].disabled = bool(current)
    public = form.offer_description_fields(current)
    fields = FamilyFields(data, prefix="fields",
                          initial=[FamilyFieldForm.initial_for(f, current) for f in current.get("fields", [])])
    if data is not None and form.is_valid() and fields.is_valid():
        values = form.cleaned_data
        kept = [field for field in fields.forms if field.cleaned_data and not field.cleaned_data.get("DELETE")]
        keys = {field.cleaned_data["key"]: field.cleaned_data["label"] for field in kept}
        try:
            if len(keys) < len(kept):
                raise ValidationError("Two details have the same name. Give each its own.")
            described = form.template(values["description"], keys)
            if public:
                described = form.apply_description_fields(described, set(values.get("description_fields") or ()),
                                                          values.get("description_shown") or "", public)
            spec = {"key": values["key"], "label": values["label"], "description": described,
                    "rules": form.rules(values["comparisons"], keys), "fields": [field.definition(keys) for field in kept]}
            saved = families.install(workspace, [spec], expected_version=values["version"] if key else 0)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            version = next(f["version"] for f in saved if f["key"] == values["key"])
            messages.success(request, f"{values['label']} saved as version {version}.")
            from .services import SHORT_LIMIT
            longest = families.longest_short_description(next(f for f in saved if f["key"] == values["key"]))
            if longest > SHORT_LIMIT:
                # Session 25 (configuration qualification): found at save time, not when every imported row fails.
                messages.warning(request, f"With the longest allowed values, the customer short description can reach "
                                          f"{longest} characters; the limit is {SHORT_LIMIT}. Shorten the description "
                                          "template so records can be submitted.")
            return redirect("onboarding", workspace)
    return page(request, "family_editor", {"family": current, "form": form, "fields": fields})


@scoped(["GET", "POST"], {"manage", "approve"}, section="onboarding")
def export_profiles_view(request, workspace):
    """Session 23 (D-126): versioned export profiles. Owners draft versions; someone else approves (activates)."""
    from . import families, profiles
    from .models import ExportProfile, Item
    caps = services.caps_of(request.desk_role)
    preview = None
    if request.method == "POST":
        checked_keys(request.POST, {"action", "profile", "key", "name", "audience", "family", "columns", "code"} | {
            k for k in request.POST if re.fullmatch(r"(?:use|heading|pos)_[a-z][a-z0-9_]{1,23}", k)})
        action = request.POST.get("action")
        profile_id = request.POST.get("profile") or 0
        if action == "create":
            created = profiles.create(request.user, workspace, request.POST.get("key") or profiles.new_key(
                workspace, request.POST.get("name", "")), request.POST.get("name", ""),
                                      request.POST.get("audience", ""), request.POST.get("family", ""),
                                      profiles.parse_columns(request.POST["columns"]) if "columns" in request.POST
                                      else profiles.picked_columns(request.POST))
            messages.success(request, f"Draft version {created.version} of {created.name} saved. Someone else with "
                                      "approval permission activates it.")
        elif action == "activate":
            profiles.activate(request.user, workspace, int(profile_id))
            messages.success(request, "Profile version activated; the previous version of the same profile was retired.")
        elif action == "retire":
            profiles.retire(request.user, workspace, int(profile_id))
            messages.success(request, "Profile version retired. Existing exports keep the version they were made with.")
        elif action == "preview":
            profile = ExportProfile.objects.filter(pk=int(profile_id), workspace_id=workspace).first()
            target = Item.objects.filter(workspace_id=workspace, material_id=request.POST.get("code", "").strip(),
                                         family=getattr(profile, "family", None)).first()
            release = services.latest_release(target) if target else None
            if profile is None or release is None:
                raise ValidationError("Name an approved product code of this profile's family.")
            row = {**{k: v for k, v in release.facts.items() if k in profiles.ceiling(profile.family, profile.audience)},
                   "material_id": target.material_id, "family": target.family}
            desc = services._description(target.family, row, internal=profile.audience == "internal",
                                         workspace=workspace, version=release.approval.knowledge_version,
                                         family_version=release.approval.family_version)
            row.update(short_description=desc["short"], customer_description=desc["long"],
                       internal_description=desc.get("internal", ""))
            preview = {"profile": profile, "code": target.material_id, "cells": profiles.preview(profile, row)}
        else:
            raise ValidationError("Choose an action.")
        if preview is None:
            return redirect("export_profiles", workspace)
    rows = list(ExportProfile.objects.filter(workspace_id=workspace).select_related("created_by", "activated_by")
                .order_by("key", "-version"))
    family_choices = list(families.workspace_families(workspace))
    start = next((p for p in rows if str(p.pk) == request.GET.get("from")), None)         # a new version of an existing layout
    family = start.family if start else request.GET.get("family") if request.GET.get("family") in dict(family_choices) else family_choices[0][0]
    audience = start.audience if start else "internal" if request.GET.get("audience") == "internal" else "customer"
    names = dict(family_choices)
    for p in rows:
        p.family_name = names.get(p.family, p.family)
    return page(request, "export_profiles", {"profiles": rows, "families": family_choices, "start": start, "family": family, "audience": audience,
                                              "fields": profiles.choices(family, audience, start),
                                              "can_manage": "manage" in caps, "can_activate": bool(caps & {"approve", "manage"}),
                                              "preview": preview, "user_id": request.user.pk})
