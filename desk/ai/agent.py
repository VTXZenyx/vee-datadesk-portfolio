"""Model-led assistant turns with authorised DataDesk tools (Session 16, D-64).

One employee message is one accounting turn (`AIProviderTurn`). Inside it the hosted model may make up to
MAX_ROUNDS Responses requests. Each request is reserved and settled separately in the existing ledger.
Between requests the model may call the tools below. Every tool runs DataDesk's own deterministic code
(search, lookup, comparison, provenance, missing information, evidence-bound proposals). The model never
receives SQL, files, URLs, shell access or another workspace.

What the model sees is a masked projection:
- the employee's words through masking-v3 (`projection.masked_words`), numbers as <N1> placeholders that only
  tools can resolve, codes as opaque handles P1, P2 ...;
- a structured memory of the conversation: active search criteria, ordered results, focus, comparison,
  the product in progress and what it still needs;
- tool outputs projected the same way: product codes as handles, classification and grade only when the
  workspace shares them, dimensions only when dimensions are shared, supplier documents never.

The final reply is checked locally: handles must be known, every number and code must come from the masked
context or tool outputs, no completed-action or suitability claims. If the reply fails, DataDesk's own local
answer from the last tool is shown instead.
"""
import json
import re
from dataclasses import replace
from time import monotonic

from .domain import GENERAL_KNOWLEDGE
from .providers import ProviderUnavailable

MAX_ROUNDS = 3
MAX_CALLS_PER_ROUND = 3
BUILT_IN = ("rod", "gasket")

INSTRUCTIONS = (
    "You are DataDesk's assistant: a friendly, capable colleague for employees of an industrial wholesale and "
    "manufacturing business who look after product records (sizes, materials, suppliers, descriptions, approvals, Excel "
    "files). Answer the actual question first, in plain words and briefly (usually under 80 words), then offer one useful "
    "next step if it helps. No introductions, no list of capabilities unless asked, no developer words such as intent, "
    "handle, tool, placeholder or JSON.\n"
    "WHAT YOU SEE. The user item is JSON. message is the employee's latest words: <N1> is a number they typed (its value "
    "stays inside DataDesk; pass the placeholder to a tool; numbers says in which fields approved products record exactly that value), P1, P2 are "
    "products or product codes (memory.codes_in_message says what each typed code is), S1, S2 are supplier rows DataDesk showed, '·' is a private word. People write casually, with typos and "
    "half-sentences: work out what they mean from recent (the conversation so far) and memory (what DataDesk knows now: the "
    "active search, the results in order, the product in focus, the comparison, earlier lists and the product being "
    "prepared). The product families this business records, with their field names and allowed values, are listed at the end.\n"
    "HOW TO WORK. Anything about this company's products, records, suppliers, rules or the product in progress comes from a "
    "tool, never from memory or a guess. Do the work before you reply: if a request has several parts, do each one in a "
    "sensible order (find the product, then plan from it). Don't ask for something the message, memory or a tool already "
    "gives you, and don't ask permission for a harmless look-up. Calls DataDesk already completed are in the conversation: "
    "use their outputs. employee_asked_for, when present, is DataDesk's own rough reading of the parts; trust the message "
    "if it disagrees.\n"
    "SEARCHING. Put every condition the employee stated into search_products filters, using the family's own field names. "
    "Map everyday words to the recorded field or value they mean (a shaft or rod size is the bore or nominal diameter; "
    "outside is the outer diameter; an unnamed size of a seal or gasket is its nominal diameter, of a bearing its bore, of a "
    "bolt with its thread its length). values names a recorded value only one family has: that settles the family. Ask which size is meant only when it is really open. 'Not', 'except', 'no' is is_not; 'up to', 'no longer than' is at_most; 'either' is the "
    "same field twice. When a detail exists in several families and nothing says which, look in each instead of asking. Keep the earlier search (keep_previous) when they are narrowing or changing it ('only the...', 'and in "
    "brass?'), not when they start something new. For the longest, smallest or most of something use extreme. To match "
    "a shown product or supplier row, give its reference (P2, S1) as the value.\n"
    "PREPARING A PRODUCT. Use product_step start_or_update_product when the employee wants a new product or changes the one "
    "in progress: 'do me the same but...', 'one like that at...', 'copy it', 'set that up as...', 'make it...', 'no, leave the "
    "width'. Say which product is the reference (P reference, or reference_described in the employee's words) or which "
    "supplier_row it starts from; give each stated value once in changes (a total is set; 'wider by', 'take off' is increase or "
    "decrease; going back to the reference's own value, as in 'forget the width' or '8 was fine after all', is as_reference); keep_rest is true when they want it the same as the "
    "reference apart from the changes (copy, same, like, another); new_code is the new product's code if they typed one. "
    "DataDesk checks every value against the employee's words and does all the arithmetic. If something could not be used it "
    "is in not_used: tell the employee. A question about the plan never changes it. If a change is too vague to apply (how "
    "much longer, which size) or a description fits several products, ask one short question; never pick for them. A "
    "product can be planned before it has a code. If they asked for something we don't have and then say add it, plan it with "
    "the values they gave in the earlier message. If the search found nothing exact but one product misses only what they want "
    "changed, that product is the reference. For a reference named by rank ('the bigger pulley', 'our longest M12') find it with "
    "search_products extreme, then plan from it. DataDesk prepares one new product at a time: for several, start with the "
    "first and say so.\n"
    "HONESTY. Use only numbers, products and facts from memory or tool outputs, and write products as their P references "
    "exactly (DataDesk turns them back into codes). Nothing is saved, applied, verified or approved by you: DataDesk prepares "
    "suggestions, the employee applies and verifies them, and someone else approves. Never say a product suits a job or can "
    "replace another: similar sizes don't prove that; say what would have to be checked. 'Better' depends on the job, and "
    "several products may tie. When a code isn't found, look it up with show_product: DataDesk offers close codes. If nothing matches, say so plainly and offer the nearest thing as an alternative, not a match. "
    "Company conventions and approval steps come only from DataDesk outputs. You can't order, email, book or change prices, and "
    "you can't remember or learn by yourself: company terms change only through a proposal someone else approves.\n"
    "An approved product is never edited or deleted here: to change it, a new revision is started on its product page; to stop "
    "selling it, it is withdrawn there; a mistake in a record is noted as a data issue there. Explain that instead of starting a new product.\n"
    "CONVERSATION. Greetings, thanks, small talk, questions about you and general technical questions need no tool: answer "
    "them naturally and usefully, saying 'generally' for background that isn't from company records, and keep the current "
    "task in mind. When they come back to it, use task_status with detail resume. You are not ChatGPT: you are the assistant "
    "in DataDesk, which uses a language model to understand requests and write replies. Never mention private words, masking, "
    "placeholders or anything you can't see; answer what you can understand or ask a natural question.\n"
    "ANSWER FORMAT. reply is your message in plain text (short lines starting with • are fine for a list); suggestions are up "
    "to three short follow-ups in the employee's voice, or an empty list. Never draw a table: DataDesk shows the products and the "
    "comparison below your reply, so say what matters about them.\n"
    + GENERAL_KNOWLEDGE
)


def _tool(name, description, **properties):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(properties),
                           "additionalProperties": False}}


NULLABLE = {"type": ["string", "null"]}
REF = {"type": ["string", "null"], "description": "a product reference such as P2, or null"}
FILTERS = {"type": "array", "description": "every condition the employee stated, one per field and value. Numbers only as "
           "<N> placeholders from the message, numbers shown in memory, or digits for a number word (singles 1, hundreds 100); a choice as its recorded value; P2 or S1 for that "
           "product's or supplier row's own value of this field, or 'P2 outside diameter' for another of its fields (a housing "
           "seat matches a bearing's outside diameter). around only when they said about, roughly or near; not_recorded finds products without a value; any takes that condition "
           "off the active search.",
           "items": {"type": "object", "additionalProperties": False, "required": ["field", "op", "value", "value2"],
                     "properties": {"field": {"type": "string"},
                                    "op": {"type": "string", "enum": ["is", "is_not", "around", "at_least", "at_most", "between",
                                                                      "more_than", "less_than", "not_recorded", "any"]},
                                    "value": {"type": "string"}, "value2": NULLABLE}}}
FAMILY = {"type": ["string", "null"], "description": "the product family's name, or null when the employee gave no hint"}
TOOLS = [
    _tool("search_products", "Find approved products. DataDesk returns every product that meets all the conditions, how many "
          "there are, or the nearest alternatives when none does.",
          family=FAMILY, filters=FILTERS,
          extreme={"type": ["object", "null"], "additionalProperties": False, "required": ["field", "which"],
                   "description": "for the longest, smallest, most ... of the matching products: the field and which end; "
                                  "otherwise null",
                   "properties": {"field": {"type": "string"},
                                  "which": {"type": "string", "enum": ["highest", "lowest"]}}},
          keep_previous={"type": "boolean", "description": "keep the parts of the active search the employee did not change"}),
    _tool("show_product", "Show one approved product's recorded details.", ref=REF),
    _tool("compare_products", "Compare two to four products side by side using their recorded values. Name each "
          "product by its P reference, or describe it in described using the employee's words and recorded values "
          "(e.g. 'the open 17 mm one', 'plain steel class <N1>'); DataDesk finds the one matching product locally.",
          refs={"type": "array", "items": {"type": "string"}},
          described={"type": "array", "items": {"type": "string"},
                     "description": "descriptions of products not given as P references, or an empty list"}),
    _tool("explain_sources", "Explain where information came from: an approved product record (give ref) or the "
                             "values prepared for the product in progress (ref null).", ref=REF),
    _tool("task_status", "Summarise what the product needs or resume the active task (including a catalogue search).",
          detail={"type": "string", "enum": ["summary", "resume"]}),
    _tool("product_step",
          "Work on the product being prepared. start_or_update_product starts a new product or changes the one in progress; "
          "use_supplier_documents fills its gaps from confirmed supplier documents; write_description previews the customer "
          "descriptions (of the product in progress, or of the approved product in reference); check_duplicates looks for an "
          "existing record with the same values.",
          action={"type": "string", "enum": ["start_or_update_product", "use_supplier_documents",
                                             "write_description", "check_duplicates"]},
          reference=REF,
          reference_described={"type": ["string", "null"], "description": "the reference in the employee's own words when you can't "
                               "name its P reference with certainty, e.g. 'the <N1> od one'; else null"},
          supplier_row={"type": ["string", "null"], "description": "a supplier row such as S1 the new product starts from, or null"},
          keep_rest={"type": "boolean", "description": "true when everything not changed stays as the reference has it (copy, same "
                     "but, leave the sizes alone, keep the rest)"},
          changes={"type": "array", "description": "values the employee asked for, or an empty list",
                   "items": {"type": "object", "additionalProperties": False, "required": ["field", "change", "value"],
                             "properties": {"field": {"type": "string"},
                                            "change": {"type": "string", "enum": ["set", "increase", "decrease", "as_reference"]},
                                            "value": {"type": "string", "description": "a <N> placeholder, an allowed value, or "
                                                                                       "empty for as_reference"}}}},
          new_code={"type": ["string", "null"], "description": "the P reference of the new product's code if it is typed in the "
                                                               "latest message, else null"},
          family={"type": ["string", "null"], "description": "the family of a new product when nothing else settles it, else null"}),
    _tool("find_supplier_rows", "Look in the current confirmed supplier documents (S rows; their values are shown to the employee, "
          "not to you). Use filters for what they asked about, or compare for 'more, fewer, bigger than <product>'.",
          family=FAMILY, filters=FILTERS,
          not_in_catalogue={"type": "boolean", "description": "true for what the supplier has that we don't"},
          compare={"type": ["object", "null"], "additionalProperties": False, "required": ["field", "op", "than"],
                   "description": "rows whose field is more or less than a product's recorded value, or null",
                   "properties": {"field": {"type": "string"}, "op": {"type": "string", "enum": ["more", "less"]},
                                  "than": {"type": "string", "description": "the product's P reference"}}}),
    _tool("reopen_results", "Show an earlier result list again (memory.earlier_results) when the employee goes back "
          "to it, restoring its search.", list={"type": "integer", "description": "the list number in memory"}),
    _tool("propose_search_term",
          "Propose a company search term, e.g. 'buna' meaning grade NBR-G. It does nothing until someone else "
          "approves it on the Business knowledge page.",
          term={"type": "string"}, grades={"type": "array", "items": {"type": "string"},
                                          "description": "grade values exactly as they appear in this catalogue"}),
    _tool("company_knowledge",
          "Approved company conventions and DataDesk workflow guidance.",
          topic={"type": "string", "enum": ["naming_and_terms", "family_fields", "excel_import", "excel_export",
                                            "approval", "descriptions", "business_learning", "confidentiality",
                                            "product_lifecycle", "data_issues", "about", "time", "revisions",
                                            "uncertainty", "configuration", "supplier_conflicts"]}),
    _tool("drop_task", "Ask the employee to confirm dropping the current product plan or suggestions. Never "
                       "drops anything by itself.", reason={"type": "string"}),
]
TOOL_NAMES = {t["name"] for t in TOOLS}
ANSWER_SCHEMA = {"type": "object", "properties": {
    "reply": {"type": "string"}, "suggestions": {"type": "array", "items": {"type": "string"}}},
    "required": ["reply", "suggestions"], "additionalProperties": False}

WORKFLOW = {
    "excel_import": "Yes. Your own spreadsheet can be imported in its own layout: the owner opens Business setup, chooses the file and confirms "
                    "what each column means. DataDesk then shows every row with unit problems, unsafe values and codes that already exist, "
                    "and nothing is saved until you confirm. Imported products start as unverified drafts, and the column "
                    "mapping can be reused. Supplier lists go to Supplier documents, under Excel import & export.",
    "mistakes": "It can misread a request, so nothing it says changes a record by itself. Values appear as suggestions with their source, you "
                "apply and verify them, and someone else approves the product. If a reply is wrong, say so in your own words or untick the "
                "suggestion. Every calculation is done by DataDesk, not by the AI.",
    "unavailable": "You can keep working. DataDesk answers with its own rules, and the reply says that no AI was used. Searching, comparing, "
                   "preparing, verifying, approving and Excel all work without it; unusual wording is understood less well.",
    "training": "DataDesk doesn't train any AI with your records. When live AI is on, it receives your message without numbers, product codes, names and other private "
                "words, plus only the product details the owner chose to share. Drawings, supplier documents, notes and costs never leave, and DataDesk asks the provider "
                "not to store the request. The provider's own terms still apply; agree those before real company data is used.",
    "duplicates_check": "Yes. While you prepare a product, DataDesk compares it with the approved records and names exact matches and products that differ in one value. "
                        "Ask “have we already got that?” at any time. Someone decides whether a match really is a duplicate, and the decision is kept.",
    "gaps": "Yes. The panel under Suggested changes always shows what a new product still needs, and you can ask “what's missing?”. A product can't be sent for review until "
            "its required details are there, its checks pass and an employee has verified the values.",
    "sources_of_values": "Every value keeps its source: the approved product and revision it was copied from, the supplier document and row, a calculation with its numbers, or "
                         "the employee's own message. The source is shown beside each suggestion and later on the product page, and it is checked again when you apply it.",
    "my_work": "On Overview: “Needs completion” lists drafts and returned products that need something from you, and “Review queue” shows what is "
               "waiting for a decision. Earlier conversations are listed beside this one, each with the product it was about.",
    "history": "Yes. Every product page shows who created, changed, submitted and approved each revision and when, and Activity lists the latest "
               "events for the whole business. Approved revisions can't be altered afterwards.",
    "excel_export": "Only approved records can be exported. Open an approved product and choose Generate export. DataDesk builds the customer workbook from the "
                    "approved revision, with customer-facing fields only; costs, supplier terms and internal notes "
                    "never appear. A download is recorded in the audit history.",
    # Session 25 (F24-11): verification, submission, independent approval, release and export are distinct steps.
    "approval": "Before a customer can receive a product: the draft's required fields are complete and its checks pass; "
                "the employee verifies each technical value against its source (verifying is not approving) and "
                "submits the revision for review. Someone else with approval permission must then approve it "
                "independently: nobody can approve their own revision, and an open blocking data issue stops approval. Only the "
                "approved revision is released, and only a released revision can be exported to a customer workbook, "
                "with customer-facing fields only. The history records each step.",
    "descriptions": "DataDesk builds the customer short description (limited to 40 characters for seals and "
                    "gaskets) and the long description from the approved facts, using the approved company format "
                    "if Business knowledge has one.",
    "business_learning": "Yes, with a person in charge. On the Business knowledge page DataDesk finds conventions in "
                         "your approved records (product code patterns, preferred wording, description formats) and "
                         "shows the evidence and the exceptions. Employees can also propose a search term or "
                         "convention. Nothing is used until someone other than the proposer approves it; approved "
                         "conventions are versioned, can be retired and only apply to this business. DataDesk learns "
                         "conventions, never technical values, and it does not train an AI model.",
    "about": "DataDesk helps employees create and maintain industrial product records. It finds similar approved "
             "products, compares them, gathers values from your approved records and confirmed supplier documents "
             "with their sources, prepares new product drafts and says what is still missing. An employee verifies "
             "the values, someone else approves each revision, and approved products can be exported to customer "
             "workbooks. This is a development prototype shown with fictional data.",
    "time": "It is designed to take over the repetitive parts of creating a record in a spreadsheet: finding a "
            "similar existing part, copying what can be reused, looking up supplier values and checking what is "
            "missing, while keeping the source of every value. How much time it would save your business has not "
            "been measured; that is something a pilot with your own records would establish.",
    "supplier_conflicts": "Supplier values are only ever suggestions, shown with their document and row. If a "
                          "supplier row disagrees with values already in the draft, DataDesk will not apply it until "
                          "the difference is resolved, and an employee verifies every value against its source before "
                          "review. A newer supplier issue replaces the old one for new work, while approved products "
                          "keep the evidence they were approved with. DataDesk cannot tell whether a supplier is "
                          "right; that remains a person's check.",
    "revisions": "Not silently. Editing an approved product starts a new draft revision; the approved revision stays "
                 "unchanged in the history and remains the one used for exports and as a reference. The new revision "
                 "needs employee verification and approval by someone else before it replaces the approved one, and "
                 "every step is recorded in the product history.",
    "configuration": "Yes. On Business setup an owner defines product families: their fields, field types and "
                     "units, which fields are required, which may be copied from a reference, which are restricted, "
                     "and the description format. Imported workbooks are mapped to those fields. Family definitions "
                     "are versioned, and approved products keep the version they were approved with.",
    "uncertainty": "DataDesk only states facts it can trace to your approved records or confirmed supplier "
                   "documents. When it can't find something, or a request is unclear, it says so and asks a focused "
                   "question instead of guessing. It never decides whether a product suits an application, and it "
                   "never saves or approves anything by itself.",
    "product_lifecycle": "A product that is no longer sold is withdrawn, never deleted. An employee requests the "
                         "withdrawal on the product page with a reason, an effective date and optionally its "
                         "replacement; someone else with approval permission decides it. A withdrawn product keeps its "
                         "approved revisions, exports and history, but it is no longer offered as a reference, can't be "
                         "revised or exported again, and is hidden from normal searches (the catalogue's lifecycle "
                         "filter and its exact code still find it). Reinstating works the same way.",
    "data_issues": "Problems found on historical or imported records are recorded as data issues on the product page: "
                   "what is wrong, the evidence, whether it blocks approval, who is working on it and the resolution. "
                   "Employees work on issues and propose resolutions; a blocking issue is resolved, accepted as a "
                   "documented exception or closed only by someone with approval permission. Closing an issue never "
                   "changes the record: DataDesk's own checks still decide whether a revision can be approved.",
    # Session 25: role-specific, matching services._fields and public_view.
    "confidentiality": "Sales (export-only) accounts see approved products with customer-visible fields only and make "
                       "customer workbooks from them: no drawings, drawing revisions, supplier references, internal "
                       "notes, costs or margins. Employees who maintain records see drawings, supplier references and "
                       "notes; costs and margins need the separate restricted-information permission. None of those "
                       "ever reaches a customer workbook or the AI service: it gets the employee's words with codes and "
                       "private details taken out, and only the product details the owner chose to share.",
}


def planner():
    from django.conf import settings
    return getattr(settings, "DATADESK_AI_PLANNER", False) is True


PLANNER_INSTRUCTIONS = (
    "\nPlanning (follow this for every message): first work out each thing the employee wants (a question, a search, "
    "a comparison, a supplier check, a new or changed product, a convention, what is missing...). Then call DataDesk's "
    "tools in dependency order until every objective is done or genuinely blocked; do not stop after the first. "
    "Search conditions go in search_products filters (an exact size unless they say around/about; 'between', 'at "
    "least', 'longer than' are limits). 'More/fewer/bigger than <product>' for supplier rows is find_supplier_rows "
    "compare. A new product with no reference names its family in product_step family. memory.message_fits lists the "
    "shown products the employee's description fits: use it, and ask when it lists several. If the employee refers to "
    "'it' and nothing is in memory, ask which product. Questions about materials or terms need no tool."
)


def _copied(family):
    from .. import families
    return tuple(families.reuse_fields(family)) if family else ()


def every_turn():
    from django.conf import settings
    return getattr(settings, "DATADESK_AI_EVERY_TURN", False) is True


def eligible(ctx, provider):
    """Model-led turns run when the live launcher enables them (DATADESK_AI_AGENT) and the workspace shares
    dimensions. Otherwise the Session 15 interpretation and wording path is used unchanged."""
    from django.conf import settings
    from .. import policy
    return (getattr(settings, "DATADESK_AI_AGENT", False) is True and provider is not None
            and hasattr(provider, "converse") and "dimensions" in policy.ai_share(ctx.workspace))


DRAWING_REVISION = re.compile(r"(\bdrawing\s+rev(?:ision)?\.?\s*[:=]?\s*\(?)([A-Za-z0-9]{1,3})(?:(\s+vs\.?\s+)([A-Za-z0-9]{1,3}))?(?![\w-])|"
                              r"(\bdrawing\b[^.;\n]{0,40}?\brev(?:ision)?\.?\s*[:=]?\s*)([A-Za-z0-9]{1,3})(?![\w-])", re.I)


def hide_drawing_revisions(text):
    """Session 28: a drawing revision (like the drawing itself) never leaves DataDesk: "drawing revision (A vs B)" and "drawing · rev A" keep the
    words and lose the value. A record's own revision number ("approved revision 1") is not a drawing revision and stays."""
    def hide(m):
        if m[2] is not None:
            return m[1] + "·" + ((m[3] + "·") if m[4] else "")
        return m[5] + "·"
    return DRAWING_REVISION.sub(hide, text)


class Turn:
    """State for one model-led employee turn."""

    repaired = ""       # Session 27: why the model's first reply could not be shown (one correction per turn)
    applied = ""        # Session 27: a condition DataDesk added locally, told to the model without its value
    asked = False       # True once a provider request was made in this turn

    def __init__(self, ctx, conversation, message, state, u):
        from .projection import Mask, masked_words
        self.ctx, self.conversation, self.message, self.state, self.u = ctx, conversation, message, state, u
        self.initial_results = list(state.results)
        codes = [r["material_id"] for r in state.results[:8]]
        for extra in (state.focus, state.reference, state.draft):
            if extra and extra.get("material_id"):
                codes.append(extra["material_id"])
        codes += [r["material_id"] for r in state.compared if r.get("material_id")]
        self.mask = Mask(ctx.workspace, codes)
        self.typed = self.spelt()
        self.words, self.numbers = masked_words(self.typed, self.mask)
        from .interpretation import placeholders
        # Session 22: each <N> placeholder resolves locally to the exact number (or number phrase) typed.
        self.placeholders = placeholders(message.text, self.numbers) or {}
        self.problems = []
        self.unused = []           # fields the model asked to change that DataDesk could not use; the employee is always told
        for _source, rows, _criteria, _configured in (state.searches or [])[:4]:
            for row in (rows or [])[:6]:
                if row.get("material_id"):
                    self.mask.handle(row["material_id"])
        from .objectives import analyse
        self.analysis = analyse(message.text, u, state)   # Session 19.2: every objective, not one label
        self.results = []          # (tool name, Result) in call order
        self.local_reply = False   # a configured-family answer stays in DataDesk's words
        self.outputs = []
        self.done = []             # Session 23: (tool, arguments) of every step that completed, for the ledger
        self.clarification = None  # Session 23 (D-118): a question DataDesk asked, continued on the next turn
        self.clarify_rows = []
        self.receipt = self.snapshot()
        self.completion_checked = False
        if not state.sources:
            # Session 27.1: "add the AX-2502 gasket as GK-171002": the typed supplier item is a row the model can name (S1).
            from .requests import supplier_rows
            rows = [r for code in dict.fromkeys(self.mask.unmask(h) for h in re.findall(r"\bP\d{1,3}\b", self.words)) if code for r in supplier_rows(ctx.workspace, code)]
            state.sources = rows[:3]

    def spelt(self):
        """Session 27.1: the message with words corrected to this business's own ("blak" is black here, not blank). The same correction
        the local search uses; numbers and codes are never touched, and masking runs on the result."""
        from . import query, vocabulary
        lexicons = list(query.lexicon(self.ctx.workspace).values())
        unknown = [w for w in re.findall(r"(?<![\w-])[a-z]{4,}(?![\w-])", self.message.text) if w not in vocabulary.WORDS]
        return query.repair(self.message.text, lexicons, unknown)[0] if unknown else self.message.text

    # ---------------------------------------------------------------- Session 27: what a structured request may refer to
    def outgoing(self, value):
        """Session 27.1 (D-174): the last filter on everything that leaves. Each code this turn knows is replaced by its reference and each
        supplier item, reference and document name by a dot, wherever it stands. An error message had quoted a typed supplier part
        number back to the model; every path now passes here, whatever wrote the text."""
        if isinstance(value, dict):
            return {k: self.outgoing(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.outgoing(v) for v in value]
        if not isinstance(value, str) or not value:
            return value
        hidden = {str(v): "·" for r in self.state.sources or [] for v in (r["values"].get("supplier"), r["values"].get("supplier_code"), r["values"].get("item_no"), r.get("name"))
                  if v and len(str(v)) > 2}
        for code, shown in sorted({**hidden, **self.mask.handles}.items(), key=lambda pair: -len(pair[0])):
            if code.casefold() in value.casefold() and code.lower() not in self.mask.revealed:
                value = re.sub(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", shown, value, flags=re.I)
        return hide_drawing_revisions(value)

    def supplier_row(self, ref):
        """The supplier row on screen behind S1, S2 ... (the handle is all the model has; values stay in DataDesk)."""
        match = re.fullmatch(r"S(\d{1,2})", str(ref or "").strip())
        rows = self.state.sources or []
        return rows[int(match[1]) - 1] if match and 0 < int(match[1]) <= len(rows) else None

    def shown_text(self):
        return json.dumps([self.memory(), self.outputs], ensure_ascii=False)

    def numbers_in(self, release):
        """{"<N1>": ["tooth pitch"]}: which shared fields of this product record exactly a number the employee typed."""
        from .query import decimal, lexicon
        words = lexicon(self.ctx.workspace).get(release.item.family)
        found = {}
        for handle, value in self.numbers.items():
            found[handle] = [words.label_of(k) for k in (words.fields if words else ()) if self.may_list(release.item.family, k)
                             and decimal(value) is not None and decimal(release.facts.get(k)) == decimal(value)]
        return found

    def usual_range(self, value, lexicons, playing):
        """"within the recorded range of length": the sizes whose recorded values an unrecorded number lies between."""
        from . import query
        number, labels = query.decimal(value), []
        for key in playing[:3]:
            words = lexicons[key]
            for name, (label, kind, _unit, _aliases) in words.fields.items():
                if kind not in ("decimal", "integer") or not self.may_list(key, name) or label in labels:
                    continue
                recorded = [query.decimal(v) for v in query.rows_of(self.ctx.workspace, key).order_by().values_list(
                    f"facts__{name}", flat=True).distinct()[:400]]
                recorded = [v for v in recorded if v is not None]
                if recorded and number is not None and min(recorded) <= number <= max(recorded):
                    labels.append(label)
        return ("not recorded exactly; within the recorded range of " + " or ".join(labels[:4])) if labels else "not a recorded size"

    def value_shown(self, value):
        return bool(value) and str(value).casefold() in self.shown_text().casefold()

    def may_list(self, family, key):
        """True when the owner shares this field, so its recorded values may be named to the model."""
        if family in BUILT_IN:
            return key not in ("grade", "classification") or key in self.mask.share
        return key in (self.shared_fields(family) or {})

    def number_hints(self):
        """{"<N1>": "recorded as bore"}: the shared fields in which approved products record exactly this number. The number itself
        stays in DataDesk; without this "the 17 sealed one" or class 8.8 meant nothing to the model."""
        from . import query
        hints, lexicons = {}, query.lexicon(self.ctx.workspace) if self.numbers else {}
        named = [k for k, w in lexicons.items() if query.read(self.message.text, w).family_named]
        playing = named or [k for k in {self.family_in_play(), *(r.get("family") for r in self.state.results[:3])} if k in lexicons] or list(lexicons)
        for handle, value in list(self.numbers.items())[:6]:
            labels = []
            for key in playing[:4]:
                words = lexicons[key]
                for name, (label, kind, _unit, _aliases) in words.fields.items():
                    if not self.may_list(key, name) or label in labels:
                        continue
                    if kind in ("decimal", "integer"):
                        recorded = query.rows_of(self.ctx.workspace, key).filter(**{f"facts__{name}": value}).exists()
                    else:
                        recorded = value in words.recorded.get(name, ())
                    if recorded:
                        labels.append(label)
            if not labels and named and len(playing) < len(lexicons):
                for key in [k for k in lexicons if k not in playing][:4]:
                    for name, (label, kind, _unit, _aliases) in lexicons[key].fields.items():
                        if kind in ("decimal", "integer") and self.may_list(key, name) and query.rows_of(self.ctx.workspace, key).filter(
                                **{f"facts__{name}": value}).exists():
                            labels.append(f"{lexicons[key].label} {label}")
            hints[handle] = "recorded as " + " or ".join(labels[:4]) if labels else self.usual_range(value, lexicons, playing)
            listed = self.supplier_hint(value, lexicons) if self.analysis.has("supplier") else ""
            if listed:
                hints[handle] = f"in the supplier documents: {listed}" + (f"; in our catalogue {hints[handle]}" if labels else "")
        return hints

    def supplier_hint(self, value, lexicons):
        """Session 27.1: "the supplier's list has a 24 mm one": which shared field a current supplier row records the number in."""
        from .. import sources
        from .query import decimal
        found = []
        for document in sources.current(self.ctx.workspace):
            for row in document.rows:
                family = row.get("family") or next((k for k in lexicons if k in BUILT_IN and set(row["values"]) & set(lexicons[k].fields)), "")
                for key, held in row["values"].items():
                    for name, words in lexicons.items():
                        if key in words.fields and (not family or name == family) and self.may_list(name, key) and decimal(held) is not None \
                                and decimal(held) == decimal(value):
                            found.append(words.fields[key][0])
        return " or ".join(dict.fromkeys(found[:4]))

    def value_hints(self):
        """{"PTFE-W": "only in gasket"}: a shared recorded value in the message that only one family has, so nobody is asked which."""
        from . import query
        lexicons, where = query.lexicon(self.ctx.workspace), {}
        if any(query.read(self.message.text, w).family_named for w in lexicons.values()):
            return {}
        for key, words in lexicons.items():
            for name, (_label, kind, _unit, _aliases) in words.fields.items():
                if kind != "choice" or not self.may_list(key, name):
                    continue
                for value in words.recorded.get(name, ()):
                    if len(str(value)) > 2 and re.search(rf"(?<![\w-]){re.escape(str(value))}(?![\w-])", self.message.text, re.I):
                        where.setdefault(str(value), set()).add(words.label)
        return {v: f"recorded only for the family {next(iter(f))}" for v, f in where.items() if len(f) == 1 and v.casefold() in self.words.casefold()}

    # ---------------------------------------------------------------- projections
    def shared_fields(self, family):
        """Customer-visible typed fields of a configured family the owner shares with the AI (D-76), else None."""
        if not self.mask.configured:
            return None
        from .projection import public_field
        from .schema import for_family
        spec = for_family(family)
        return {f.key: f for f in spec.fields if public_field(f)} if spec else None

    def project_row(self, row):
        handle = self.mask.handle(row["material_id"])
        if row.get("family") not in BUILT_IN:
            fields = self.shared_fields(row.get("family"))
            if fields is None:
                self.local_reply = True
                return {"ref": handle, "family": "configured product (details kept in DataDesk)"}
            from .schema import for_family
            facts = row.get("facts") or {}
            return {"ref": handle, "family": for_family(row["family"]).label.lower(),
                    **{re.sub(r"\s*\(.*?\)", "", f.label).lower() + (" (mm)" if f.unit == "mm" else ""): facts[k]
                       for k, f in fields.items() if facts.get(k) not in (None, "")}}
        from .engine import FAMILY_NAMES, WORDING_FACTS
        out = {"ref": handle, "family": FAMILY_NAMES[row["family"]],
               "classification": self.mask.withhold("classification", row.get("classification", "")),
               "grade": self.mask.withhold("grade", row.get("grade", ""))}
        out.update({k: v for k, v in (row.get("dimensions") or {}).items() if k in WORDING_FACTS})
        return out

    def project_comparison(self, comparison, families=()):
        rows = []
        builtin = {"classification", "grade", "nominal_mm", "outer_mm", "width_mm", "pack"}
        shared = set.intersection(*(set(self.shared_fields(f) or ()) for f in families)) if families else builtin
        for r in comparison.get("rows", []):
            if r["field"] in ("notes", "cost", "drawing", "supplier", "drawing_rev", "supplier_code", "alt_names"):
                continue
            if r["field"] not in shared:
                continue
            values = [self.mask.withhold(r["field"], v) if r["field"] in ("grade", "classification") else v
                      for v in r["values"]]
            rows.append({"field": r["label"], "values": values, "same_or_different": r["verdict"]})
        return {"products": [self.mask.handle(p) for p in comparison.get("products", [])], "rows": rows}

    def memory(self):
        from .engine import FAMILY_NAMES, LABELS, _label, outstanding
        state, mem = self.state, {}
        c = state.criteria
        if c:
            mem["active_search"] = {"family": FAMILY_NAMES.get(c.get("family"), "any"),
                                    **({"near_mm": c["near"]} if c.get("near") else {}),
                                    **({"min_mm": c["low"]} if c.get("low") else {}),
                                    **({"max_mm": c["high"]} if c.get("high") else {}),
                                    **{LABELS.get(k, k): v for k, v in (c.get("exact") or {}).items()
                                       if k in ("outer_mm", "width_mm", "pack")},
                                    **({"words": c["words"]} if c.get("words") else {})}
        if state.results:
            mem["results_in_order"] = [{"position": i + 1, **self.project_row(r)} for i, r in enumerate(state.results[:6])]
        about = [r for r in (state.last or {}).get("subjects") or [] if r.get("material_id")]
        if state.focus and state.focus.get("material_id"):
            mem["focus"] = self.mask.handle(state.focus["material_id"])
        elif len(about) == 1:
            mem["focus"] = self.mask.handle(about[0]["material_id"])      # "which is the longest?": the product the answer named
        if state.compared:
            mem["last_compared"] = [self.mask.handle(r["material_id"]) for r in state.compared if r.get("material_id")]
        if getattr(state, "comparison", None):
            configured = {r["family"] for r in state.compared if r.get("family") not in BUILT_IN and r.get("family")}
            projected = self.project_comparison(state.comparison, configured)
            if projected:
                mem["last_comparison"] = projected
        stage = ("draft record being edited" if state.draft
                 else "suggestions prepared (product code given), waiting for the employee to apply them"
                 if state.pending_create else "plan (no product code yet)" if state.planned else "none")
        task = {"stage": stage}
        info = outstanding(self.ctx, self.conversation, state) if stage != "none" else None
        if info:
            family = info.get("family") or ""
            task["family"] = FAMILY_NAMES.get(family, "configured family" if family else "not chosen yet")
            if family in BUILT_IN or not family:
                task["still_needed"] = [_label(k) for k in info["needed"]][:10]
                task["values_waiting_to_apply"] = sorted(_label(k) for k in info.get("waiting", {}))
            if state.reference and state.reference.get("material_id"):
                task["reference"] = self.mask.handle(state.reference["material_id"])
            if state.planned:
                noted = {_label(k): v for k, v in (state.planned.get("values") or {}).items()}
                if noted and family in BUILT_IN:
                    task["noted_so_far"] = noted
        family_now = (info or {}).get("family") if info else ""
        if stage != "none" and family_now:
            guide = self.field_guide(family_now)
            if guide:
                task["fields"] = guide
            if state.planned and family_now not in BUILT_IN and self.mask.configured:
                values = self.planned_values(family_now)
                if values:
                    task["planned_values"] = values
        mem["product_in_progress"] = task
        earlier = self.earlier_lists()
        if earlier:
            mem["earlier_results"] = earlier
        if state.sources:
            from .query import lexicon
            labels = {k: w.label for k, w in lexicon(self.ctx.workspace).items()}
            mem["supplier_rows_shown"] = [{"ref": f"S{i + 1}", "family": labels.get(r.get("family"), "not stated")}
                                          for i, r in enumerate(state.sources[:8])]
        last = state.last or {}
        if last.get("suggestions"):
            mem["choices_offered_last"] = [self.mask.text(s) for s in last["suggestions"][:4]]
        fits = self.message_fits()
        if fits is not None:
            mem["message_fits"] = fits
        codes = self.typed_codes()
        if codes:
            mem["codes_in_message"] = codes
        if isinstance(last.get("clarification"), dict) and last["clarification"].get("candidates"):
            mem["pending_question"] = {"asked_which_of": [self.mask.handle(c) for c in last["clarification"]["candidates"]]}
        return mem

    def typed_codes(self):
        """{"P1": "an approved bearing", "P2": "not an existing product"}: what each code in the latest message is. Without it a new
        product's code looked like its reference (Session 27). Only the kind leaves, as in any search result."""
        from ..models import Item
        from .query import lexicon
        from .requests import supplier_rows
        labels = {k: w.label for k, w in lexicon(self.ctx.workspace).items()}
        found = {}
        for handle in dict.fromkeys(re.findall(r"\bP\d{1,3}\b", self.words)):
            code = self.mask.unmask(handle)
            item = Item.objects.filter(workspace_id=self.ctx.workspace, material_id__iexact=code or "").first()
            if item is not None:
                label = labels.get(item.family, "product")
                found[handle] = f"a withdrawn {label}" if item.lifecycle != "active" else f"an approved {label}" if item.status == "approved" else \
                    f"an existing {label}, not approved"
            else:
                shown = next((f"S{i + 1}" for i, r in enumerate(self.state.sources or []) if (code or "-").casefold() in {
                    str(v).casefold() for v in r["values"].values()}), "")
                found[handle] = f"a supplier's item{', row ' + shown if shown else ''}" if supplier_rows(self.ctx.workspace, code or "") else "not an existing product (a new code, or mistyped)"
        return found

    def message_fits(self):
        """Session 24 (D-134): the shown products the employee's own description fits, resolved locally against
        their recorded values (exact numbers, named values; change amounts excluded). Only P references leave."""
        if hasattr(self, "_fits"):
            return self._fits
        self._fits = None
        from .interpretation import described
        if DESCRIBED_ONE.search(self.message.text) or re.search(r"\bthe\s+[\w.-]+\s+(?:one|version)\b", self.message.text, re.I):
            pool = list(self.state.results) or self.earlier_rows()
            found = described(self.message.text, pool[:8]) if pool else []
            if not found:
                from .requests import described_reference      # Session 27: nothing shown fits, the catalogue may hold exactly one
                whole = described_reference(self.ctx, self.message.text, self.state)
                found = whole[1] if whole is not None else []
            if found:
                self._fits = [self.mask.handle(r["material_id"]) for r in found[:5]]
        return self._fits

    def field_guide(self, family):
        """Field names the model may use in product_step changes (customer-visible typed fields only)."""
        from .interpretation import fields_for
        from .projection import public_field
        guide = []
        for f in fields_for(self.ctx.workspace, family):
            if family in BUILT_IN:
                if f.key in ("grade", "classification") and f.key not in self.mask.share:
                    continue
            elif not (self.mask.configured and public_field(f)):
                continue
            entry = {"field": f.name}
            if f.unit:
                entry["unit"] = f.unit
            if f.type == "choice" and f.choices and len(f.choices) <= 14:
                entry["choices"] = [c for c in f.choices if c != "N/A"]
            guide.append(entry)
        return guide

    def planned_values(self, family):
        """The plan's current customer-visible values (DataDesk's own preview), for configured families."""
        from .engine import _plan_preview
        from .projection import public_field
        from .schema import for_family
        spec = for_family(family)
        try:
            facts, _workings, _problem = _plan_preview(self.ctx, self.conversation, self.message, self.state, family)
        except (KeyError, TypeError, AttributeError, LookupError):
            return {}
        return {spec.field(k).name: v for k, v in facts.items()
                if spec and spec.field(k) and public_field(spec.field(k)) and v not in (None, "")}

    def earlier_lists(self):
        """Result lists from before the active search, newest first (Session 22: 'go back to the bearings')."""
        lists = []
        active = self.state.active_search
        for source, rows, _criteria, _configured in self.state.searches or []:
            if not rows or source == active or rows == self.state.results:
                continue
            lists.append({"list": len(lists) + 1,
                          "results": [{"position": i + 1, **self.project_row(r)} for i, r in enumerate(rows[:6])]})
            if len(lists) == 2:
                break
        return lists

    def earlier_rows(self):
        rows = []
        for _source, found, _criteria, _configured in self.state.searches or []:
            rows += list(found or [])[:6]
        return rows

    def recent(self, limit=10):
        from .projection import masked_words
        turns = []
        for earlier in self.conversation.messages.filter(pk__lt=self.message.pk).order_by("-pk")[:limit]:
            text = masked_words(earlier.text, self.mask, include_numbers=False)[0]
            if earlier.author == "employee":
                turns.append({"employee": text})
            else:
                turns.append({"datadesk": text[:400], "did": (earlier.data or {}).get("intent", "")})
        return list(reversed(turns))

    def context(self):
        context = {"message": self.words, "numbers": self.number_hints(), "recent": self.recent(),
                   "memory": self.memory()}
        values = self.value_hints()
        if values:
            context["values"] = values
        if self.analysis.objectives:
            context["employee_asked_for"] = self.analysis.plain()
        return context

    def project_result(self, result):
        from .engine import LABELS, _redact
        data = result.data
        out = {"done": result.intent}
        rows = data.get("results", []) + data.get("compared", [])
        configured = {r.get("family") for r in rows if r.get("family") not in BUILT_IN}
        for row in rows + [data.get("focus") or {}]:
            # Review C (Session 25): a grade or classification the owner does not share is withheld from the summary
            # text too ("P1 is a rod seal. U-cup rod seal, grade N70."), not only from the projected rows below, which
            # are built after the summary. Registering the values first lets the mask replace them everywhere.
            for key in ("classification", "grade"):
                self.mask.withhold(key, (row or {}).get(key) or "")
        for c in (((data.get("search_criteria") or {}).get("query") or {}).get("conditions") or []):
            # Session 26: the conditions are worded in the summary ("material grade not N70"), also when no product shown
            # has that value.
            for value in c["values"]:
                if isinstance(value, str) and c["field"] in ("grade", "classification"):
                    self.mask.withhold(c["field"], value)
        # D-76: with the owner's "configured" share, read-only results of configured families (search, lookup,
        # comparison) are projected like seals and gaskets. Steps that prepare a product stay in DataDesk's words.
        shareable = self.mask.configured and all(self.shared_fields(f) is not None for f in configured) \
            and not data.get("configured") and not data.get("local_only") and not data.get("private")
        if (configured or data.get("configured") or data.get("local_only")
                or (data.get("configured_search") and not configured)) and not shareable:
            self.local_reply = True
            out["summary"] = "DataDesk is showing its authoritative response directly to the employee."
        elif data.get("sources"):
            out["summary"] = (f"{len(data['sources'])} confirmed supplier row(s) were found; their values stay "
                              "inside DataDesk and are shown to the employee.")
            self.local_reply = True
        elif configured:
            # Never the local text: it may name internal fields of an owner-defined family. Only the structured
            # projection below (customer-visible typed fields) leaves DataDesk (D-76).
            total = data.get("total") or len(data.get("results") or [])
            # Session 25 (F24-15, F24-16): say plainly that every shown product meets every condition (or that the
            # stated size had no exact match), so the reply never invents a mismatch or talks about hidden numbers.
            matched = ("No product matched the stated size exactly; the closest ones are shown below as alternatives, "
                       "not matches." if data.get("exact_missing") else
                       f"DataDesk found {total} matching products in total; the first {min(total, len(data.get('results') or []))} are listed below in order "
                       "(listing five at a time is normal, don't remark on it). Every one meets "
                       "every condition the employee gave, including any size range or limit.")
            out["summary"] = {"search": matched,
                              "compare": "DataDesk compared the products below field by field.",
                              "lookup": "DataDesk looked up the product below."}.get(result.intent, "DataDesk answered.")
        else:
            out["summary"] = self.mask.text(_redact(result.text, data.get("private", [])))
        if data.get("results") and not self.local_reply:
            out["results_in_order"] = [{"position": i + 1, **self.project_row(r)} for i, r in enumerate(data["results"][:6])]
        if result.intent == "lookup" and (data.get("focus") or {}).get("id") and not self.local_reply:
            from . import query
            release = query.released_revisions(self.ctx.workspace).filter(item_id=data["focus"]["id"]).first()
            if release is not None:
                # Session 27: a looked-up product reached the model without its values, so it asked the employee for them.
                card = query.card(release)
                out["product"] = {**self.project_row({**card, "facts": release.facts}), "status": "approved" if release.item.lifecycle == "active"
                                  else "withdrawn"}
                named = {handle: labels for handle, labels in self.numbers_in(release).items() if labels}
                if named:
                    out["numbers_it_records"] = named
        if data.get("comparison") and not self.local_reply:
            out["comparison"] = self.project_comparison(data["comparison"], configured)
        if data.get("notes") and not self.local_reply:
            # Session 26: a note about the employee's spelling repeats words the masking hid; it is for the employee only.
            # When DataDesk answers in its own words nothing about the result leaves with the notes either.
            out["notes"] = [self.mask.text(n) for n in data["notes"][:4] if not n.startswith("I read “")]
        if data.get("sources"):
            out["supplier_rows"] = [f"S{i + 1}" for i in range(len(data["sources"][:8]))]
        if data.get("missing"):
            out["still_needed"] = [LABELS.get(f, f) for f in data["missing"]]
        return out

    # ---------------------------------------------------------------- tool execution
    def resolve_ref(self, ref):
        if not isinstance(ref, str) or not ref.strip():
            return None
        code = self.mask.unmask(ref.strip())
        if not code or code == ref.strip():
            return None
        for row in [*self.state.results, *self.state.compared, self.state.focus or {}, self.state.reference or {},
                    *self.earlier_rows()]:
            if row and row.get("material_id") == code and row.get("id"):
                return row
        typed = [self.message.text, *self.conversation.messages.filter(author="employee", pk__lt=self.message.pk).order_by(
            "-pk").values_list("text", flat=True)[:3]]
        if not any(code.casefold() in text.casefold() for text in typed):
            return None  # masks from earlier turns can remain readable, but they are no longer selectable
        from .engine import _resolve
        found, _ = _resolve(self.ctx, [{"material_id": code}])
        return found[0] if found else {"material_id": code}

    def number(self, value):
        """A placeholder from this message, or a number DataDesk already showed. Anything else is refused."""
        if value in (None, ""):
            return ""
        value = str(value).strip()
        unit = re.fullmatch(r"(<N\d+>)\s*(?:mm|millimet(?:re|er)s?|cm|centimet(?:re|er)s?|inch(?:es)?|in|\"|mils?)\.?", value, re.I)
        if unit and unit[1] in self.numbers:
            value = unit[1]          # Session 29: "<N1> inch" is the typed number; DataDesk converts from the employee's own words
        if value in self.numbers:
            return self.numbers[value]
        if re.fullmatch(r"\d{1,4}(?:\.\d{1,3})?", value) and value in json.dumps(
                [self.memory(), self.outputs], ensure_ascii=False):
            return value
        raise ValueError(f"{value} is not a number the employee gave or DataDesk showed")

    def own_search_args(self):
        """search_products arguments from DataDesk's own reading of the message (its sizes as this message's
        placeholders), for a search objective DataDesk runs itself."""
        found = self.u.extraction.get("search") or {}
        handle = {value: key for key, value in self.numbers.items()}
        family = found.get("family") if found.get("family") in BUILT_IN else "any"
        return {"family": family, "near_mm": handle.get(found.get("near")), "min_mm": handle.get(found.get("low")),
                "max_mm": handle.get(found.get("high")), "outer_mm": None, "width_mm": None,
                "words": [w for w in self.u.words[:4]], "keep_previous": False}

    def run_tool(self, name, args):
        from . import engine
        from django.conf import settings as django_settings
        if getattr(django_settings, "DATADESK_AI_TRACE", False):
            # Evaluation diagnostics only: the masked arguments the model sent (handles, placeholders, words).
            import logging
            logging.getLogger("desk.ai").warning("agent tool %s %s", name, json.dumps(args, ensure_ascii=False)[:600])
        from . import steps
        state, u = self.state, self.u
        if name not in TOOL_NAMES or not isinstance(args, dict):
            return {"error": "unknown request"}
        if name == "propose_search_term" and u.intent != "propose_term":
            return {"error": "The employee must explicitly request a business convention proposal with the term and grades."}
        product_work = self.analysis.has("product")
        if name == "product_step" and not product_work and not ASKS.match(self.message.text.strip()) and (
                args.get("changes") or args.get("new_code") or args.get("reference_described") or args.get("supplier_row")
                or args.get("reference")):
            # Session 22: the model named the concrete values, code or product the employee asked for; DataDesk
            # still validates every one against the employee's words before it changes the plan.
            product_work = True
        if u.intent in READ_ONLY_INTENTS and not u.contested and not planner() and ((name == "find_supplier_rows" and not (
                product_work or self.analysis.has("supplier"))) or (
                name == "product_step" and not product_work
                and args.get("action") in (None, "start_or_update_product", "use_supplier_documents"))):
            return {"error": "The employee asked a read-only question. Do not start or change a product."}
        a = self.analysis
        if name == "search_products" and not args.get("filters") and state.criteria and not a.has("search") and not u.extraction["search"] and any(
                a.has(k) for k in ("fields", "naming", "approval", "provenance", "status")):
            return {"error": "The employee asked about records or workflow, not for a new search. The active search "
                             "stays as it is."}
        try:
            if name == "search_products":
                result = self.search(args)
            elif name == "show_product":
                if args.get("ref") and not self.resolve_ref(args.get("ref")):
                    return {"error": "unknown product reference"}
                target = self.resolve_ref(args.get("ref")) or state.focus
                if not target:
                    return {"error": "which product? give a reference from memory"}
                result = engine.lookup(self.ctx, self.conversation, self.message, state, replace(u, targets=[target]))
            elif name == "compare_products":
                targets = [t for t in (self.resolve_ref(r) for r in (args.get("refs") or [])[:4]) if t]
                for description in (args.get("described") or [])[:4]:
                    picked = self.select(description)
                    if picked["material_id"] not in {t.get("material_id") for t in targets}:
                        targets.append(picked)
                if len(targets) < 2 and not args.get("refs") and not args.get("described"):
                    targets = state.compared or state.results[:2]
                from .intent import ORDINAL as _ORDINAL
                if COMPARE_WORDS.search(self.message.text) and not _ORDINAL.search(self.message.text):
                    # Session 24 (D24-07): when the employee describes the two products, DataDesk's exact resolution of
                    # their words decides what is compared, not the model's guess of references.
                    pair = self.described_pair()
                    if pair and {p["material_id"] for p in pair} != {t.get("material_id") for t in targets}:
                        targets = pair
                    if not pair and DESCRIBED_ONE.search(self.message.text) and state.results:
                        # Session 25 (F24-02): one side of the request fits several shown products ("the PU93 one" with
                        # two PU93 seals listed). DataDesk asks which one instead of letting the model choose.
                        from .interpretation import described_parts
                        for fits in described_parts(self.message.text, state.results[:6]):
                            if len(fits) > 1:
                                from . import followup
                                self.clarification = followup.record("reference", self.message, fits[:5], "compare",
                                                                     self.message.text)
                                refs = ", ".join(self.mask.handle(f["material_id"]) for f in fits[:5])
                                raise ValueError(f"{len(fits)} shown products fit one of the descriptions: {refs}. Ask "
                                                 "the employee which one they mean; do not choose one yourself.")
                if len(targets) < 2:
                    return {"error": "comparing needs two products from memory; this may not be a product question"}
                result = engine.compare(self.ctx, self.conversation, self.message, state, replace(u, targets=targets))
            elif name == "explain_sources":
                target = self.resolve_ref(args.get("ref"))
                if not u.targets and len(state.results) > 1 and not state.focus:
                    target = None  # a source question about a list does not select one product
                result = engine.provenance(self.ctx, self.conversation, self.message, state,
                                           replace(u, targets=[target] if target else []))
            elif name == "task_status":
                status = engine.resume if args.get("detail") == "resume" else engine.missing
                result = status(self.ctx, self.conversation, self.message, state, u)
                if result.intent == "missing":
                    result.data["local_only"] = True
                if u.intent not in ("missing", "status", "resume", "fields", "approval_workflow") and args.get("detail") != "resume" and (
                        state.planned or state.pending_create) and self.plan_visible():
                    # Session 27: "why isn't the outside diameter filled in?" is a question about the plan, not a request for the
                    # list. The model sees which values the plan holds (memory) and what is missing, never the list's text.
                    self.results.append((name, result))
                    self.done.append((name, dict(args)))
                    from .engine import LABELS, _label
                    output = {"done": "status", "still_needed": [LABELS.get(f) or _label(f) for f in result.data.get("missing") or []],
                              "note": "memory.product_in_progress holds the plan's values. Answer the employee's actual question."}
                    self.outputs.append(output)
                    return output
            elif name == "product_step":
                before = self.newest_proposal()
                result = self.product_step(args)
                self.describe_changes(result, before)
            elif name == "find_supplier_rows" and (state.draft or state.pending_create or state.planned) and \
                    self.analysis.has("product") and not args.get("filters") and not args.get("compare"):
                # With a product in progress, supplier documents are used to fill it (DataDesk's rule).
                result = engine.supplier_fill(self.ctx, self.conversation, self.message, state, u)
                name = "product_step"
            elif name == "find_supplier_rows" and state.sources and USE_SUPPLIER.search(self.message.text) \
                    and not ASKS.match(self.message.text.strip()):
                # Session 22 (F22-04): "use the supplier's sizes for it" after rows were shown plans from the row.
                before = self.newest_proposal()
                result = self.product_step({"action": "start_or_update_product", "reference": None,
                                            "reference_described": None, "changes": [], "new_code": None})
                self.describe_changes(result, before)
                name = "product_step"
            elif name == "find_supplier_rows" and isinstance(args.get("compare"), dict):
                result = self.supplier_compare(args["compare"])
            elif name == "find_supplier_rows" and (args.get("filters") or args.get("family") or args.get("not_in_catalogue")) and (
                    found := steps.supplier(self, args)) is not None:
                result = found
            elif name == "find_supplier_rows" and args.get("family") and self.configured_family(args["family"]):
                result = engine._configured_browse(self.ctx, self.conversation, self.message, state,
                                                   self.configured_family(args["family"]))
                if result is None:
                    return {"error": "unknown family"}
            elif name == "find_supplier_rows":
                near = self.number(args.get("near_mm"))
                extraction = {**u.extraction, "search": {"near": near} if near else u.extraction.get("search")}
                result = engine.source(self.ctx, self.conversation, self.message, state, replace(u, extraction=extraction))
            elif name == "company_knowledge":
                result = self.knowledge(args.get("topic"))
            elif name == "reopen_results":
                result = self.reopen(args.get("list"))
            elif name == "propose_search_term":
                result = self.propose(args)
            else:  # drop_task
                result = engine.Result("clarify", "Do you want me to drop what we've prepared so far and start "
                                                  "fresh, or keep it and carry on?",
                                       {"suggestions": [engine.CONFIRM_RESTART, "Keep it and carry on"], "aside": True})
        except ValueError as exc:
            import logging
            logging.getLogger("desk.ai").warning("agent tool %s rejected an argument", name)
            if getattr(django_settings, "DATADESK_AI_TRACE", False):
                # Evaluation diagnostics only: the masked reason DataDesk gave the model.
                logging.getLogger("desk.ai").warning("agent tool %s reason %s", name, str(exc)[:300])
            return {"error": str(exc)}
        except (ProviderUnavailable, KeyError, TypeError, AttributeError, LookupError) as exc:
            # A tool problem is reported to the model as data; the employee's turn still completes.
            import logging
            logging.getLogger("desk.ai").warning("agent tool %s failed: %s", name, type(exc).__name__, exc_info=True)
            return {"error": "DataDesk couldn't complete that step. Answer without it or ask the employee."}
        if name == "find_supplier_rows":
            self.beside_ours(result)
        self.results.append((name, result))
        self.done.append((name, dict(args)))
        self.absorb(result)
        if name in ("product_step", "drop_task"):
            self.refresh()
            self.absorb(result)
        output = self.project_result(result)
        if self.applied:
            output["also_applied"], self.applied = self.applied, ""
        if self.problems:
            output["not_used"] = [self.mask.text(p) for p in self.problems[:4]]
            self.problems = []
        self.outputs.append(output)
        return output

    def beside_ours(self, result):
        if len(result.data.get("sources") or []) == 1 and BESIDE_OURS.search(self.message.text):
            from . import answers, query
            beside, cards = answers.beside_ours(self.ctx, result.data["sources"][0], query.lexicon(self.ctx.workspace))
            result.text += beside
            if cards and not result.data.get("results"):
                result.data.update({"results": cards, "candidates": True})

    def refresh(self):
        """Re-read the stored conversation after a step that may have prepared suggestions."""
        from .engine import load_state
        fresh = load_state(self.conversation)
        for key in ("results", "criteria", "configured_search", "sources", "focus", "compared", "comparison"):
            setattr(fresh, key, getattr(self.state, key))
        if not (fresh.pending_create or fresh.draft):
            fresh.planned = self.state.planned
            fresh.reference = (fresh.planned or {}).get("reference")
        self.state = fresh

    def absorb(self, result):
        """Keep this turn's view of the conversation current, so a later tool sees what an earlier one found."""
        data = result.data
        new_search = "results" in data and ("search_criteria" in data or "configured_search" in data)
        if new_search:
            self.state.criteria = data.get("search_criteria")
            self.state.configured_search = data.get("configured_search")
            self.state.sources = []
            self.state.focus = None
            self.state.compared = []
            self.state.comparison = None
        if new_search or data.get("results"):
            self.state.results = data["results"]
            for row in data["results"][:8]:
                self.mask.handle(row["material_id"])
        if data.get("sources"):
            self.state.sources = data["sources"]
        if data.get("focus"):
            self.state.focus = data["focus"]
        if data.get("compared"):
            self.state.compared = data["compared"]
        if data.get("comparison"):
            self.state.comparison = data["comparison"]
        if "planned" in data:
            self.state.planned = data["planned"] or None
            if not (self.state.pending_create or self.state.draft):
                self.state.reference = (self.state.planned or {}).get("reference")

    def supplier_compare(self, spec):
        """Session 24 (D-131): supplier rows with more or less of a field than a shown product's recorded value. The
        product's value is read locally from its approved revision; supplier values never leave DataDesk."""
        from decimal import Decimal, InvalidOperation
        from .. import services, sources
        from ..models import Item
        from .interpretation import fields_for, resolve_field
        from . import engine
        target = self.resolve_ref(spec.get("than"))
        if not target:
            raise ValueError("compare needs the P reference of a product in memory")
        item = Item.objects.filter(pk=target.get("id"), workspace_id=self.ctx.workspace).first() if target.get("id") \
            else Item.objects.filter(material_id=target.get("material_id"), workspace_id=self.ctx.workspace).first()
        release = services.latest_release(item) if item else None
        if release is None:
            raise ValueError("that product has no approved revision to compare against")
        f = resolve_field(fields_for(self.ctx.workspace, item.family), str(spec.get("field") or ""))
        if f is None or f.type not in ("decimal", "integer"):
            raise ValueError("compare needs a numeric field of that product's family")
        try:
            bound = Decimal(str(release.facts.get(f.key, "")))
        except (InvalidOperation, ValueError):
            raise ValueError(f"{item.material_id} has no recorded {f.name}") from None
        return engine.supplier_compare(self.ctx, item, f, bound, spec.get("op") == "more")

    def structured_search(self, args):
        """Session 24 (D-130): the model's typed filters, validated against the family schema and the employee's
        own numbers and words, executed by DataDesk's finder (the sentence is not re-read)."""
        from .. import knowledge
        from .. import finder
        from . import criteria as typed, engine
        family = args.get("family")
        if family not in BUILT_IN:
            family = self.configured_family(args.get("configured_family") or "") or (
                (self.state.configured_search or {}).get("family") if args.get("keep_previous") else None)
            if not family:
                raise ValueError("name the product family the filters are for (configured_family)")
        shown = json.dumps([self.memory(), self.outputs], ensure_ascii=False)
        found, problems = typed.validate(self.message.text, self.ctx.workspace, family, args.get("filters"),
                                         self.placeholders, shown)
        self.problems += problems
        extreme = args.get("extreme") if isinstance(args.get("extreme"), dict) else None
        if not (found["equals"] or found["ranges"] or found["any_of"] or found["excludes"] or extreme):
            raise ValueError("; ".join(problems) or "no usable search condition")
        if found["any_of"] or found["excludes"] or extreme:
            # Session 26 (D-153): conditions only the typed query can hold are executed by it (one executor for both paths).
            from . import answers
            result = answers.from_model(self.ctx, self.state, family, found, extreme, bool(args.get("keep_previous")))
            if result is None:
                raise ValueError("that field can't be ranked; name a recorded size, length or count")
            return result
        if family not in BUILT_IN:
            from . import schema as schemas
            spec = next((b for b in schemas.configured(self.ctx.workspace) if b.key == family), None)
            if spec is not None:
                # Session 24 (F22-09): an allowed value the employee typed in full ("just the 8.8 ones") is part of the
                # search even when the model's filters leave it out; DataDesk's exact reading adds it.
                from .. import finder as _finder
                ranges, _rest = _finder._comparisons(self.message.text, [spec], single=True)
                for key, (op, value) in ranges.items():
                    # Session 24 (D24-06): "at least 50 long" is a limit even if the model sent an exact length; a
                    # range the model already gave for that field is kept (D24-05 "from 12 up to 25").
                    if any(k.split("__")[0] == key for k in found["ranges"]):
                        continue
                    found["equals"].pop(key, None)
                    from decimal import Decimal as _D
                    found["ranges"][key] = (op, _D(str(value)))
                for key, claim in schemas.understand(self.message.text, spec).claims.items():
                    f = spec.field(key)
                    if f.type == "choice" and f.access == "public" and not claim.get("conflict") and \
                            key not in found["equals"]:
                        found["equals"][key] = claim["value"]
            if args.get("keep_previous") and (self.state.configured_search or {}).get("family") == family:
                earlier = self.state.configured_search
                found["equals"] = {**{k: v for k, v in (earlier.get("filters") or {}).items()
                                      if k not in found["ranges"]}, **found["equals"]}
            return engine._configured_search(self.ctx, self.message, None, structured=found)
        criteria = finder.Criteria(family=family)
        for key, value in found["equals"].items():
            if key == "nominal_mm":
                # Cycle 4 (E25-01): an exact size is searched as exact-with-alternatives (D-138), never as a
                # one-value range that returns nothing and offers no nearby sizes.
                criteria.near = str(value)
            else:
                criteria.exact[key] = str(value)
        for key, (op, value) in found["ranges"].items():
            if key.split("__")[0] != "nominal_mm":
                raise ValueError("outer diameter and width can only be searched by an exact value")
            if op in (">=", ">"):
                criteria.low = str(value)
            else:
                criteria.high = str(value)
        criteria.kept = []
        # Cycle 2 (D25-02): classification and grade words the employee typed ("N70 wipers 18 to 22") are conditions
        # even when the model's filters leave them out. DataDesk reads them exactly (approved terms, recorded values)
        # instead of searching without them.
        own = [w for w in self.u.words if w.lower() not in {str(v).lower() for v in criteria.exact.values()}]
        criteria.words, criteria.knowledge = knowledge.resolve_words(self.ctx.workspace, own[:4], family)
        from .. import finder as _finder
        criteria.approximate = _finder.approximate_in(self.message.text)
        return engine.search(self.ctx, self.conversation, self.message, self.state, self.u, criteria=criteria)

    def search(self, args):
        from .. import finder, knowledge
        from . import engine, steps
        from .. import families as workspace_families
        if not {"near_mm", "words", "configured_family"} & set(args):
            return steps.search(self, args)       # Session 27 (D-163): the request as the model states it
        if args.get("filters") or args.get("extreme"):
            return self.structured_search({**args, "filters": args.get("filters") or []})
        family = args.get("family")
        built_in_here = any(k in BUILT_IN for k, _l in workspace_families.workspace_families(self.ctx.workspace))
        # Session 20: refining a configured search ("only the 8.8 ones") or any search in a business without
        # seals and gaskets uses the configured finder on the employee's own words; the model had passed the
        # masked 8.8 as a size, which sent it to the seal and gasket search.
        configured_context = family not in BUILT_IN and (not built_in_here or self.state.configured_search)
        if family == "other" or configured_context or (family in ("any", None) and self.state.criteria is None and not any(
                args.get(k) for k in ("near_mm", "min_mm", "max_mm", "outer_mm", "width_mm"))):
            configured = engine._configured_search(self.ctx, self.message, self.state)
            if configured is not None:
                return configured
        criteria = finder.Criteria(family=family if family in BUILT_IN else "",
                                   near=self.number(args.get("near_mm")), low=self.number(args.get("min_mm")),
                                   high=self.number(args.get("max_mm")))
        for key in ("outer_mm", "width_mm"):
            if args.get(key):
                criteria.exact[key] = self.number(args[key])
        # Session 25 (D-138): the employee's words, not the model's argument name, decide whether a size is exact.
        criteria.approximate = finder.approximate_in(self.message.text) or self.u.intent == "closest"
        words = [w.lower() for w in (args.get("words") or []) if isinstance(w, str) and re.fullmatch(r"[a-z][a-z-]{1,30}", w.lower())]
        criteria.words, criteria.knowledge = knowledge.resolve_words(self.ctx.workspace, words[:4], criteria.family)
        criteria.kept = []
        previous = self.state.criteria
        # S18-F21: a size the employee didn't replace is kept even when the model forgets keep_previous
        # ("now same thing but gaskets"); a new size in the message or the call still replaces it.
        unsized = not (criteria.near or criteria.low or criteria.high) and not self.u.extraction["search"] \
            and "nominal_mm" not in self.u.extraction["claims"]
        if previous and unsized and not args.get("keep_previous"):
            args = {**args, "keep_previous": True}
        if args.get("keep_previous") and previous:
            if not (criteria.near or criteria.low or criteria.high) and (previous.get("near") or previous.get("low")
                                                                        or previous.get("high")):
                criteria.near, criteria.low, criteria.high = (previous.get("near", ""), previous.get("low", ""),
                                                              previous.get("high", ""))
                criteria.approximate = criteria.approximate or bool(previous.get("approximate"))
                criteria.kept.append(engine._describe_criteria(finder.Criteria(
                    near=criteria.near, low=criteria.low, high=criteria.high)))
            if not criteria.family and family != "any" and previous.get("family"):
                criteria.family = previous["family"]
                criteria.kept.append(engine.FAMILY_PLURAL.get(criteria.family, criteria.family))
            for key, value in (previous.get("exact") or {}).items():
                if key not in criteria.exact:
                    criteria.exact[key] = value
        return engine.search(self.ctx, self.conversation, self.message, self.state, self.u, criteria=criteria)

    chosen = None   # Session 19.2: the product the model chose as reference for this product step

    # ---------------------------------------------------------------- Session 22: locally resolved descriptions
    def local_text(self, description):
        """A masked description with this message's placeholders resolved locally. Other placeholders are refused."""
        text = re.sub(r"<N\d+>", lambda m: self.placeholders[m[0]]["value"] if m[0] in self.placeholders else m[0],
                      str(description or ""))
        if re.search(r"<N\d+>|·", text) or not text.strip():
            raise ValueError("describe the product with its recorded values or the employee's own words")
        return self.mask.unmask(text) or text

    def select(self, description):
        """The one product a description names: the shown results first, then earlier lists, then the catalogue
        (configured families). Several or none is reported to the model, which asks the employee."""
        from types import SimpleNamespace
        from .interpretation import described
        return self.select_text(self.local_text(description))

    def active_rows(self):
        """Session 24: every product in the active configured search (not only the five shown), so a description
        that names one beyond the first five ("the 12.9 one that's 70 long") is still resolved exactly."""
        searched = self.state.configured_search or {}
        if not searched.get("family"):
            return []
        from . import engine
        from types import SimpleNamespace
        found = engine.finder.find_configured(self.ctx.user, self.ctx.workspace, "", limit=50, structured={
            "family": searched["family"], "equals": searched.get("filters") or {},
            "ranges": {k: tuple(v) for k, v in (searched.get("ranges") or {}).items()}})
        return (found or {}).get("results", [])

    def _contradicts_shown_list(self, row):
        """Session 25 (long fastener conversation): a product found outside the list on screen (an earlier, broader
        list or the catalogue) that contradicts a condition of that list for the same family ("the shortest 8.8 one"
        while zinc M10 bolts are shown found a hot-dip galvanised bolt in the earlier unfiltered list). Such a product
        is never used silently; the employee is told the shown list has no fit."""
        from decimal import Decimal, InvalidOperation
        shown = {r.get("material_id") for r in self.state.results or []}
        search = self.state.configured_search or {}
        if not row or row.get("material_id") in shown or not search.get("family") or \
                (row.get("family") and row.get("family") != search["family"]):
            return False
        values = {**(row.get("dimensions") or {}), **(row.get("facts") or {})}
        for key, wanted in (search.get("filters") or {}).items():
            have = values.get(key)
            if have not in (None, "") and str(have).casefold() != str(wanted).casefold():
                return True
        for name, (op, limit) in (search.get("ranges") or {}).items():
            key = name.split("__")[0]
            try:
                have, limit = Decimal(str(values.get(key))), Decimal(str(limit))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if (op == ">=" and have < limit) or (op == "<=" and have > limit) or (op == ">" and have <= limit) \
                    or (op == "<" and have >= limit):
                return True
        return False

    def select_text(self, text):
        from types import SimpleNamespace
        from .interpretation import described
        description = text
        focus = [self.state.focus] if self.state.focus else []
        pools = [list(self.state.results), self.active_rows(), [*self.state.compared, *focus], self.earlier_rows()]
        found = []
        for pool in pools:
            found = described(text, pool)
            if found:
                break
        if not found:
            from .requests import described_reference
            whole = described_reference(self.ctx, f"like the {re.sub(r'^(?:the|that|our)\\s+', '', text.strip(), flags=re.I)}", self.state)
            if whole is not None and len(whole[1]) == 1 and not self.state.results:
                found = whole[1]         # Session 27: "the 17 sealed one" is one approved product, read by the catalogue query
        if not found:
            # Nothing shown fits: search the catalogue with the description itself (DataDesk's own search).
            from . import engine
            from .intent import understand
            result = engine._configured_search(self.ctx, SimpleNamespace(text=text), None)
            if result is None or not result.data.get("results"):
                local = understand(text, engine.State())
                if local.extraction.get("search") or local.extraction["claims"].get("nominal_mm"):
                    result = engine.search(self.ctx, self.conversation, SimpleNamespace(text=text, pk=self.message.pk),
                                           engine.State(), local)
            if result is not None and result.data.get("results"):
                found = described(text, result.data["results"])
                if len(found) > 1 and self.state.results:
                    # Session 25: a list is shown and the description fits none of it ("copy the 8.8 one" when every
                    # shown bolt is 10.9). Several products elsewhere in the catalogue are not offered as if they were
                    # what the employee meant; the employee is told the shown list has no such product.
                    found = []
        if len(found) != 1:
            # Session 24 (F23-15): the model may shorten the employee's description ("the open one" for "the 15 mm
            # open one"). DataDesk tries the employee's own words before reporting several or none.
            from .interpretation import description_part
            from . import engine as _engine
            own = description_part(self.message.text)
            retry = list(pools)
            mine = _engine._configured_search(self.ctx, SimpleNamespace(text=own), None)
            if mine is not None and mine.data.get("results"):
                retry.append(mine.data["results"])
            for pool in retry:
                again = described(own, pool) if pool else []
                if len(again) == 1:
                    found = again
                    break
        if len(found) == 1 and self._contradicts_shown_list(found[0]):
            found = []
        if len(found) == 1:
            self.mask.handle(found[0]["material_id"])
            if not found[0].get("id"):
                from .engine import _resolve
                resolved, _ = _resolve(self.ctx, [found[0]])
                if resolved:
                    return {**found[0], **resolved[0]}
            return found[0]
        if not found:
            from .interpretation import ONE_WITH
            shorter = ONE_WITH.sub("", text)
            if shorter != text and shorter.strip():
                # Session 25 (D24-13): "the foot mount one with 4 fixings" matches nothing because the clause is the
                # change; the description without it is tried (the records decide, never a guess between readings).
                return self.select_text(shorter)
            raise ValueError(f"No product matches “{description}”. Search for it first, or ask the employee which "
                             "product they mean.")
        refs = ", ".join(self.mask.handle(r["material_id"]) for r in found[:5])
        from . import followup
        # Session 23 (D-118): the question is recorded, so the employee's answer continues this request.
        self.clarification = followup.record("reference", self.message, found[:5], "create", text)
        self.clarify_rows = found[:5]
        raise ValueError(f"{len(found)} products fit “{description}”: {refs}. Ask the employee which one they mean; "
                         "do not choose one yourself.")

    def described_pair(self):
        """Two products a comparison request describes, from the shown results or DataDesk's own search."""
        from types import SimpleNamespace
        from . import engine
        from .interpretation import described_pair
        from .intent import understand
        text = self.message.text
        pools = [list(self.state.results), self.active_rows(), self.earlier_rows()]
        result = engine._configured_search(self.ctx, SimpleNamespace(text=text), None)
        if result is None or not result.data.get("results"):
            local = understand(text, engine.State())
            if local.extraction.get("search"):
                result = engine.search(self.ctx, self.conversation, SimpleNamespace(text=text, pk=self.message.pk),
                                       engine.State(), local)
        if result is not None and result.data.get("results"):
            pools.append(result.data["results"])
        searched = (result.data.get("configured_search") or {}) if result is not None else {}
        if searched.get("family"):
            # Session 24 (F23-14): "the 25 bore shielded bearing with the rubber sealed one": a search with both
            # descriptions finds only one of them. The shared numeric conditions alone give the candidate pool.
            numeric = {k: v for k, v in (searched.get("filters") or {}).items()
                       if re.fullmatch(r"\d+(?:\.\d+)?", str(v))}
            if numeric:
                relaxed = engine._configured_search(self.ctx, SimpleNamespace(text=text), None, structured={
                    "family": searched["family"], "equals": numeric, "ranges": {}})
                if relaxed is not None and relaxed.data.get("results"):
                    pools.append(relaxed.data["results"])
        for pool in pools:
            pair = described_pair(text, pool)
            if pair:
                resolved, missing = engine._resolve(self.ctx, pair)
                if len(resolved) == 2 and not missing:
                    return resolved
        from .answers import compared_products      # Session 26: two values of one field, resolved by the catalogue query
        pair = compared_products(self.ctx, self.message, self.state)
        return engine._resolve(self.ctx, pair)[0] if isinstance(pair, list) else []

    def ambiguous_side(self):
        """A DataDesk-worded question when one side of a described comparison fits several shown products and the
        other side exactly one; None otherwise."""
        from . import engine, followup
        from .interpretation import comparison_sides
        if not (self.state.results and DESCRIBED_ONE.search(self.message.text)):
            return None
        sides = comparison_sides(self.message.text, self.state.results[:6])
        if len(sides) != 2 or sorted(len(f) for _w, f in sides)[0] != 1 or max(len(f) for _w, f in sides) < 2:
            return None
        words, several = next((w, f) for w, f in sides if len(f) > 1)
        unique = next(f[0] for _w, f in sides if len(f) == 1)
        codes = [r["material_id"] for r in several[:5]]
        clarification = followup.record("reference", self.message, several[:5], "compare", self.message.text)
        clarification["other"] = unique["material_id"]
        text = (f"{engine._join_codes(codes)} {'both' if len(codes) == 2 else 'all'} fit “{words}”. Which one should I compare with "
                f"{unique['material_id']}?")
        return engine.Result("clarify", text, {"results": several[:5], "local_only": True,
                                               "clarification": clarification,
                                               "suggestions": [f"Compare {c} with {unique['material_id']}" for c in codes[:3]]})

    def configured_family(self, name):
        from .interpretation import _fold
        from .schema import configured
        wanted = _fold(name)
        for spec in configured(self.ctx.workspace):
            if wanted in (_fold(spec.key), _fold(spec.label), _fold(spec.plural)):
                return spec.key
        return None

    def reopen(self, number):
        """An earlier result list shown again with its search restored (DataDesk's own previous_results)."""
        from . import engine
        lists = [snap for snap in self.state.searches or []
                 if snap[1] and snap[0] != self.state.active_search and snap[1] != self.state.results]
        try:
            snapshot = lists[int(number) - 1]
        except (TypeError, ValueError, IndexError):
            raise ValueError("there is no earlier list with that number")
        source, rows, criteria, configured = snapshot
        top = ", ".join(engine._brief(r) for r in rows[:3] if r.get("dimensions")) or ", ".join(
            r["material_id"] for r in rows[:3])
        return engine.Result("previous_results", f"Back to the earlier results: {top}.",
                             {"results": rows, "search_criteria": criteria, "configured_search": configured,
                              "restored_search": source})

    def family_in_play(self, chosen=None):
        state = self.state
        return ((chosen or {}).get("family") or (state.draft or {}).get("family")
                or (state.pending_create.family if state.pending_create else "")
                or (state.planned or {}).get("family") or (state.reference or {}).get("family") or "")

    def interpret(self, args, chosen):
        """Validate the model's structured changes and new code against the employee's words; store them on the
        message so DataDesk's own readers use them (Session 22, D-108). Returns True when anything was stored."""
        from ..contract import validate_cell
        from . import interpretation, steps
        changes = [c for c in (args.get("changes") or []) if isinstance(c, dict)]
        handle = args.get("new_code")
        keep_rest = args.get("keep_rest") is True and steps.SAME_AGAIN.search(self.message.text)
        if not changes and not handle and not keep_rest:
            return False
        family = self.family_in_play(chosen)
        if not family:
            shown = {r.get("family") for r in self.state.results} - {None, ""}
            family = next(iter(shown)) if len(shown) == 1 else ""
        if not family and changes:
            raise ValueError("which kind of product is it? choose a reference or ask the employee first")
        code = None
        if handle:
            token = self.mask.unmask(str(handle).strip()) if isinstance(handle, str) else None
            match = re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", self.message.text) if token else None
            try:
                ok = bool(match) and token != handle and validate_cell("material_id", token) is not False
            except ValueError:
                ok = False
            if not ok:
                self.problems.append("the new product code must be a code the employee typed in the latest message")
            else:
                code = {"value": token, "span": list(match.span())}
        ops = []
        if changes:
            changes = self.stated_earlier(changes, family, chosen)
        if changes:
            fields = interpretation.fields_for(self.ctx.workspace, family)
            ops, problems = interpretation.validate(self.message.text, fields, changes, self.placeholders)
            self.problems += problems
            used = {op["field"] for op in ops}
            for change in changes:
                f = interpretation.resolve_field(fields, str(change.get("field") or ""))
                if f is not None and f.key not in used and f.name not in self.unused:
                    self.unused.append(f.name)
        previous = (self.message.data or {}).get("interpreted") or {}
        if previous.get("family") == family:
            kept = [op for op in previous.get("ops") or [] if op["field"] not in {o["field"] for o in ops}]
            ops = kept + ops
            code = code or previous.get("code")
        if keep_rest and family in BUILT_IN and not any(op["kind"] == "rest" for op in ops):
            word = keep_rest
            ops = [*ops, {"field": "*", "kind": "rest", "span": list(word.span()), "raw": word[0]}]
        if not ops and not code:
            return False
        interpretation.store(self.message, family, ops, code)
        return True

    def stated_earlier(self, changes, family, reference=None):
        """Session 27: "we've been asked for a 32 mm full face gasket, pack of 25" - "ok add it then". A value of the new product
        that the employee gave in an earlier message is grounded in that message, exactly like one in this message, and the
        plan starts there. Returns the changes still to be grounded in this message."""
        from . import interpretation
        from .projection import masked_words
        state = self.state
        if state.draft or state.pending_create:
            return changes
        start = (state.planned or {}).get("start")
        start = None if start == self.message.pk else start
        earlier = list(self.conversation.messages.filter(author="employee", pk__lt=self.message.pk).order_by("-pk")[:6])
        earlier = [m for m in earlier if not start or m.pk >= start]
        fields = interpretation.fields_for(self.ctx.workspace, family)
        left, oldest = [], None
        from . import query
        release = query.released_revisions(self.ctx.workspace).filter(item_id=reference["id"]).first() if (reference or {}).get("id") else None
        for change in changes:
            value = str(change.get("value") or "").strip()
            f = interpretation.resolve_field(fields, str(change.get("field") or ""))
            if release is not None and f is not None and f.type == "choice" and change.get("change") == "set" and query.squash(
                    release.facts.get(f.key)) == query.squash(value) and f.key in (*_copied(family), f.key if family not in BUILT_IN else ""):
                continue                # the reference already brings this value
            here = value in self.placeholders or change.get("change") != "set" or interpretation.validate(
                self.message.text, fields, [change], self.placeholders)[0]
            placed = None
            for m in () if here or not value else earlier:
                numbers = interpretation.placeholders(m.text, masked_words(m.text, self.mask)[1]) or {}
                handle = next((h for h, token in numbers.items() if token["value"] == value), value)
                ops, _problems = interpretation.validate(m.text, fields, [{**change, "value": handle}], numbers)
                if ops:
                    previous = [op for op in interpretation.stored(m, family) if op["field"] != ops[0]["field"]]
                    m.data = {**(m.data or {}), "carried_request": sorted({*((m.data or {}).get("carried_request") or ()), ops[0]["field"]})}
                    interpretation.store(m, family, previous + ops, ((m.data or {}).get("interpreted") or {}).get("code"))
                    placed = m
                    break
            if placed is None:
                left.append(change)
            else:
                oldest = min(oldest or placed.pk, placed.pk)
        if oldest and not start:
            state.planned = {"reference": None, "material_id": "", **(state.planned or {}), "family": family, "start": oldest}
        return left

    def reading_complete(self):
        """True when DataDesk's deterministic reading accounts for every number and value in the message."""
        from . import schema
        from .extract import extract
        from .intent import DESCRIBED
        from .interpretation import number_tokens
        text = self.message.text
        if DESCRIBED.search(text) and not self.u.targets:
            return False
        used = [tuple(c["span"]) for c in extract(text)["claims"].values() if c.get("span")]
        families = {(self.state.planned or {}).get("family"), (self.state.draft or {}).get("family"),
                    self.state.pending_create.family if self.state.pending_create else None,
                    *(r.get("family") for r in self.state.results[:6]), *(t.get("family") for t in self.u.targets)}
        specs = [schema.for_family(f) for f in families if f]
        detected = schema.detect_family(text, schema.configured(self.ctx.workspace))[0]
        if detected:
            specs.append(schema.for_family(detected))
        for spec in [s for s in specs if s is not None]:
            reading = schema.understand(text, spec)
            if reading.ambiguous or any(not r["field"] for r in reading.relative):
                return False
            used += [tuple(c["span"]) for c in reading.claims.values()] + [tuple(r["span"]) for r in reading.relative]
            used += [tuple(u_["span"]) for u_ in []]
        for token in number_tokens(text):
            start, end = token["span"]
            if not any(a < end and start < b for a, b in used):
                return False
        from . import engine
        claims = extract(text)["claims"]
        from .interpretation import code_of
        from .requests import supplier_rows
        typed = [c["value"] for k, c in claims.items() if k.startswith("mention") and c["value"] != code_of(self.message)
                 and not supplier_rows(self.ctx.workspace, c["value"])]
        if typed and len(engine._resolve(self.ctx, [{"material_id": t} for t in typed])[0]) < len(typed):
            return False         # a code-like word DataDesk can't place (a new code? a value?) needs the model's reading
        if re.search(r"\b(?:down|up|off|less|more|extra|reduce\w*|increase\w*|drop\w*)\b.{0,20}\bby\s+(?:a|one|two|three|four|five|six|half)\b", text, re.I) and not any(
                schema.understand(text, s).relative for s in specs if s):
            return False         # Session 27: "bring the width down by one"
        words = re.findall(r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b", text, re.I)
        if words and not any(re.search(r"\b" + w + r"\b", " ".join(
                str(c.get("raw", "")) for s in specs if s for c in schema.understand(text, s).claims.values()), re.I)
                for w in words):
            return False
        if RELATIVE_WORDS.search(text) and not any(schema.understand(text, s).relative for s in specs if s) \
                and not extract(text)["claims"].get("width_mm"):
            return False
        return True

    def interpreted_u(self):
        """The local understanding with the stored interpretation merged into this message's claims."""
        from .interpretation import claims_of
        data = (self.message.data or {}).get("interpreted")
        if not data:
            return self.u
        claims = claims_of(self.message, self.ctx.workspace)
        reason = "" if self.u.reason == "unnamed value in a correction" else self.u.reason
        return replace(self.u, extraction={**self.u.extraction, "claims": claims}, reason=reason)

    def configured_step(self, state=None):
        """Session 17 live finding: creation and correction for owner-configured families use the same
        schema-aware path as the no-AI assistant (desk/ai/configured.py), never the seal/gasket path."""
        from . import configured
        from .. import families
        state = self.state if state is None else state
        if self.chosen and self.chosen.get("family") not in BUILT_IN:
            return configured.route(self.ctx, self.conversation, self.message, state, chosen=self.chosen)
        active = configured._active(state)
        built_in_here = any(k in BUILT_IN for k, _l in families.workspace_families(self.ctx.workspace))
        results_configured = any(r.get("family") not in BUILT_IN for r in state.results)
        if (active and active not in BUILT_IN) or (not active and (not built_in_here or results_configured)):
            return configured.route(self.ctx, self.conversation, self.message, state)
        return None

    def product_step(self, args):
        from . import engine
        from .intent import NUMBERED, ORDINAL, _picked
        action, state = args.get("action"), self.state
        self._described_choice = None
        row = self.supplier_row(args.get("supplier_row"))
        for said in (args.get("reference"), args.get("reference_described")) if row is None else ():
            code = self.mask.unmask(" ".join(re.findall(r"\bP\d{1,3}\b", str(said or ""))[:1])) if re.search(r"\bP\d", str(said or "")) else None
            row = next((r for r in self.state.sources or [] if code and code.casefold() in {str(v).casefold() for v in r["values"].values()}), row)
        if row is not None and action in (None, "start_or_update_product") and not state.draft:
            return self.from_supplier_row(row, args)
        if args.get("family") and action in (None, "start_or_update_product") and not (
                state.draft or state.pending_create or (state.planned or {}).get("family")):
            # Session 24 (D-132): the model names the family of a new product ("a new bearing"); DataDesk accepts only
            # a family this business has, and only when nothing else settles it. A reference still wins.
            wanted = str(args["family"]).strip().lower()
            family = {"rod seal": "rod", "rod": "rod", "seal": "rod", "gasket": "gasket"}.get(wanted) \
                or self.configured_family(wanted)
            from .. import families as workspace_families
            if family and family in [k for k, _l in workspace_families.workspace_families(self.ctx.workspace)]:
                state.planned = {**(state.planned or {}), "family": family, "reference": (state.planned or {}).get(
                    "reference"), "material_id": (state.planned or {}).get("material_id", ""),
                    "start": (state.planned or {}).get("start") or self.message.pk}
        if action in (None, "start_or_update_product") and args.get("reference_described") and not args.get("reference"):
            picked = self.select(args["reference_described"])
            args = {**args, "reference": self.mask.handle(picked["material_id"])}
            self._described_choice = picked
        explicit = self.resolve_ref(args.get("reference")) or self._described_choice
        if not explicit and action in (None, "start_or_update_product") and not (state.reference or {}).get("id") \
                and re.search(r"\b(?:from|off|based\s+on|like|using)\s+(?:the|that|this)\b", self.message.text, re.I) \
                and DESCRIBED_ONE.search(self.message.text):
            # Session 24 (D24-10): the model left out a reference the employee described ("off the 17 mm metal shielded
            # one but rubber sealed"); DataDesk resolves the employee's own description (several -> a question).
            from .interpretation import description_part
            picked = self.select_text(description_part(self.message.text))
            explicit = self._described_choice = picked
            args = {**args, "reference": self.mask.handle(picked["material_id"])}
        if self.u.targets:
            # Session 22 (C22-03): a typed code that is not an existing product (often the new product's own code)
            # is never a reference.
            from .interpretation import code_of
            own = {(self.u.extraction["claims"].get("material_id") or {}).get("value", "").casefold(),
                   code_of(self.message).casefold()} - {""}
            kept = [t for t in self.u.targets if t.get("id") or (
                t.get("material_id", "").casefold() not in own and engine._resolve(self.ctx, [t])[0])]
            self.u = replace(self.u, targets=kept)
        if explicit and args.get("reference") and not self._described_choice and state.results and \
                explicit.get("material_id", "").casefold() not in self.message.text.casefold() and \
                not (ORDINAL.search(self.message.text) or NUMBERED.search(self.message.text)):
            # Session 22 (F22-07): the model chose one of several shown products the employee's words fit equally
            # ("use the HN85 one" with two HN85 seals listed). DataDesk asks instead of guessing.
            from .interpretation import described
            fits = described(self.message.text, state.results[:6])
            if len(fits) == 1 and fits[0].get("material_id") != explicit.get("material_id") and \
                    DESCRIBED_ONE.search(self.message.text):
                # Session 23 (F23-05, F23-11): the employee's description fits exactly one shown product and the model
                # chose another ("the 46 by 6 one", "the 16 mm 8.8 one"). DataDesk's exact match is the reference.
                resolved = fits[0]
                if not resolved.get("id"):
                    found_rows, _missing = engine._resolve(self.ctx, [resolved])
                    resolved = {**resolved, **found_rows[0]} if found_rows else resolved
                explicit = self._described_choice = resolved
                args = {**args, "reference": self.mask.handle(resolved["material_id"])}
            from .interpretation import _numbers_in, description_part as _part
            if not fits and DESCRIBED_ONE.search(self.message.text) and _numbers_in(_part(self.message.text)):
                # Session 25: the employee's description carries a number no shown product has, and the model picked one
                # anyway. DataDesk never substitutes a near product for a described one.
                raise ValueError("No product shown fits the employee's description. Search for it, or ask the employee "
                                 "which product they mean; do not choose one yourself.")
            if len(fits) > 1 and (any(f.get("material_id") == explicit.get("material_id") for f in fits)
                                  or DESCRIBED_ONE.search(self.message.text)):
                # Session 22 (F22-07): several shown products fit and the model chose one of them; Session 25 (cycle 3,
                # F24-06): the model chose a product the description does not fit at all ("the 50 OD one" -> a 49 OD
                # seal). Either way DataDesk asks which of the fitting products is meant.
                refs = ", ".join(self.mask.handle(f["material_id"]) for f in fits)
                from . import followup
                self.clarification = followup.record("reference", self.message, fits[:5], "create", self.message.text)
                self.clarify_rows = fits[:5]
                raise ValueError(f"{len(fits)} shown products fit the employee's description: {refs}. Ask which one "
                                 "they mean; do not choose one yourself.")
        if not explicit and action in (None, "start_or_update_product") and not (state.reference or {}).get("id"):
            # Session 22 (F22-02): an existing product code the employee typed is the reference the model omitted.
            typed = [c["value"] for k, c in self.u.extraction["claims"].items()
                     if k.startswith(("reference", "mention")) and c["value"] != (
                         self.u.extraction["claims"].get("material_id") or {}).get("value")]
            found = engine._resolve(self.ctx, [{"material_id": t} for t in typed])[0] if len(typed) == 1 else []
            if len(found) == 1:
                explicit = self._described_choice = found[0]
                args = {**args, "reference": self.mask.handle(found[0]["material_id"])}
        if (not explicit and action in (None, "start_or_update_product") and not self.u.targets
                and not (state.reference or {}).get("id") and not state.draft and state.results
                and REFERENCE_VERB.search(self.message.text)):
            # Session 22 (C22-03): "go with the U-cup and give it code X" named the reference by a recorded value
            # but the model passed none. The employee's own words select it when exactly one shown product fits.
            from .interpretation import described
            fits = described(self.message.text, state.results[:6])
            if len(fits) == 1 and fits[0].get("id"):
                explicit = self._described_choice = fits[0]
                args = {**args, "reference": self.mask.handle(fits[0]["material_id"])}
        interpreted = False
        if action in (None, "start_or_update_product"):
            interpreted = self.interpret(args, explicit)
        u = self.u = self.interpreted_u()
        if action in (None, "start_or_update_product"):
            listed = self.listed()
            positional = (ORDINAL.search(self.message.text) or NUMBERED.search(self.message.text)) and (
                not u.source or listed is not self.initial_results)   # "find X, check the supplier, use the closest"
            selection_state = replace(state, results=listed) if positional else state
            if positional and not listed and not u.targets:
                return engine._missing_reference_position(state)
            chosen = self.resolve_ref(args.get("reference")) or getattr(self, "_described_choice", None)
            if not chosen and u.reason == "reference from an earlier list" and u.targets:
                chosen = u.targets[0]
            if chosen and chosen.get("id") and not positional and (not u.targets or chosen is u.targets[0] or explicit):
                selection_state = replace(selection_state, results=[chosen])
                self.chosen = chosen
            handled = self.configured_step(selection_state)
            self.chosen = None
            if handled is not None:
                return handled
            family_now = (state.planned or {}).get("family") or (chosen or {}).get("family")      # Session 27: the reference names the family
            if family_now and family_now not in BUILT_IN and not (state.draft or state.pending_create):
                # Session 24 (D-132): a new product of a configured family the model named, with nothing else to read
                # yet: DataDesk's configured planner starts it (the seal and gasket path never handles it).
                from . import configured, schema
                by_key = {spec.key: spec for spec in schema.configured(self.ctx.workspace)}
                if family_now in by_key:
                    picked = [chosen] if chosen and chosen.get("family") == family_now else []
                    return configured.create(self.ctx, self.conversation, self.message, state, by_key, family_now,
                                             picked)
        target = self.resolve_ref(args.get("reference"))
        if action == "use_supplier_documents":
            return engine.supplier_fill(self.ctx, self.conversation, self.message, state, u)
        if action == "write_description":
            targets = [target] if target else u.targets
            return engine.describe(self.ctx, self.conversation, self.message, state, replace(u, targets=targets))
        if action == "check_duplicates":
            return engine.duplicates(self.ctx, self.conversation, self.message, state, u)
        if engine._unresolved_reference_position(self.message.text, u):
            current = _picked(self.message.text, self.listed())
            if not current:
                return engine._missing_reference_position(state)
            target = current[0]
        elif explicit and explicit.get("id"):
            target = explicit      # Session 22: the reference the model chose from what the employee saw
        elif u.targets:
            target = u.targets[0]
        if target and target.get("material_id") and not target.get("id"):
            found, _ = engine._resolve(self.ctx, [target])
            target = found[0] if found else None
        if u.reason == "relative change" and state.reference and not u.targets:
            target = None  # a correction alone cannot replace the employee's selected reference
        in_progress = state.draft or state.pending_create
        if in_progress and (u.intent in ("update", "unclear", "search") or (interpreted and state.draft)) \
                and not (target and not state.draft):
            return engine.update(self.ctx, self.conversation, self.message, state, replace(u, intent="update"))
        return engine.create(self.ctx, self.conversation, self.message, state,
                             replace(u, intent="create", targets=[target] if target else u.targets))

    def from_supplier_row(self, row, args):
        """Session 27: the new product (or the one being planned) takes its values from the supplier row on screen the
        employee means ("set that up for us as ..."). The same planner and evidence as a row named by its part number."""
        from . import configured, engine, schema
        state = self.state
        active = self.family_in_play()
        family = row.get("family") or active
        by_key = {spec.key: spec for spec in schema.configured(self.ctx.workspace)}
        self.interpret(args, {"family": family})
        u = self.u = self.interpreted_u()
        if family in by_key:
            fresh = not (state.planned and active == family)
            return configured.create(self.ctx, self.conversation, self.message, state, by_key, family, [], fresh=fresh,
                                     chosen_row=row)
        state = replace(state, sources=[row])
        state.chosen_row = row
        return engine.create(self.ctx, self.conversation, self.message, state,
                             replace(u, intent="create", targets=[], source=True, reason="create from supplier row"))

    def snapshot(self):
        """Session 23 (D-120): an execution receipt of the authoritative product state (the plan and the pending
        suggestions). A reply may only claim a value change when this changed during the turn."""
        # The plan of this turn lives in the turn's own state until the reply is stored; suggestions are stored
        # as soon as a step prepares them. Both are compared (a live check found the stored plan alone missed
        # every plan started in the same turn).
        pending = list(self.conversation.proposals.filter(status="pending").order_by("pk")
                       .values_list("pk", "field", "value"))
        return json.dumps([self.state.planned, pending], sort_keys=True, default=str)

    def changed(self):
        return self.snapshot() != self.receipt

    def finished(self, calls):
        """Session 27: True when the newest step answers the whole message in DataDesk's own exact words (a prepared or changed
        plan, supplier rows, what is missing). The model's wording would not be shown, so it is not asked for."""
        if not self.results or not self.local_reply or self.problems or every_turn():
            return False
        name, result = self.results[-1]
        if not calls or "error" in (calls[-1].get("output") or {}) or (calls[-1].get("output") or {}).get("not_used"):
            return False
        if any(status != "done" for status in self.ledger().values()):
            return False
        if name != "product_step" and "not an existing" in " ".join(self.typed_codes().values()) and not ASKS.match(self.message.text.strip()):
            return False                # "add theirs as NUT-M10-A4-S": finding the row is the first half of the request
        return name == "product_step" or not SEVERAL.search(self.message.text.strip(" .?!"))

    def ledger(self):
        """Session 23 (D-121): each objective the message carries, done or not, from the steps that completed."""
        topics = {args.get("topic") for name, args in self.done if name == "company_knowledge"}
        actions = {args.get("action") or "start_or_update_product" for name, args in self.done if name == "product_step"}
        names = {name for name, _args in self.done}
        intents = {r.intent for _n, r in self.results}
        satisfied = {
            "search": bool(names & {"search_products", "reopen_results", "show_product", "compare_products"}) or any(
                n == "find_supplier_rows" and a.get("not_in_catalogue") for n, a in self.done),
            "supplier": "find_supplier_rows" in names or "use_supplier_documents" in actions or "source" in intents,
            "product": bool(actions & {"start_or_update_product", "use_supplier_documents"}),
            "duplicates": "check_duplicates" in actions or "duplicates" in intents,
            "naming": "naming_and_terms" in topics or "conventions" in intents,
            "approval": "approval" in topics or "task_status" in names,
            "fields": "family_fields" in topics or "task_status" in names,
            "provenance": "explain_sources" in names or "provenance" in intents,
            "status": "task_status" in names or "family_fields" in topics or "missing" in intents,
        }
        return {o: ("done" if satisfied.get(o) else "not_done") for o in self.analysis.objectives}

    def outstanding_calls(self):
        """Read-only steps for objectives the model's answer left undone. DataDesk runs them itself; a state change
        (a plan) is never run on the model's behalf."""
        ledger = self.ledger()
        in_progress = bool(self.state.draft or self.state.pending_create or self.state.planned)
        wanted = []
        for objective, status in ledger.items():
            if status == "done":
                continue
            if objective == "search" and not self.analysis.has("product") and self.analysis.has("supplier"):
                if not OUR_RECORDS.search(self.message.text):
                    continue            # "what could I get from our supplier for an 18 rod": the supplier's rows are the whole answer
                # Session 24 (F22-11 matched run): "check our records and the supplier spec": the records are an
                # objective of their own; DataDesk's own reading of the message runs the search.
                wanted.append(("search_products", self.own_search_args()))
            elif objective == "supplier" and not self.analysis.has("product"):
                wanted.append(("find_supplier_rows", {"near_mm": None}))
            elif objective == "naming":
                wanted.append(("company_knowledge", {"topic": "naming_and_terms"}))
            elif objective == "approval":
                wanted.append(("company_knowledge", {"topic": "approval"}))
            elif objective in ("fields",) or (objective == "status" and not in_progress):
                wanted.append(("company_knowledge", {"topic": "family_fields"}))
            elif objective == "status":
                wanted.append(("task_status", {"detail": "summary"}))
            elif objective == "provenance" and (self.state.focus or len(self.state.compared) >= 2):
                wanted.append(("explain_sources", {"ref": None}))
            elif objective == "product" and not in_progress and not ASKS.match(self.message.text.strip()) and self.names_product() and (
                    re.search(r"\b(?:set\s+up|create|start|make|add|plan|raise)\b.{0,30}\b(?:new|another)\b",
                              self.message.text, re.I)):
                # Session 24 (F23-13): "I want to set up a new nut, M12 brass - what else do you need?" asks for the plan
                # explicitly. Starting a PLAN is not a record (nothing is saved until a code is given and the employee
                # applies it), so DataDesk starts it from the employee's own words.
                wanted.append(("product_step", {"action": "start_or_update_product", "reference": None,
                                                "reference_described": None, "changes": [], "new_code": None,
                                                "family": None}))
            elif objective == "duplicates" and in_progress:
                wanted.append(("product_step", {"action": "check_duplicates", "reference": None}))
        return wanted

    def plan_visible(self):
        """True when the plan's values are shown to the model in memory (the owner shares this family's fields)."""
        family = self.family_in_play()
        return bool(family) and (family in BUILT_IN or bool(self.mask.configured and self.shared_fields(family)))

    def names_product(self):
        """Session 27: "I only started today, what can you help me with?" was turned into an empty plan after the model had
        answered correctly. A plan is only ever added for a message that names a product family or a product."""
        from . import query
        return bool(self.u.targets) or any(query.read(self.message.text, w).family_named
                                           for w in query.lexicon(self.ctx.workspace).values())

    def newest_proposal(self):
        return self.conversation.proposals.order_by("-pk").values_list("pk", flat=True).first()

    def describe_changes(self, result, before):
        """Session 20: when a step prepared or changed suggestions, DataDesk's own words describe the change. A live
        demonstration reply said the drawing values 'stay as they were' right after DataDesk suggested them."""
        # Session 27: every product step is told in DataDesk's own words (exact values and where each comes from), at once.
        result.data["local_only"] = True

    def calculation_claim(self, text):
        """Session 21: a result the reply says was calculated must be one DataDesk calculated, suggested or planned
        in this turn. A live reply said "1 mm less gives 5 mm" when the employee asked for 0.5 mm and no step ran."""
        worked = [r.text for _n, r in self.results if re.search(r"calculated|Planned|Suggested|Updated suggestion", r.text)]
        for match in CALCULATION.finditer(text):
            number = match.group(1)
            if not any(re.search(r"(?<![\d.])" + re.escape(number) + r"\s*mm", t) for t in worked):
                return "calculation claim"
        return ""

    def plan_value_claim(self, text):
        """Session 25 (cycle 3, D24-02): a reply may not state a value for a field of the product being prepared that
        differs from DataDesk's own result ("the width as 6.3 mm" when the plan holds 5 mm)."""
        if not any(n == "product_step" for n, _r in self.results):
            return ""
        try:
            facts = self.planned_facts()
        except Exception:      # the check never blocks a reply because the preview could not be computed
            return ""
        if not facts:
            return ""
        from decimal import Decimal, InvalidOperation
        claimed = {}
        for pattern in (PLAN_FIELD_FIRST, PLAN_NUMBER_FIRST):
            for match in pattern.finditer(text):
                field = PLAN_FIELDS.get(re.sub(r"\s+", " ", match.group("field").lower()).rstrip("."))
                if field:
                    claimed.setdefault(field, set()).add(match.group("number"))
        for field, numbers in claimed.items():
            try:
                actual = Decimal(str(facts.get(field, "")))
                stated = {Decimal(n) for n in numbers}
            except InvalidOperation:
                continue
            if actual not in stated:
                return f"plan value {field}"
        return ""

    def planned_facts(self):
        """The values of the product being prepared, as DataDesk computes them (suggestions or the plan preview)."""
        from . import engine
        state = self.state
        if state.pending_create is not None:
            create = state.pending_create
            facts = engine.copied_values(self.ctx, create.reference) if create.reference_id else {}
            facts.update(engine._pending_fields(self.conversation, state))
            return facts
        family = (state.planned or {}).get("family")
        if not family:
            return {}
        return engine._plan_preview(self.ctx, self.conversation, self.message, state, family)[0]

    def state_claim(self, text):
        """Session 20 (S19.2 F192-01, F192-11): a reply may not say that a plan exists or that a product is its
        reference unless DataDesk's state after this turn says so. DataDesk's own text is shown instead."""
        state = self.state
        in_progress = bool(state.planned or state.pending_create or state.draft)
        if PLAN_CLAIM.search(text) and not in_progress:
            return "plan claim"
        product_turn = in_progress or any(n == "product_step" for n, _r in self.results) or self.analysis.has("product")
        if not product_turn:
            return ""
        actual = ((state.reference or {}).get("material_id") or "").casefold()
        own = {(state.pending_create.value if state.pending_create else "").casefold(),
               ((state.planned or {}).get("material_id") or "").casefold(),
               ((state.draft or {}).get("material_id") or "").casefold()} - {""}
        for match in REFERENCE_CLAIM.finditer(text):
            code = (match.group("code") or "").strip(".,;:)").casefold()
            if code and re.search(r"\d", code) and len(code) >= 4 and code != actual and code not in own:
                return "reference claim"
            if not code and match.group("bare") and not actual:
                return "reference claim"
        return ""

    def listed(self):
        """The list a position refers to: the one the employee saw, or the one this same message asked for
        ("find X ... use the closest match"). A model-directed re-search never changes a position (R3)."""
        if self.analysis.has("search") and self.state.results and any(
                n == "search_products" for n, _r in self.results):
            return self.state.results
        return self.initial_results

    def propose(self, args):
        from django.core.exceptions import PermissionDenied, ValidationError
        from .. import knowledge
        from ..catalogue import facets, released_revisions
        from . import engine
        term = str(args.get("term") or "").strip().lower()
        known = {g.lower(): g for g in facets(released_revisions(self.ctx.workspace))["grade"]}
        grades = [known[str(g).lower()] for g in (args.get("grades") or []) if str(g).lower() in known]
        if not re.fullmatch(r"[a-z][a-z' -]{1,30}", term) or not grades:
            close = sorted(known.values())[:12]
            return engine.Result("propose_term", "I need the word and at least one grade exactly as it appears in the "
                                 "catalogue to propose it. Grades in this catalogue include: " + ", ".join(close) + ".", {})
        try:
            item = knowledge.propose(self.ctx.user, self.ctx.workspace, "alias", term,
                                     payload={"field": "grade", "values": grades},
                                     reason="Proposed from the assistant on the employee's request.")
        except PermissionDenied:
            return engine.Result("propose_term", "Your account can't propose business knowledge. Ask a steward.", {})
        except ValidationError as exc:
            return engine.Result("propose_term", "I couldn't propose that term: " + " ".join(exc.messages), {})
        return engine.Result("propose_term", f"Proposed: searches for “{item.key}” would look for grades "
                             f"{', '.join(grades)}. Nothing changes until someone else approves it on the Business "
                             "knowledge page.", {"knowledge": [item.pk]})

    def knowledge(self, topic):
        from . import engine
        if topic == "naming_and_terms":
            result = engine.conventions(self.ctx, self.conversation, self.message, self.state, self.u)
            if not self.analysis.has("naming"):
                # Session 23 (F23-08): a convention list is DataDesk's answer only to a naming question.
                result.data.pop("local_only", None)
            return result
        if topic == "family_fields":
            return engine.family_fields(self.ctx, self.conversation, self.message, self.state, self.u)
        if topic == "excel_export":
            return engine.Result("knowledge", WORKFLOW[topic], {"intent": "excel_export"})
        if topic in (None, "approval") or topic not in WORKFLOW:
            # Session 27: the model answers the question asked ("why can't I approve my own?") from this text.
            return engine.Result("knowledge", WORKFLOW["approval"], {"intent": "approval_workflow"})
        return engine.Result("knowledge", WORKFLOW[topic], {})

    def prerun(self):
        """DataDesk's own steps before the first model request: the single settled step (if any), then read-only
        company evidence the message needs (Session 19.2)."""
        if self.analysis.has("search") and self.analysis.has("supplier") and not planner():
            # Session 27: a request with several parts is planned by the model from the start. DataDesk's partial first step had
            # answered one part its own way and the rest followed from that.
            return []
        calls = self.primary()
        done = {c["name"] for c in calls} | {(c["arguments"] or {}).get("action") for c in calls} - {None}
        return calls + self.prefetch(done, len(calls), {(c["name"], json.dumps(c["arguments"], sort_keys=True))
                                                       for c in calls})

    def adopt(self, result):
        """The list DataDesk already selected exactly, as the first completed step (only when every turn asks the model)."""
        from .objectives import ADOPTED
        tool = ADOPTED.get(result.intent, "search_products")
        self.results.append((tool, result))
        self.absorb(result)
        output = self.project_result(result)
        self.outputs.append(output)
        arguments = {"search_products": {"family": None, "filters": [], "extreme": None, "keep_previous": True},
                     "find_supplier_rows": {"family": None, "filters": []},
                     "compare_products": {"refs": [], "described": []}}[tool]
        self.done.append((tool, arguments))
        return [{"call_id": "c0", "name": tool, "arguments": arguments, "output": output}]

    def primary(self):
        """When explicit evidence settles the request, DataDesk performs it first (the Session 15 local path) and
        hands the outcome to the model as a completed step. The model then writes the reply and may continue."""
        from . import engine
        u, state, analysis = self.u, self.state, self.analysis
        tool = PRERUN.get(u.intent)
        certain = engine._locally_certain(u, state, self.message.text, self.ctx.workspace) or u.intent in ("resume",)
        if COMPARE_WORDS.search(self.message.text) and u.intent not in ("restricted", "suitability", "action") and (
                len(engine._resolve(self.ctx, u.targets)[0]) < 2 or DESCRIBED_ONE.search(self.message.text)):
            # Session 24 (F23-14): resolved whatever the label's certainty; it is DataDesk's exact resolution.
            # Session 22: products compared by description are resolved locally, before the model (the model
            # cannot see the employee's numbers and guessed "class <N1>"). Otherwise the model handles it.
            pair = self.described_pair()
            asked = None if pair else self.ambiguous_side()
            if asked is not None:
                # Session 25 (F24-02, cycle 3): one side fits several shown products, the other exactly one. DataDesk
                # asks in its own words (the model had attributed the ambiguity to the wrong side).
                self.results.append(("compare_products", asked))
                self.absorb(asked)
                output = self.project_result(asked)
                self.outputs.append(output)
                self.done.append(("compare_products", {"refs": []}))
                return [{"call_id": "c0", "name": "compare_products", "arguments": {"refs": [], "described": []},
                         "output": output}]
            if pair:
                tool, u = "compare_products", replace(u, targets=pair)
                self.u = u
                result = engine.compare(self.ctx, self.conversation, self.message, state, u)
                self.results.append((tool, result))
                self.absorb(result)
                output = self.project_result(result)
                self.outputs.append(output)
                self.done.append((tool, {"refs": []}))
                return [{"call_id": "c0", "name": tool, "arguments": {"refs": [self.mask.handle(t["material_id"])
                                                                               for t in pair], "described": []},
                         "output": output}]
        from .objectives import uncovered as _uncovered
        if (analysis.has("product") and not (state.draft or state.pending_create) and not planner()
                and u.intent not in ("restricted", "suitability", "action", "resume")
                and FROM_DESCRIBED.search(self.message.text) and DESCRIBED_ONE.search(self.message.text)
                and not COMPARE_WORDS.search(self.message.text) and not ASKS.match(self.message.text.strip())):
            # Session 25 (D-141): "new bearing based on the 20 bore rubber sealed one, C3". The reference is a
            # description DataDesk resolves exactly (its own resolver, withdrawn products excluded); what follows it is
            # the change. DataDesk plans it before the model, which searched with C3 as a condition (F24-24). Several
            # or no matching products leave the step to the model, which asks.
            arguments = {"action": "start_or_update_product", "reference": None, "reference_described": None,
                         "changes": [], "new_code": None, "family": None}
            before = len(self.results)
            output = self.run_tool("product_step", arguments)
            if "error" not in output and len(self.results) > before:
                return [{"call_id": "c0", "name": "product_step", "arguments": arguments, "output": output}]
        if "product" in _uncovered(u, analysis) and PRERUN.get(u.intent) != "product_step" and u.intent != "resume":
            # Session 24 (D-135): the message also asks for product work that the label's step would not do ("new
            # bearing from the 15 mm open one, C3 ..." read as a search; "set up a new nut ... what else do you need"
            # read as a fields question). DataDesk does not pre-run a partial step; the model plans the sequence.
            return []
        if planner() and u.intent != "resume":
            return []      # Session 24 (D-133): the model plans every step; DataDesk validates each tool call
        from ..finder import approximate_in
        if tool == "search_products" and not every_turn() and not (approximate_in(self.message.text) and analysis.objectives in ([], ["search"])):
            # Session 27: a search DataDesk reads completely has already been answered (answers.answer). What is left is only
            # partly understood, and a partial list in front of the model misled it.
            return []
        if tool == "task_status" and u.intent != "resume" and not (state.draft or state.pending_create or state.planned):
            return []            # Session 27: "does anything else share a drawing with X?" is not about a product in progress
        if not tool or not certain or u.contested:
            # Session 23 (D-119): a label the objective analysis contradicts never decides a step on its own.
            return []
        if tool == "compare_products" and len(engine._resolve(self.ctx, u.targets)[0]) < 2:
            return []            # Session 22: words read as codes ("compare the V75 and N70 ones") are not products
        if COMPARE_WORDS.search(self.message.text) and len(u.targets) < 2 and tool in ("search_products", "compare_products"):
            # Session 22 (C22-10, C22-13): "compare the open and rubber sealed 17 mm bearings" names products by
            # their values. A pre-run search or a failed pattern comparison answered instead of the comparison;
            # the model resolves the descriptions with compare_products described.
            return []
        if tool == "product_step" and u.intent in ("create", "update", "correct_pair") and not self.reading_complete():
            # Session 22 (D-109): when DataDesk's own reading leaves part of the message unread (a number, a
            # relative change in words, an ambiguous value, a product described in words), the model plans the
            # step with structured operations that DataDesk validates. A partial pre-run read only part of such
            # requests and the model then treated it as done.
            return []
        # Session 19.2: one label cannot settle a compound request. When the message also needs a search that
        # this step would skip, the model sequences DataDesk's tools ("find X, check the supplier, plan one").
        if analysis.compound and analysis.has("search") and tool in STATE_STEPS and tool != "search_products":
            return []
        # Session 21: a question ("who has to sign off a new rod seal...?") never pre-runs a product step; a live
        # final case started an unrequested plan that way. Read-only evidence answers it instead.
        if tool == "product_step" and u.intent in ("create", "update") and not analysis.has("product"):
            return []
        from .requests import asks_only
        if tool == "product_step" and u.intent in ("create", "update") and asks_only(self.message.text):
            return []            # Session 27: "what would you need from me to set up a gasket?" asks; the model answers it
        # "Use the metal shielded one as the base and tell me what's missing": a status or lookup answer first
        # would report that nothing is in progress. Product work comes first; the model then asks for status.
        if analysis.has("product") and tool not in STATE_STEPS and u.intent not in ("create", "update"):
            return []
        # A question about what records hold, how products are named or approved is not a new search; running
        # one would replace the employee's active results (X191-05).
        if tool == "search_products" and not u.extraction["search"] and not u.reason.startswith(("narrow", "widen")) \
                and any(analysis.has(k) for k in ("fields", "naming", "approval")) and not analysis.has("search"):
            return []
        if u.intent == "describe" and not (state.draft or state.pending_create or state.planned or u.targets):
            return []        # Session 22 (F22-05): "an agreed name ... in descriptions" is a naming question
        if tool == "find_supplier_rows" and state.sources and USE_SUPPLIER.search(self.message.text) \
                and not ASKS.match(self.message.text.strip()):
            # Session 23 (F22-04 live re-check): "use the supplier's sizes for it" after rows were shown plans from
            # the row (the model's own call already did; DataDesk's pre-run browsed again).
            output = self.run_tool("find_supplier_rows", {"near_mm": None})
            return [] if "error" in output else [{"call_id": "c0", "name": "product_step", "arguments": {
                "action": "start_or_update_product", "reference": None}, "output": output}]
        handler = engine.HANDLERS.get(u.intent)
        if handler is None:
            return []
        before = self.newest_proposal()
        if u.reason in ("reference from an earlier list", "described reference", "reference changed") and u.targets \
                and u.targets[0].get("id"):
            self.chosen = u.targets[0]
        result = self.configured_step() if tool == "product_step" and u.intent in ("create", "update") else None
        self.chosen = None
        if u.intent == "supplier_fill" and not analysis.has("product"):
            # Session 19.2: a supplier question while planning browses the rows; filling the plan from a row
            # needs the employee to ask for it ("use the supplier row").
            tool, handler = "find_supplier_rows", engine.source
        if result is None:
            try:
                result = handler(self.ctx, self.conversation, self.message, state, u)
            except (KeyError, TypeError, AttributeError, LookupError) as exc:
                # Session 19.2: a failed DataDesk step must not leave the employee without a reply; the model
                # continues with the tools, exactly as when one of its own tool calls fails.
                import logging
                logging.getLogger("desk.ai").warning("agent pre-run %s failed: %s", u.intent, type(exc).__name__)
                return []
        if tool == "product_step" and re.match(r"I couldn't (?:start a new|find)\b", result.text):
            return []            # Session 27: DataDesk's own reading found nothing to start from; the model's reading decides
        if result.data.get("not_found") and tool == "show_product":
            return []            # Session 27: "what about the 17s?" is not a product code; the model reads the message
        if result.intent == "missing":
            result.data["local_only"] = True
        if tool == "product_step":
            self.describe_changes(result, before)
        if tool == "find_supplier_rows":
            self.beside_ours(result)
        self.results.append((tool, result))
        self.absorb(result)
        if tool == "product_step":
            self.refresh()
            self.absorb(result)
        output = self.project_result(result)
        self.outputs.append(output)
        arguments = {"search_products": {"family": "any", "near_mm": None, "min_mm": None, "max_mm": None,
                                         "outer_mm": None, "width_mm": None, "words": [], "keep_previous": True},
                     "show_product": {"ref": None}, "compare_products": {"refs": []},
                     "product_step": {"action": "start_or_update_product", "reference": None},
                     "task_status": {"detail": "resume" if u.intent == "resume" else "summary"},
                     "explain_sources": {"ref": None},
                     "find_supplier_rows": {"near_mm": None},
                     "company_knowledge": {"topic": "naming_and_terms" if u.intent == "conventions"
                                           else "family_fields"}}[tool]
        self.done.append((tool, arguments))
        return [{"call_id": "c0", "name": tool, "arguments": arguments, "output": output}]

    def prefetch(self, done, start, already=()):
        """Read-only evidence the message needs, fetched before the model so company questions are answered from
        DataDesk records rather than model background (X191-03, X191-08). Never changes the search or the plan."""
        a, state = self.analysis, self.state
        in_progress = bool(state.draft or state.pending_create or state.planned)
        wanted = []
        if planner():
            return []      # Session 24 (D-133): no pre-emptive evidence; the ledger still completes read-only objectives
        if a.has("naming"):
            wanted.append(("company_knowledge", {"topic": "naming_and_terms"}))
        if a.has("approval"):
            wanted.append(("company_knowledge", {"topic": "approval"}))
            if EXPORT.search(self.message.text):
                wanted.append(("company_knowledge", {"topic": "excel_export"}))
        if (a.has("status") or a.has("approval")) and in_progress and "task_status" not in done:
            wanted.append(("task_status", {"detail": "summary"}))
        if a.has("status") and not in_progress and not a.has("fields") and "company_knowledge" not in done:
            # Session 22 (C22-06): "what do you still need from me?" before anything is planned: the family's
            # required fields are DataDesk's answer.
            wanted.append(("company_knowledge", {"topic": "family_fields"}))
        if a.has("fields") and not a.has("search") and "company_knowledge" not in done:
            wanted.append(("company_knowledge", {"topic": "family_fields"}))
        if a.has("supplier") and not a.has("product") and not a.has("search") and not done & {
                "find_supplier_rows", "use_supplier_documents"}:
            # A supplier question is read-only evidence: confirmed rows, browsed, never filled into the plan.
            wanted.append(("find_supplier_rows", {"near_mm": None}))
        if a.has("supplier") and a.has("search") and not a.has("product") and "search_products" in done and not done & {
                "find_supplier_rows", "use_supplier_documents"}:
            # Session 23: the mirror of F22-11: records found first, the supplier rows asked for too.
            wanted.append(("find_supplier_rows", {"near_mm": None}))
        if a.has("search") and not a.has("product") and self.u.extraction.get("search") and not done & {
                "search_products", "compare_products", "show_product", "find_supplier_rows"} and (
                done & {"company_knowledge", "task_status", "explain_sources"}):
            # Session 23 (D-121): "got any X around 18 mm? and how do we normally code them?" - the explicit search is
            # an objective of its own; answering only the convention left it undone.
            wanted.append(("search_products", self.own_search_args()))
        if a.has("search") and a.has("supplier") and "search_products" not in done and done & {
                "find_supplier_rows", "use_supplier_documents"}:
            # Session 22 (F22-11): "check our records and the supplier spec" needs both.
            wanted.append(("search_products", {"family": "any", "near_mm": None, "min_mm": None, "max_mm": None,
                                               "outer_mm": None, "width_mm": None, "words": [], "keep_previous": False}))
        if a.has("duplicates") and in_progress and "check_duplicates" not in done:
            wanted.append(("product_step", {"action": "check_duplicates", "reference": None}))
        if a.has("provenance") and "explain_sources" not in done and len(state.compared) >= 2 and (
                state.last or {}).get("intent") in ("compare", "which_field"):
            wanted.append(("explain_sources", {"ref": None}))
        calls, seen = [], set(already)
        for name, args in wanted:
            key = (name, json.dumps(args, sort_keys=True))
            if key in seen:
                continue
            seen.add(key)
            output = self.run_tool(name, args)
            if "error" not in output:
                calls.append({"call_id": f"c{start + len(calls)}", "name": name, "arguments": args, "output": output})
        return calls

    # ---------------------------------------------------------------- reply
    def reply(self, answer):
        """Validate and unmask the model's final reply. Returns (text, suggestions, problem)."""
        from .engine import IDENTIFIER, _valid_text
        if not isinstance(answer, dict) or set(answer) != {"reply", "suggestions"}:
            return None, None, "shape"
        text = answer["reply"]
        if not isinstance(text, str) or not _valid_text(text) or not 0 < len(text.strip()) <= 1200:
            return None, None, "text"
        known = json.dumps([self.context(), self.outputs], ensure_ascii=False)
        for number in re.findall(r"(?<![\w.<])\d+(?:\.\d+)?(?![\w>])", text):
            if not re.search(r"(?<![\d.])" + re.escape(number) + r"(?![\d])", known):
                return None, None, f"number {number}"
        if any(name == "product_step" for name, _ in self.results):
            produced = json.dumps(self.outputs, ensure_ascii=False)
            for number in re.findall(r"(?<![\w.])(\d+(?:\.\d+)?)\s*mm\b", text):
                # Values for a product being prepared must be the ones DataDesk just worked out.
                if not re.search(r"(?<![\d.])" + re.escape(number) + r"(?![\d])", produced):
                    return None, None, f"prepared value {number}"
        used = json.dumps(self.outputs, ensure_ascii=False)
        # A size the employee gave and a tool already used (e.g. the search size) can be shown as its value.
        # Session 22: the employee's own typed number may also be echoed back to them (it is their text, shown
        # only to them); calculated results are still checked below (calculation and prepared-value claims).
        text = re.sub(r"<N\d+>", lambda m: self.numbers[m[0]] if m[0] in self.numbers else m[0], text)
        leftover = re.search(r"<N\d+>|·|\[withheld\]", text)
        if leftover:
            return None, None, f"placeholder {leftover[0]}"
        text = text.replace("’", "'")          # Session 22 (F22-02): "I’ve kept ..." escaped the claim checks
        if ACTION_CLAIM.search(text):
            return None, None, "action claim"
        if APPLIED_CLAIM.search(text):
            return None, None, "applied claim"
        if SELF_CLAIM.search(text):
            return None, None, "self description"
        if HIDDEN_TALK.search(text):
            return None, None, "hidden words"
        if NONE_CLAIM.search(text) and any(r.intent == "search" and r.data.get("results") and not r.data.get(
                "exact_missing") for _n, r in self.results):
            # Session 25 (F24-15): DataDesk's search matched every condition exactly; a reply saying none matched (or
            # none was exact) contradicts the authoritative result.
            return None, None, "contradicts results"
        if ASK_GIVEN.search(text) and self.numbers and any(r.intent == "search" and r.data.get("results") and not
                                                           r.data.get("exact_missing") for _n, r in self.results):
            # Cycle 2 (D25-12): the search already used the employee's number; asking for it again is wrong.
            return None, None, "asks for a given number"
        if self.u.intent == "suitability" and re.match(r"\W*(?:yes|yep|sure|absolutely|definitely|of course|it will|that will|should be fine)\b", text, re.I):
            return None, None, "claim of suitability"
        if CANT_CLAIM.search(text) and any(r.intent == "compare" and len(r.data.get("compared") or []) >= 2
                                           for _n, r in self.results):
            # Cycle 1 (D24-07): DataDesk compared exactly the two products described; a reply saying it could not
            # identify or compare them contradicts the completed step.
            return None, None, "contradicts comparison"
        if not self.results and CHANGE_CLAIM.search(text):
            return None, None, "change without a step"
        if VALUE_CLAIM.search(text) and not any(n == "product_step" for n, _r in self.results):
            # Session 22 (F22-02): "I've kept the width the same and changed the outside diameter" after only a search.
            return None, None, "value change without a step"
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
            # Session 27: "PTFE alone wouldn't establish suitability" and "that needs checking" are cautions, not claims.
            word = SUITABILITY.search(sentence)
            if word and word[0].lower() not in known.lower() and not NEGATED.search(sentence) and not CAUTION.search(sentence):
                return None, None, f"claim {word[0].lower()}"
        restored = self.mask.unmask(text)
        if restored is None:
            return None, None, "unknown reference"
        problem = self.state_claim(restored) or self.calculation_claim(restored) or self.plan_value_claim(restored)
        if problem:
            return None, None, problem
        if VALUE_CLAIM.search(text) and not self.changed():
            # Session 23 (D-120): the execution receipt. A product step that ran but changed nothing (its values were
            # refused or it only asked a question) does not support "I've changed / set / kept ...".
            return None, None, "value change without a receipt"
        shown = json.dumps([self.state.results, self.outputs, [r.data for _n, r in self.results],
                            self.state.focus, self.state.reference, self.state.draft], default=str, ensure_ascii=False)
        for token in (part.strip(".,;:") for found in IDENTIFIER.findall(restored) for part in found.split("/")):
            if not token or not re.search(r"\d", token) or re.fullmatch(r"\d+(?:\.\d+)?-[a-z]+", token, re.I):
                continue
            if token not in shown and token not in self.mask.handles and token not in self.message.text \
                    and token.casefold() not in self.mask.revealed:
                return None, None, f"unknown code {token}"
        suggestions = []
        for s in answer.get("suggestions") or []:
            if isinstance(s, str) and 0 < len(s) <= 80 and not re.search(r"<N\d+>|·", s):
                unmasked = self.mask.unmask(s)
                if unmasked:
                    suggestions.append(unmasked)
        return restored.strip(), suggestions[:3], ""


PRIORITY = ("product_step", "propose_search_term", "drop_task", "compare_products", "explain_sources", "task_status",
            "show_product", "search_products", "find_supplier_rows", "company_knowledge")
EXPORT = re.compile(r"\b(?:export\w*|spreadsheet|workbook|excel|xlsx|customer\s+(?:file|list|sheet))\b", re.I)
STATE_STEPS = {"search_products", "product_step", "find_supplier_rows"}
OUR_RECORDS = re.compile(r"\b(?:we(?:'ve|\s+have|\s+got|\s+do|\s+make|\s+stock|\s+already)|have\s+we|do\s+we|ours|our(?!\s+(?:own\s+)?(?:supplier|vendor)\w*)|records?|catalogue|approved|already|existing|in[\s-]house|both|similar)\b", re.I)
COMPARE_WORDS = re.compile(r"\b(?:compare|comparison|differences?\s+between|vs\.?|versus|side\s+by\s+side|"
                           r"what(?:'s|\s+is)\s+different|what\s+separates|how\s+do\s+(?:they|those|the)\b.*\bdiffer)\b", re.I)
REFERENCE_VERB = re.compile(r"\b(?:go\s+with|use|using|base\w*|start\w*\s+from|off|from|take|pick|choose|copy|like)\b", re.I)
VALUE_CLAIM = re.compile(r"\b(?:i(?:'ve|\s+have)|i'll\s+keep|we(?:'ve|\s+have))\s+(?:now\s+)?(?:kept|changed|set|made|"
                         r"updated|adjusted|noted|switched|used|applied|added|planned)\b|\b(?:kept|changed|set)\s+the\s+"
                         r"(?:width|outer|outside|od|nominal|bore|length|thickness|pitch|grade|finish|material|closure|"
                         r"clearance|reference)\b", re.I)
RELATIVE_WORDS = re.compile(r"\b(?:wider|narrower|longer|shorter|thicker|thinner|bigger|smaller|larger|"
                            r"less|more|off|extra)\b", re.I)
USE_SUPPLIER = re.compile(r"\b(?:use|take|go\s+with|copy|apply)\b.{0,30}\b(?:supplier(?:'s|s)?|their)\b.{0,20}"
                          r"\b(?:sizes?|values?|rows?|parts?|ones?|dimensions|figures|numbers)\b", re.I)
from .objectives import CREATE_CUE  # noqa: E402
FROM_DESCRIBED = re.compile(r"\b(?:from|off|based\s+on|like|using|copy(?:ing)?)\s+(?:the|that|this)\b", re.I)
DESCRIBED_ONE = re.compile(r"\b(?:the|that)\s+(?:[\w.-]+\s+){1,5}(?:ones?|version|option|variant)\b", re.I)
ASKS = re.compile(r"^(?:who|what|which|when|where|why|how|is|are|does|do|did|has|have|should|would)\b[^.!]*\?$", re.I)
READ_ONLY_INTENTS = {"changes", "compare", "conventions", "describe", "duplicates", "explain", "fields", "general", "help",
                     "missing", "provenance", "status", "which_field", "list_extreme"}
# Unambiguous requests DataDesk performs itself before the model writes the reply (fast and exact).
PRERUN = {"search": "search_products", "closest": "search_products", "lookup": "show_product",
          "compare": "compare_products", "create": "product_step", "update": "product_step",
          "retract": "product_step", "supplier_fill": "product_step", "describe": "product_step",
          "duplicates": "product_step", "missing": "task_status", "status": "task_status",
          "provenance": "explain_sources", "source": "find_supplier_rows", "conflict": "explain_sources",
          "batch": "product_step", "resume": "task_status", "explain": "explain_sources",
          # Session 17: company conventions and family fields are DataDesk facts, never model background.
          "conventions": "company_knowledge", "fields": "company_knowledge",
          # Session 18: "I meant 54 not 52" changes the value that was 52 (S18-F11).
          "correct_pair": "product_step", "which_field": "compare_products",
          "previous_results": "search_products"}

VIEW_KEYS = {"results", "search_criteria", "configured_search", "focus", "compared", "comparison", "ranking",
             "criteria", "unmatched", "sources", "planned", "active_task", "restored_search"}
SEARCH_VIEW_KEYS = VIEW_KEYS - {"planned", "active_task"}
# Session 18 (S18-F04): a reply that says it changed, narrowed, corrected or noted something is only shown when a
# DataDesk step actually ran in this turn; otherwise DataDesk handles the message itself.
CHANGE_CLAIM = re.compile(r"\b(?:i(?:'ve|\s+have)?\s+(?:noted|updated|changed|corrected|narrowed|filtered|switched|"
                          r"recorded|replaced|swapped|adjusted)|(?:got|noted)\s+(?:the|that|your)\s+"
                          r"(?:correction|change)|(?:is|are)\s+now\s+(?:using|set|showing|filtered|narrowed)|now\s+using|"
                          r"staying\s+with|sticking\s+with|narrowed\s+(?:it|them|that)\s+down|filtered\s+(?:it|them|to)|"
                          r"updated\s+(?:size|value|the)|here\s+are\s+(?:only|just)\s+the)\b", re.I)
# S18-F13: "prepared ... with the size change applied" - nothing is applied until the employee applies it.
APPLIED_CLAIM = re.compile(r"\b(?:with|has|have|got|been)\s+(?:the\s+|your\s+|that\s+)?(?:\w+\s+){0,3}applied\b|"
                           r"\bapplied\s+(?:it|that|this|the|your)\b|\b(?:is|are)\s+(?:now\s+)?(?:in|on)\s+the\s+"
                           r"(?:record|draft)\b", re.I)
SELF_CLAIM = re.compile(r"\b(?:i'?m|i\s+am)\s+(?:basically|just|essentially|really)\s+(?:chat\s?gpt|gpt)\b|"
                        r"\bbasically\s+chat\s?gpt\b", re.I)
HIDDEN_TALK = re.compile(r"\b(?:mask(?:ed|ing)?|hidden\s+(?:words?|numbers?|values?)|placeholders?|redact\w*|can'?t\s+see\s+(?:the|that|what)|"
                         r"blanked|obscured|(?:is|are|still|stays?|remains?)\s+hidden|typed\s+(?:out\s+)?in\s+full|"
                         r"(?:need|give\s+me)\s+the\s+(?:actual\s+)?numbers?\s+(?:typed|written|spelled))\b", re.I)
PLAN_FIELDS = {"width": "width_mm", "wide": "width_mm", "outer diameter": "outer_mm", "outside diameter": "outer_mm",
               "od": "outer_mm", "o.d": "outer_mm", "nominal": "nominal_mm", "nominal diameter": "nominal_mm",
               "bore": "bore_mm", "length": "length_mm", "long": "length_mm", "thickness": "thickness_mm",
               "thick": "thickness_mm", "seat": "seat_mm", "seat diameter": "seat_mm", "inner diameter": "inner_mm"}
_PLAN_WORDS = r"outer\s+diameter|outside\s+diameter|nominal\s+diameter|seat\s+diameter|inner\s+diameter|width|nominal|bore|length|thickness|seat|o\.?d\.?"
PLAN_FIELD_FIRST = re.compile(r"\b(?P<field>" + _PLAN_WORDS + r")\b[^.;:!?\n\d]{0,18}?(?P<number>\d+(?:\.\d+)?)\s*mm\b", re.I)
PLAN_NUMBER_FIRST = re.compile(r"(?<![\d.])(?P<number>\d+(?:\.\d+)?)\s*mm\s+(?P<field>wide|long|thick|" + _PLAN_WORDS + r")\b", re.I)
ASK_GIVEN = re.compile(r"\btell\s+me\s+the\s+(?:exact\s+)?(?:number|length|size|value|maximum|minimum|limit)\b|"
                       r"\bif\s+you\s+mean\s+the\s+exact\b|\b(?:give|send)\s+me\s+the\s+(?:exact\s+)?(?:number|length|size)\b|"
                       # Cycle 3 (F24-15): "your length range is still ambiguous to me ... which length range do you want?"
                       r"\b(?:still\s+)?ambiguous\s+to\s+me\b|\bwhich\s+(?:length|size|bore|thread)\s+range\b", re.I)
CANT_CLAIM = re.compile(r"\b(?:can'?t|cannot|can\s+not|unable\s+to|couldn'?t|could\s+not)\s+(?:yet\s+)?(?:identify|tell\s+which|"
                        r"find|compare|work\s+out|match|pick\s+out)\b|\bneed\s+(?:the\s+)?(?:two\s+)?(?:product\s+)?"
                        r"(?:references|codes)\b|\baren'?t\s+(?:named|listed|shown)\b", re.I)
# Session 25 (F24-15): "none at an exact 25 or 40 mm length" over results that all matched.
NONE_CLAIM = re.compile(r"\bnone\b[^.?!]{0,40}\b(?:exact\w*|match\w*)|\bno\s+exact\b|\b(?:couldn'?t|could\s+not|didn'?t)\s+"
                        r"find\s+any\b|\bnothing\s+(?:matched|matches)\b|\bnot\s+(?:an?\s+)?exact\s+match|"
                        # Cycle 1 (F24-16): "BLT-M10X100-ZP ... are 100 mm so they don't meet the length filter".
                        r"\b(?:don'?t|doesn'?t|do\s+not|does\s+not|wouldn'?t|won'?t)\s+(?:quite\s+)?(?:meet|match|fit|"
                        r"satisfy|qualify)\b|\b(?:outside|beyond)\s+(?:the|your)\s+(?:range|limit|filter|length|size)", re.I)
ACTION_CLAIM = re.compile(r"\b(?:i(?:'ve|\s+have)?|we(?:'ve|\s+have)?|it(?:'s|\s+has\s+been|\s+is))\s+(?:now\s+)?"
                          r"(?:saved|applied|approved|verified|submitted|exported|published|ordered|emailed|booked)\b",
                          re.I)
CALCULATION = re.compile(r"\b(?:gives|giving|makes\s+it|comes\s+to|works\s+out\s+(?:to|at)|becomes|would\s+be|"
                         r"so\s+(?:it(?:'s|\s+is)|the\s+(?:new\s+)?\w+\s+(?:is|would\s+be))|new\s+\w+\s+(?:is|of)|"
                         r"adjusted\s+\w+\s+(?:is|of))\s*(?:about\s+|roughly\s+)?(\d+(?:\.\d+)?)\s*mm\b", re.I)
# Session 20: claims about the plan's state and reference, checked against DataDesk's state after the turn.
PLAN_CLAIM = re.compile(r"\b(?:i(?:'ve|’ve|\s+have)?\s+(?:set\s+(?:this|it|that|one|the\s+plan)\s+up|set\s+up\s+(?:a|the|this|"
                        r"your)|set\s+the\s+plan|planned\s+(?:it|this|a|the)|started\s+(?:a|the)\s+(?:new\s+)?\w+\s+plan)|"
                        r"(?:plan|product)\s+is\s+(?:now\s+)?(?:set\s+up|planned|started|in\s+place))\b", re.I)
REFERENCE_CLAIM = re.compile(r"\b(?:based\s+on|(?:as|is)\s+(?:the|a|your)\s+(?:reference|base|starting\s+point)|"
                             r"(?:best\s+|good\s+)?starting\s+point(?:\s+is|:)|reference\s+is|switch(?:ed)?\s+(?:the\s+plan\s+|it\s+)?to|"
                             r"(?:i'?ll|i’ll|i\s+will|i'?ve|i’ve|i\s+have)\s+(?:use[d]?|take[n]?|chose|chosen|picked))"
                             r"(?:\s+(?:the\s+)?(?P<code>[A-Za-z0-9][\w./-]*\d[\w./-]*)|(?P<bare>))", re.I)
SUITABILITY = re.compile(r"\b(?:suitab\w*|interchangeab\w*|equivalent\w*|compatib\w*|certif\w*|guarantee\w*)\b", re.I)
CAUTION = re.compile(r"n't\b|\b(?:not|never|no|alone|depends?|check\w*|confirm\w*|establish\w*|prove[sn]?|whether|before|without|need\w*|only|"
                     r"unless|if|general\w*|often|typical\w*)\b", re.I)
NEGATED = re.compile(r"\b(?:not|never|doesn't|don't|can't|cannot|isn't|no)\b[^.]{0,60}\b(?:suitab|interchangeab|"
                     r"equivalent|compatib|certif|guarantee)", re.I)


BESIDE_OURS = re.compile(r"\b(?:compar\w+|differ\w*|versus|vs|against|like\s+ours?|same\s+as|closest|equivalent|match\w*|stock\w*|our\s+own|ours)\b", re.I)
REPAIR_WITHIN = 14          # seconds after which a failed reply is replaced by DataDesk's own words instead of asked again
LOOKING = re.compile(r"\b(?:find|search|show|look|list|which|what|any|have\s+we|got)\b", re.I)
SEVERAL = re.compile(r"\b(?:and|then|also|plus|as\s+well)\b|[;,]|\?\s*\S|\s-\s", re.I)
REPAIR = (
    ("number", "it contains a number that is not in memory or the tool outputs. Leave that number out."),
    ("prepared value", "it states a size DataDesk did not work out for this product. Use only the values in the last tool output."),
    ("placeholder", "it repeats a placeholder or private word. Say it in ordinary words."),
    ("action claim", "it says something was saved, applied, approved or sent. Say what is suggested or still to be done."),
    ("applied claim", "it says a value was applied. The employee applies suggestions; say it is suggested or planned."),
    ("self description", "it describes you as ChatGPT. You are DataDesk's assistant."),
    ("hidden words", "it talks about something being hidden or not visible. Answer naturally without mentioning that."),
    ("contradicts results", "every product found meets all the conditions, so don't say none matches or that some fall outside."),
    ("contradicts comparison", "DataDesk did compare these products. Use the comparison in the tool output."),
    ("asks for a given number", "it asks for a number the employee already gave and DataDesk already used."),
    ("change without", "it says something was changed but no step changed anything. Call the tool, or describe what you found."),
    ("value change", "it says a value was changed, set or kept, but DataDesk's plan did not change. Call product_step, or say what is needed."),
    ("claim", "it reads as a promise that a product suits a job or can replace another. Say what would have to be checked."),
    ("unknown reference", "it names a product that is not in memory or the tool outputs. Use only those P references."),
    ("unknown code", "it contains a code that is not in memory or the tool outputs. Leave it out."),
    ("plan", "it describes the plan differently from DataDesk. Use only the plan in memory and the last tool output."),
    ("reference claim", "it names the wrong reference product. Use the reference in memory.product_in_progress."),
    ("calculation", "it states a calculated size DataDesk did not work out. Leave the result out or call the tool."),
)


def repair_note(problem):
    return next((note for key, note in REPAIR if problem.startswith(key)), "it could not be confirmed against the tool outputs; keep "
                "to what they say, in a few plain sentences.")


def catalogue_text(turn):
    from .steps import catalogue_guide
    guide = catalogue_guide(turn)
    return ("\nThis business records these product families: " + json.dumps(guide, ensure_ascii=False, separators=(",", ":"))) if guide else ""


def compose(results, primary, limit=2000):
    """DataDesk's own reply for a turn: every distinct step in the order it ran (Session 19.2).

    Showing only the highest-priority step dropped the supplier row, the comparison provenance or the approval
    steps whenever a compound request also prepared a product. A repeated step keeps only its newest outcome;
    if the whole reply is too long, the least consequential steps are left out, never the primary one."""
    newest = {}
    for order, (name, result) in enumerate(results):
        key = (name, result.data.get("intent") or result.intent)
        if name == "product_step" and result.intent in ("create", "update", "correct_pair", "retract"):
            key = (name, "plan")          # the plan after the last change is the plan
        if name == "search_products" and len({(r.data.get("results") or [{}])[0].get("family") for n, r in results if n == name and r.data.get("results")}) < 2:
            key = (name, "search")        # Session 27.1: two searches for the same request: only the better-informed last one is told
        newest[key] = (newest.get(key, (order,))[0], result)
    parts, texts = [], set()
    ordered = sorted(newest.values(), key=lambda pair: pair[0])
    if len(ordered) > 1:
        listed = any(r.data.get("sources") for _o, r in ordered)
        if primary.intent == "source" and not primary.data.get("sources") and listed:
            primary = next(r for _o, r in ordered if r.data.get("sources"))     # Session 27.1: "which part?" is not asked beside the answer
        useful = [pair for pair in ordered if pair[1] is primary or not (
            pair[1].intent in ("clarify", "unclear") or pair[1].data.get("not_found")
            or (pair[1].intent == "search" and not pair[1].data.get("results"))
            or (pair[1].intent == "duplicates" and not pair[1].data.get("results") and "not conclusive" in (pair[1].text or ""))
            or (pair[1].intent == "source" and not pair[1].data.get("sources") and any(r.data.get("sources") for _o, r in ordered)))]
        ordered = useful or ordered
    shown_sets = []
    for _order, result in ordered:
        text = (result.text or "").strip()
        listed = frozenset(r.get("material_id") for r in result.data.get("results") or [])
        if listed and listed in shown_sets and not result.data.get("sources") and result is not primary:
            continue          # Session 29: the same products found again by a later step are not told twice
        if listed:
            shown_sets.append(listed)
        if text and text not in texts:
            texts.add(text)
            parts.append(result)
    superseded = {id(r) for n, r in results if n == "search_products" and (n, "search") in newest and newest[(n, "search")][1] is not r}
    if primary not in parts and primary.text and id(primary) not in superseded:
        parts.insert(0, primary)
    rank = {id(r): (r is not primary, PRIORITY.index(n) if n in PRIORITY else len(PRIORITY))
            for n, r in results}
    while len(parts) > 1 and len("\n\n".join(r.text.strip() for r in parts)) > limit:
        parts.remove(max(parts, key=lambda r: rank.get(id(r), (True, len(PRIORITY)))))
    return "\n\n".join(r.text.strip() for r in parts)[:limit]


def run(ctx, conversation, message, state, u, provider, settled=None):
    """Run one model-led turn. Returns (text, data) or raises ProviderUnavailable for the local fallback."""
    from .engine import Result
    turn = Turn(ctx, conversation, message, state, u)
    started = monotonic()
    calls = turn.prerun() if settled is None else turn.adopt(settled)
    guide = catalogue_text(turn)

    def step(call):
        context = turn.context()
        rounds = MAX_ROUNDS + 1            # Session 19.2: compound requests; Session 27: any request, so a reply can be corrected
        repairing = False
        for round_number in range(rounds):
            last = round_number == rounds - 1
            if round_number and not repairing:
                context = turn.context()        # memory reflects what earlier steps in this turn changed
            repairing = False
            request = {"protocol": "datadesk-agent-v1", "mode": "agent",
                       "instructions": INSTRUCTIONS + (PLANNER_INSTRUCTIONS if planner() else "") + guide,
                       "context": turn.outgoing(context), "tools": [] if last else TOOLS, "calls": turn.outgoing(calls),
                       "answer_schema": ANSWER_SCHEMA, "output_token_limit": 700}
            turn.asked = True
            response = call(request)
            if set(response) == {"usage", "tool_calls"}:
                if last:
                    raise ProviderUnavailable("The assistant could not finish.")
                for tool_call in response["tool_calls"][:MAX_CALLS_PER_ROUND]:
                    output = turn.run_tool(tool_call.get("name"), tool_call.get("arguments"))
                    calls.append({"call_id": tool_call["id"], "name": tool_call.get("name"),
                                  "arguments": tool_call.get("arguments"), "output": output})
                if turn.finished(calls):
                    return None             # DataDesk's own words are the answer; another request would only be discarded
                continue
            if set(response) == {"usage", "answer"}:
                # Session 23 (D-121): an answer that leaves a requested read-only objective undone is not final.
                # DataDesk runs the missing steps itself (never a plan or a change) and the model answers again.
                extra = [] if (last or turn.completion_checked) else turn.outstanding_calls()
                turn.completion_checked = True
                added = 0
                for name, args in extra[:MAX_CALLS_PER_ROUND]:
                    output = turn.run_tool(name, args)
                    if "error" not in output:
                        calls.append({"call_id": f"d{len(calls)}", "name": name, "arguments": args, "output": output})
                        added += 1
                if added:
                    if turn.finished(calls):
                        return None
                    continue
                problem = "" if turn.local_reply else turn.reply(response["answer"])[2]
                if problem and not last and not turn.repaired and monotonic() - started < REPAIR_WITHIN:
                    # Session 27 (D-164): a reply DataDesk can't show is explained to the model once. Dropping it lost correct
                    # answers over one word and left the employee with a generic sentence.
                    turn.repaired = problem
                    context = {**turn.context(), "your_last_reply": response["answer"].get("reply", "")[:900],
                               "not_shown_because": repair_note(problem)}
                    repairing = True
                    continue
                return response["answer"]
            raise ProviderUnavailable("The assistant could not finish.")
        raise ProviderUnavailable("The assistant could not finish.")

    local = bool(turn.results) and turn.finished(calls)
    try:
        answer = None if local else provider.converse(ctx, message, step)
        local = local or answer is None
    except ProviderUnavailable as exc:
        if not turn.results:
            raise
        # Tools already ran (and may have prepared suggestions): never run them twice; show their local answer.
        from .structured import failure_code
        answer, failure = None, failure_code(exc)
    else:
        failure = None
    text, suggestions, problem = turn.reply(answer) if answer is not None else (None, None, "")
    if text and not turn.clarification and "?" in text and turn.analysis.has("product") and not (
            turn.state.reference or turn.state.pending_create or turn.state.draft):
        # Session 23 (F23-03): the model asked which of several shown products the employee means without calling a
        # tool. DataDesk records that question too, so the answer continues the original request.
        pool = {r["material_id"]: r for r in [*turn.initial_results, *turn.state.results] if r.get("material_id")}
        named = [r for code, r in pool.items() if re.search(rf"(?<![\w-]){re.escape(code)}(?![\w-])", text)]
        if len(named) >= 2:
            from . import followup
            turn.clarification = followup.record("reference", message, named[:5], "create", "asked which product")
            turn.clarify_rows = named[:5]
    if problem:
        import logging
        logging.getLogger("desk.ai").warning("agent reply not shown: %s", problem)
    data = {}
    latest_search = -1
    for index, (_name, result) in enumerate(turn.results):
        if "results" in result.data and ("search_criteria" in result.data or "configured_search" in result.data):
            latest_search = index
            for key in SEARCH_VIEW_KEYS - {"sources"}:       # supplier rows found in this same turn stay on screen beside the products
                data.pop(key, None)
        for key, value in result.data.items():
            if key == "suggestions":
                continue
            data[key] = value
    # The most consequential step decides the turn's intent and fallback text, not simply the last one. What the
    # employee sees and what later turns refer to (results, criteria, focus, comparison) always comes from the
    # newest step that produced it: a fresh search after a status check must replace the old cards (S18-F03).
    # A step that found nothing (an unknown code) never outranks one that did (S18-F08).
    ranked = sorted(turn.results, key=lambda pair: (bool(pair[1].data.get("not_found")) or "not conclusive" in (pair[1].text or ""),
                                                    PRIORITY.index(pair[0]) if pair[0] in PRIORITY else len(PRIORITY)))
    primary = ranked[0][1] if ranked else None
    if primary is not None:
        primary_index = [r for _n, r in turn.results].index(primary)
        later = turn.results[primary_index + 1:]
        newer = {key for _n, r in later for key in r.data if key in VIEW_KEYS}
        if primary_index < latest_search:
            newer |= SEARCH_VIEW_KEYS - {"sources"}
        for key, value in primary.data.items():
            if key != "suggestions" and key not in newer:
                data[key] = value
    data["intent"] = primary.intent if primary else "conversation"
    data["tools"] = [name for name, _ in turn.results]
    if turn.analysis.objectives:
        data["objectives"] = turn.ledger()
    if turn.clarification and not (turn.state.reference or turn.state.pending_create or turn.state.draft):
        # Session 23 (D-118): the candidates the employee is asked to choose between, and the request to continue.
        data["clarification"] = turn.clarification
        data["results"] = turn.clarify_rows
        for key in ("search_criteria", "configured_search"):
            data.pop(key, None)
        data.pop("aside", None)      # the question belongs to the task: the next turn must see it
    data["elapsed_ms"] = int((monotonic() - started) * 1000)
    if not turn.results and not data.get("clarification"):
        data["aside"] = True
    if text and not turn.local_reply:
        data["worded_by"] = "ai"
        data["suggestions"] = suggestions or (primary.data.get("suggestions", []) if primary else [])
        return text[:2000], data
    if primary is not None:
        # Configured-family details, supplier values or a reply DataDesk couldn't confirm: DataDesk's own words.
        data["worded_by"] = "local"
        if failure is None and not (local and not turn.asked):
            data["interpreted_by"] = "ai"       # Session 26: a turn the provider refused or dropped was not read by the AI
        data["suggestions"] = primary.data.get("suggestions", [])
        if not text and not local:
            data["failure"] = failure or "ungrounded"
            data["check"] = problem
        shown = turn.results
        if any(n == "product_step" and r.data.get("planned") or r.data.get("proposed") for n, r in shown) and not LOOKING.search(message.text):
            # Session 27: a search the model needed to place a description is not part of the answer to "the first one, but 2.5 thick".
            # Nor is the supplier row again: the plan names the row and every value taken from it.
            shown = [pair for pair in shown if pair[0] not in ("search_products", "task_status", "show_product", "find_supplier_rows")] or shown
        told = compose(shown, primary)
        held = {}
        if turn.unused:
            try:
                held = turn.planned_facts()
            except (KeyError, TypeError, AttributeError, LookupError):
                held = {}
            family = turn.family_in_play()
            from .interpretation import fields_for
            from . import query as catalogue_query
            release = catalogue_query.released_revisions(ctx.workspace).filter(item_id=turn.state.reference["id"]).first() if (
                turn.state.reference or {}).get("id") else None
            # A value DataDesk read itself is in the plan; only what is really unchanged is named.
            turn.unused = [f.name for f in fields_for(ctx.workspace, family) if f.name in turn.unused and (
                held.get(f.key) in (None, "") or (release is not None and str(held.get(f.key)) == str(release.facts.get(f.key))))]
        if turn.unused and any(n == "product_step" for n, _r in turn.results):
            names = " and the ".join(turn.unused[:3])
            told = f"{told}\n\nI haven't changed the {names} yet: tell me the exact value."
        return told[:2000], data
    raise ProviderUnavailable("The AI reply could not be confirmed.")
