"""What an employee message asks for, as a set of objectives rather than one label (Session 19.2).

`intent.understand` picks exactly one intent by the first matching rule. Untouched evaluations kept landing
near 70% because natural paraphrases of an already-corrected request matched a different rule first, and that
single label was then enforced: DataDesk pre-ran the wrong step, blocked the right tools or answered without
the model. Compound requests ("find X, check the supplier and start a plan") lost everything after the first
objective.

This module looks for every objective independently, with broad cue families instead of sentence patterns.
It never performs or authorises anything on its own. DataDesk uses it to:

- prefetch read-only company evidence the message needs (conventions, approval steps, family fields,
  provenance of a comparison), so a company question is answered from DataDesk records, not model background;
- avoid pre-running a single state-changing step for a compound request, leaving the sequence to the model
  with DataDesk's tools;
- tell the model which objectives the employee asked for, so it completes each or says what prevents it;
- keep product tools available when the message also asks for product work.

Cue precision is deliberately modest: a false positive only fetches read-only evidence. Writes still need
the employee's explicit evidence and the existing proposal and approval controls.
"""
import re
from dataclasses import dataclass, field

QUESTION = re.compile(r"\?|^\s*(?:how|what|whats|what's|which|who|where|why|when|is|are|do|does|did|can|could|"
                      r"would|should|explain|tell|describe)\b|\b(?:explain|tell\s+me|walk\s+me\s+through)\b", re.I)
NAMING = re.compile(r"\b(?:naming|house\s+style|conventions?|numbering|code\s+format|name\s+format|agreed\s+(?:name|term|wording)|"
                    r"(?:name|term|wording)\s+(?:we|do\s+we)\s+(?:use|call)|"
                    r"(?:normal|usual|standard|our)\s+(?:naming\s+)?format|"
                    r"what\s+(?:do|should|would)\s+we\s+call|decide\s+what\s+to\s+call|how\s+(?:do|should|would)\s+"
                    r"(?:we|i|you)\s+(?:normally\s+|usually\s+|typically\s+)?(?:name|call|number|code)|name\s+(?:these|them|it|new|our|a\s+new)\b(?!\s+[A-Z0-9-]{4,}))"
                    r"|\bformat\w*\b.{0,30}\bcodes?\b|\bcodes?\b.{0,30}\bformat\w*"
                    r"|\b(?:next|free|available|unused)\s+(?:\w+\s+){0,2}codes?\b|\bwhat\s+code\s+(?:should|would|will|can)\b",
                    re.I)
APPROVAL = re.compile(r"\b(?:approv\w*|sign(?:ed|s)?[\s-]*off|sign\s+(?:it|this|that|them)\s+off|release[sd]?|eligible|"
                      # Session 25 (F24-11): "what happens before a customer can get it?", "send it to the customer".
                      r"customers?\s+(?:can|could|will|gets?|sees?|receives?)\b|before\s+(?:a|the|our)\s+customers?|"
                      r"(?:get|go|goes|gets|reach\w*|make\s+it)\s+(?:to|into|onto)\s+(?:the|a|our)\s+customers?|submit\w*|"
                      r"customer\s+(?:list|lists|price\s+list|catalogue)|"
                      r"(?:send|give|hand)\s+(?:it|this|that)\s+(?:over\s+)?to\s+(?:a|the)\s+customers?|go(?:es)?\s+(?:live|out)|"
                      r"(?:be|is|it'?s|goes)\s+live|"
                      r"customer\s+(?:spreadsheet|workbook|excel|file)|export\w*|verif\w*|review\w*|publish\w*)\b", re.I)
PROCESS = re.compile(r"\b(?:how|what|who|steps?|process|before|need\s+to|has\s+to|have\s+to|must|left|eligible|"
                     r"(?:can|could|may)\s+(?:i|we)|allowed|myself|ourselves|someone|anyone|same\s+as|after|"
                     r"explain|happen|requirements?)\b", re.I)
FIELDS = re.compile(r"\b(?:fields?|details|info(?:rmation)?|attributes|data)\b.{0,40}\b(?:record\w*|keep|store|"
                    r"have|need\w*|include\w*|capture\w*|hold)\b|\b(?:what|which)\s+(?:do|does)\s+.{0,30}\brecords?\s+"
                    r"(?:include|contain|have|need)|\bwhat\s+do\s+we\s+(?:record|keep|store|capture)\b", re.I)
SUPPLIER = re.compile(r"\bsuppliers?\b|\bspec(?:ification)?s?\s+(?:sheet|for)\b|\bdata\s*sheets?\b|\bvendor\b", re.I)
DUPLICATE = re.compile(r"(?<!n't )(?<!not )\balready\b|\bduplicat\w*|\b(?:same|identical)\s+(?:sizes?|dimensions|values|specs?)\b(?!\s*(?:please|thanks|then|instead)?\W*$)|"
                       r"\bdo\s+we\s+(?:already\s+)?(?:stock|carry|have|make)\s+(?:this|that|it|one|something)\b|"
                       r"\bsomething\s+like\s+(?:this|that|it)\b|\bexisting\s+(?:one|record|product)\b", re.I)
PROVENANCE = re.compile(r"\bwhere\b.{0,70}\bfrom\b|\bsources?\s+(?:of|for)\b|\bwhich\s+(?:approved\s+)?revisions?\b|"
                        r"\bcame\s+from\b|\btrace\b|\bhow\s+do\s+(?:you|we)\s+know\b|"
                        # Session 25: "is that value verified?", "which record did you copy those from?"
                        r"\b(?:is|are|was|were|has|have)\s+(?:that|this|those|these|it|they|the\s+\w+)\s+(?:\w+\s+){0,2}(?:been\s+)?"
                        r"(?:verified|checked|confirmed|unverified)\b|\bcop(?:y|ied)\s+(?:those|these|them|that|it)\s+from\b", re.I)
STATUS = re.compile(r"\bmissing\b|\bstill\s+(?:need|missing|outstanding|to\s+do)|\bwhat(?:'s|\s+is)\s+left\b|"
                    r"\boutstanding\b|\bneed\s+from\s+me\b|\bwhat\s+else\s+(?:do|does|is)\b|\bleft\s+(?:to\s+do|before)\b",
                    re.I)
# Starting a product, and changing one; a question only counts as product work with a change cue.
CREATE_CUE = re.compile(r"\b(?:start|plan|set\s+(?:it\s+|one\s+|this\s+)?up|create|build|prepare|draft|adding\s+an?\b|"
                        r"introduc\w*\s+an?\b|"
                        r"make\s+(?:a|one|me\s+a)\s+new|new\s+(?:one|plan|record|\w+\s+plan)\b|get\s+.{0,20}going|"
                        # Session 24: "new bearing from the 15 mm open one", "a new nut based on ..."
                        r"new\s+[\w-]+(?:\s+[\w-]+)?\s+(?:from|off|based\s+on|like|using)\b)",
                        re.I)
CHANGE_CUE = re.compile(r"\b(?:make\s+(?:it|this|that)|bas(?:e|ed)\s+(?:it\s+)?(?:on|off)|starting\s+point|"
                        r"as\s+the\s+(?:base|reference)|swap|switch|instead|rather\s+than|go\s+off|use\s+(?:the|that|"
                        r"this)\s+\w+(?:\s+\w+)?\s+(?:one|version|as)|wider|narrower|longer|shorter|bigger|smaller|"
                        r"thicker|thinner|bump|increase|decrease|(?-i:[Cc]ode\s+[A-Z0-9][A-Za-z0-9-]{3,}))", re.I)
REQUEST = re.compile(r"\b(?:can|could|would|will)\s+you\b|\bplease\b|^\s*(?:let'?s|lets|i\s+(?:need|want))\b", re.I)
SEARCH = re.compile(r"\b(?:have|has)\s+we\s+got\b|\bis\s+there\s+any\b|\b(?:check|look\s+(?:in|through)|go\s+through)\s+(?:our|the)\s+(?:records|catalogue|catalog|"
                    r"system|database)\b|\b(?:find|search|show|list(?=\s+(?:the|all|any|our|me|every)\b)|pull\s+up|look\s+(?:for|up)|grab|bring\s+up|got\s+any|"
                    r"do\s+we\s+(?:have|stock|carry))\b", re.I)

COMPARE = re.compile(r"\b(?:compare|comparing|comparison|versus|vs\.?|side\s+by\s+side|differ|differs|difference|"
                     r"differences)\b", re.I)
IMPERATIVE = re.compile(r"^\W*(?:ok(?:ay)?|right|so|please)?[,\s]*(?:plan|make|start|create|set\s+up|use|add|base|find|show|"
                        r"compare|get|build|prepare|draft|take|copy|new)\b", re.I)
PRODUCT_NOUN = re.compile(r"\b(?:seals?|gaskets?|bearings?|bolts?|nuts?|washers?|pulleys?|housings?|products?|parts?|"
                          r"wipers?|u-?cups?|ones?)\b", re.I)

# Objectives that need DataDesk evidence or an operation (as opposed to chat or general background).
ACTIONABLE = ("search", "supplier", "product", "duplicates", "naming", "approval", "fields", "provenance", "status")
PLAIN = {"search": "find matching approved products", "supplier": "check confirmed supplier documents",
         "product": "start, change or correct the product plan", "duplicates": "check for an existing similar record",
         "naming": "retrieve this company's naming conventions", "approval": "explain the approval and release steps",
         "fields": "list which fields this family records", "provenance": "say where the shown values came from",
         "status": "say what the product still needs"}


@dataclass
class Analysis:
    objectives: list = field(default_factory=list)

    @property
    def compound(self):
        return len(self.objectives) >= 2

    def has(self, name):
        return name in self.objectives

    def plain(self):
        return [PLAIN[o] for o in self.objectives]


def analyse(text, u, state):
    """Every objective the message carries, in a stable order. `u` is the local Understanding."""
    extraction = u.extraction
    claims = extraction["claims"]
    in_progress = bool(state.draft or state.pending_create or state.planned)
    # Session 24 (D24-13): "plan a new one from the foot mount one, what's still missing?" is an instruction followed by a
    # question; the instruction still counts.
    question = bool(QUESTION.search(text)) and not REQUEST.search(text) and not IMPERATIVE.search(text)
    found = []

    def add(name):
        if name not in found:
            found.append(name)

    # A size inside a product request ("based on X but 30 mm long") is a value, not a request to search.
    searched = (bool(SEARCH.search(text)) and not FIELDS.search(text)) or (
        bool(extraction.get("search")) and u.intent in ("search", "closest", "previous_results"))
    if searched and not (in_progress and DUPLICATE.search(text) and not extraction.get("search")):
        add("search")
    if COMPARE.search(text) and (PRODUCT_NOUN.search(text) or re.search(r"\d", text)) and not SUPPLIER.search(text):
        # Session 23 (F23-14): comparing products ("the 25 bore shielded bearing with the rubber sealed one") is
        # product retrieval, not a trade-term definition, even when it mentions trade terms.
        add("search")
    if SUPPLIER.search(text) and not re.search(r"\bsupplier\s+(?:price|cost|terms)", text, re.I):
        add("supplier")
    change = CHANGE_CUE.search(text)
    if change and question and re.fullmatch(r"wider|narrower|longer|shorter|bigger|smaller|thicker|thinner",
                                            change.group(0), re.I):
        change = None      # Session 24: "anything with a bigger seat?" is a comparative question, not a change
    if change or "material_id" in claims or (CREATE_CUE.search(text) and not question) or (
            u.intent in ("update", "correct_pair", "retract")) or (u.intent == "create" and not question):
        add("product")
    if DUPLICATE.search(text) and (in_progress or "product" in found or u.intent == "duplicates"):
        add("duplicates")
    if NAMING.search(text):
        add("naming")
    if APPROVAL.search(text) and PROCESS.search(text):
        add("approval")
    if FIELDS.search(text) and not extraction.get("search"):
        add("fields")
    if PROVENANCE.search(text):
        add("provenance")
    # Session 22 (C22-06): "we're adding a 30 mm U-cup ... what do you still need from me?" asks what a new record
    # needs even before anything is planned.
    if STATUS.search(text) and (in_progress or "product" in found or CREATE_CUE.search(text)):
        add("status")
    return Analysis([o for o in ACTIONABLE if o in found])


# Session 29 (D-187): a message in several parts. Session 28's untouched misses were messages whose first part a DataDesk
# shortcut answered exactly while a second part ("- do we have it?", "if not, set one up", "and what's missing?") was never
# read by anyone. Splitting on the places people join requests is deliberately simple: a false positive only means the
# model also reads a message DataDesk had answered; a false negative is the old behaviour.
JOINS = re.compile(r"\s[-\u2013\u2014]+\s|\.{3}|\u2026|;|\?(?=\s*\S)|"
                   r",?\s+(?:and\s+)?(?:then|if\s+not|if\s+so|otherwise|or\s+else|also|plus|as\s+well)\b|"
                   r",\s*(?:and\s+)?(?=(?:can|could|do|does|did|is|are|was|have|has|what|which|how|where|why|who|"
                   r"tell|show|check|let\s+me|start|set|make|copy|use)\b)", re.I)


def parts(text):
    """The pieces of a message that each carry a request (two or more words, not a bare code or number)."""
    pieces = [p for p in JOINS.split(text or "") if p]
    # Words, not codes: "QA-RS-1800 - 1 mm wider" is one request (a code and its change).
    return [p.strip() for p in pieces if len(re.findall(r"(?<![\w-])[A-Za-z]{2,}(?![\w-])", p)) >= 2]


def several_parts(text):
    return len(parts(text)) >= 2


# Read-only answers DataDesk can hand to the model as a completed step, and the tool the step is shown as.
ADOPTED = {"search": "search_products", "list_extreme": "search_products", "observed": "search_products",
           "count": "search_products", "lookup": "search_products", "source": "find_supplier_rows",
           "compare": "compare_products"}


# Session 21: questions about DataDesk itself are answered from DataDesk's own accurate statements (agent.ABOUT).
ABOUT_SUBJECT = re.compile(r"\b(?:this|datadesk|the\s+(?:application|app|"
                           r"system|ai|assistant|software)|it|you|we|an?\s+employee)\b", re.I)
ABOUT_TOPICS = (
    ("excel_import", re.compile(r"\b(?:excel|spreadsheets?|workbooks?|csv)\b.{0,40}\b(?:use|import|upload|load|bring|read|work)\w*|\b(?:use|import|upload|load|bring|read|work\s+with)\b.{0,40}"
                                r"\b(?:excel|spreadsheets?|workbooks?|csv)\b", re.I)),
    ("mistakes", re.compile(r"\b(?:ai|you|it|assistant|datadesk)\b.{0,20}\b(?:gets?|got|goes|makes?|is|are)\b.{0,20}\b(?:wrong|mistakes?|errors?)\b", re.I)),
    ("unavailable", re.compile(r"^(?!\W*why\b).*\b(?:ai|openai|internet|provider|chatgpt|model)\b.{0,30}\b(?:down|unavailable|offline|goes\s+(?:off|down)|stops?|breaks?|fails?|not\s+work\w*)\b|"
                               r"\bwithout\s+(?:the\s+)?(?:ai|internet)\b", re.I)),
    ("training", re.compile(r"\b(?:train\w*|shared?\s+with|sold?|used?)\b.{0,30}\b(?:the\s+ai|openai|chatgpt|model|others?|competitors?)\b|\bour\s+data\b.{0,30}\b(?:train\w*|shared|safe|private|go|goes|leave)", re.I)),
    ("duplicates_check", re.compile(r"^\W*(?:can|could|does|do|will|would)\b.{0,25}\b(?:detect|find|spot|catch|stop|prevent|check\s+for)\b.{0,15}\bduplicat\w*\W*$", re.I)),
    ("gaps", re.compile(r"^\W*(?:can|could|does|do|will|would|how)\b.{0,30}\b(?:missing|incomplete)\W*$|^\W*(?:can|does|will)\b.{0,30}\binformation\s+is\s+missing\b", re.I)),
    ("sources_of_values", re.compile(r"^\W*how\b.{0,20}\b(?:it|datadesk|you|we|the\s+system)\b.{0,12}\bknow\b.{0,15}\bwhere\b.{0,40}\b(?:from|comes?)\b", re.I)),
    ("my_work", re.compile(r"\bwhere\b.{0,25}\b(?:my|see|find)\b.{0,25}\b(?:drafts?|work|them|unfinished)\b|\b(?:waiting|left)\s+(?:on|for)\s+me\b|\bmy\s+(?:drafts|unfinished\s+\w+|to-?do)\b", re.I)),
    ("data_issues", re.compile(r"\bhow\b.{0,20}\b(?:report|flag|log|raise)\b|\b(?:report|flag)\s+(?:a|the|this|that|it)\b.{0,20}(?:mistake|error|problem|duplicate|wrong|$)", re.I)),
    ("history", re.compile(r"\b(?:who|see|track|record|history|audit|log)\b.{0,30}\b(?:i|we|they|someone|anyone|was|were)\b.{0,12}\b(?:changed?|edited|did|done)\b|\bwho\s+(?:changed|edited|approved)\b.{0,20}\bwhat\b", re.I)),
    # Session 25: "can sales staff see the drawing number?", "who can see our costs?".
    ("confidentiality", re.compile(r"\b(?:can|could|do|does|will|would)\s+(?:the\s+|our\s+)?(?:sales(?:\s+(?:staff|people|team))?|"
                                   r"customers?|staff|employees?|everyone|anyone|other\s+(?:users?|people|staff)|reviewers?|"
                                   r"the\s+ai|openai|chatgpt)\b.{0,50}\b(?:see|view|access|get|read|know)\b|\bwho\s+(?:can|gets\s+to)\s+"
                                   r"(?:see|view|access)\b|\bis\s+(?:the\s+|our\s+)?[\w\s]{2,30}\s+(?:visible|confidential|kept\s+private)\b",
                                   re.I)),
    ("supplier_conflicts", re.compile(r"\bsuppliers?(?:'s|’s)?\b.{0,40}\b(?:wrong|incorrect|mistakes?|errors?|out\s+of\s+date|"
                                      r"disagree\w*)\b", re.I)),
    ("revisions", re.compile(r"\b(?:change|edit|overwrite|modify|alter|mess\s+up)\w*\b.{0,40}\bapproved\b|\bapproved\b.{0,40}"
                             r"\b(?:change|edit|overwrit)\w*", re.I)),
    ("configuration", re.compile(r"\bconfigur\w*|\b(?:our|my)\s+own\s+(?:product\s+)?(?:categories|families|fields|types|"
                                 r"products)|\bset\s+up\s+(?:our|my|new)\s+(?:product\s+)?(?:categories|families|fields)", re.I)),
    ("uncertainty", re.compile(r"\b(?:doesn'?t|does\s+not|don'?t|do\s+not)\s+know\b|\bnot\s+sure\b|\bmake\s+(?:things|stuff|"
                               r"values|it)\s+up\b|hallucinat\w*|\bguess\w*", re.I)),
    ("product_lifecycle", re.compile(r"\b(?:retire|withdraw|discontinu|obsolete|delete|phase\s+out)\w*\b.{0,50}"
                                    r"\b(?:products?|parts?|items?|records?|codes?|it|one)\b|\b(?:products?|parts?|"
                                    r"items?|records?)\b.{0,30}\b(?:retire|withdraw|discontinu|obsolete|phase\w*\s+out)\w*", re.I)),
    ("data_issues", re.compile(r"\bdata\s+(?:issues?|quality|problems?)\b|\b(?:issues?|problems?|errors?)\b.{0,40}"
                               r"\b(?:historical|imported|old|legacy)\s+(?:records?|data|products?)", re.I)),
    ("business_learning", re.compile(r"\blearn\w*\b|\bremember\w*\b", re.I)),
    ("time", re.compile(r"\bsave\s+(?:us\s+)?time\b|\bfaster\b|\bcompared\s+(?:with|to)\s+(?:excel|spreadsheets?)|"
                        r"\bwhy\s+(?:would|should)\s+we\s+use\b", re.I)),
    ("about", re.compile(r"\bwhat\s+(?:does|can)\s+(?:this|datadesk|it|the\s+\w+)\b.{0,30}\b(?:do|for)\b|"
                         r"\bwhat\s+is\s+(?:this|datadesk)\b", re.I)),
)


def about_topic(text, u):
    """A question about DataDesk itself, or None. Requests about actual products keep their own path."""
    if not QUESTION.search(text) or u.targets or (u.extraction or {}).get("search"):
        return None
    if any(k in (u.extraction or {}).get("claims", {}) for k in ("material_id", "reference")):
        return None
    subject = bool(ABOUT_SUBJECT.search(text))
    for topic, pattern in ABOUT_TOPICS:
        # Supplier errors, uncertainty and configuration are process questions whatever the subject.
        if pattern.search(text) and (subject or topic in ("supplier_conflicts", "uncertainty", "configuration",
                                                          "confidentiality", "excel_import", "unavailable", "history", "my_work", "data_issues", "training", "duplicates_check", "gaps", "sources_of_values")):
            return topic
    return None


# ------------------------------------------------------------------------------------------------------------
# Session 23 (D-119): one rule instead of a cascade of label exceptions. Each local label performs one kind of
# step; the objective analysis says what the message actually asks for. When they disagree, the label is
# "contested": it may not decide a step on its own before the model (live), and the offline engine re-labels only
# when the objective reading is unambiguous. This is how DataDesk stops a fragile first-matching rule from
# suppressing what the employee asked for, without adding sentence-specific rules.
COVERS = {
    "search": {"search"}, "closest": {"search"}, "previous_results": {"search"}, "lookup": {"search"},
    "compare": {"search"}, "which_field": {"search"}, "list_extreme": {"search"},
    "create": {"product"}, "update": {"product"}, "correct_pair": {"product"}, "retract": {"product"},
    "choose_reference": {"product"}, "source": {"supplier"}, "supplier_fill": {"supplier", "product"},
    "batch": {"supplier", "product"}, "duplicates": {"duplicates"}, "conventions": {"naming"},
    "fields": {"fields"}, "provenance": {"provenance"}, "missing": {"status"}, "status": {"status"},
    "approval_workflow": {"approval"}, "describe": set(),
}
STATE_WORK = {"search", "supplier", "product"}


def contested(u, analysis):
    """True when the label covers none of the objectives the message carries and at least one of them needs
    state work (a search, supplier rows, the product plan) or the label is a description request."""
    covered = COVERS.get(u.intent)
    wanted = set(analysis.objectives)
    if covered is None or not wanted or covered & wanted:
        return False
    return bool(wanted & STATE_WORK) or u.intent == "describe"


def uncovered(u, analysis):
    """State-work objectives the label's own step would leave undone."""
    return (set(analysis.objectives) & STATE_WORK) - COVERS.get(u.intent, set())


def reconcile(u, analysis, state, text, ctx=None):
    """Mark a contested label; re-label it only when the objective reading is unambiguous (also offline)."""
    from dataclasses import replace
    if not contested(u, analysis):
        return u
    wanted = set(analysis.objectives)
    if u.intent == "describe" and wanted <= {"naming", "fields", "approval"} and "naming" in wanted:
        return replace(u, intent="conventions", reason="naming question (objectives)", contested=True)
    if "product" in wanted and not wanted & {"search", "supplier"} and u.intent in (
            "search", "lookup", "closest", "unclear", "describe") and not state.draft:
        from .intent import _named
        named = [n for n in _named(u.extraction, state) if re.search(r"\d", n) and (len(n) >= 5 or re.search(r"[-_./]", n))]
        if len(named) == 1 and ctx is not None:
            from .engine import _resolve
            found, missing = _resolve(ctx, [{"material_id": named[0]}])
            if found and not missing:
                # Session 24: an unambiguous re-label with a resolved product is DataDesk's certain reading (D24-14).
                return replace(u, intent="create", targets=found[:1], reason="plan from a named product (objectives)",
                               contested=False)
    return replace(u, contested=True)
