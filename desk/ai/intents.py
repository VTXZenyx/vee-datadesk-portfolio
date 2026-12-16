"""Allowed semantic plans returned by the hosted interpretation request."""

CONFIGURED_INTENTS = (
    "help", "lookup", "compare", "closest", "create", "missing", "describe", "status",
    "provenance", "duplicates", "casual", "off_topic", "general", "explain", "unclear",
)
INTERPRET_INTENTS = (*CONFIGURED_INTENTS, "search", "update", "supplier_fill", "source", "restart", "conventions")
INTERPRET_FIELDS = ("nominal_mm", "outer_mm", "width_mm", "pack")
# Intents whose reply the model may write itself (validated locally; no product facts or actions).
CONVERSATIONAL = ("casual", "off_topic", "general")
