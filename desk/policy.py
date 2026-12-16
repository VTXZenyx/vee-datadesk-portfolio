"""Workspace policy: what may leave DataDesk for AI assistance. Default deny.

`ai_share` lists categories an owner has explicitly allowed to be sent to the AI provider:
  "dimensions"      nominal/outer/width/pack numbers of approved products and the employee's request
  "grade"           material grade codes
  "classification"  classification wording
Product codes are never sent: they always travel as opaque handles (P1, C1, ...) and are
re-substituted locally. Drawings, supplier references, supplier documents, notes, costs and
free text are never sent, whatever the policy says.
"""
from .models import Workspace

# Session 18 (D-76): "configured" shares the customer-visible choice and number fields of the business's own
# product families (thread, length, bore, material ...), never text, internal or restricted fields, codes or
# supplier documents. Off unless the owner ticks it.
AI_CATEGORIES = ("dimensions", "grade", "classification", "configured")


def ai_share(workspace):
    policy = Workspace.objects.filter(pk=workspace).values_list("policy", flat=True).first() or {}
    return {c for c in policy.get("ai_share", []) if c in AI_CATEGORIES}


def set_ai_share(workspace, categories):
    ws = Workspace.objects.get(pk=workspace)
    ws.policy = {**ws.policy, "ai_share": sorted(c for c in categories if c in AI_CATEGORIES),
                 "version": int(ws.policy.get("version", 0)) + 1}
    ws.save(update_fields=["policy"])
    return ws.policy
