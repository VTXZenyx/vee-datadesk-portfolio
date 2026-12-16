"""Local interpretation of conversation turns that shouldn't replace an active product task."""
import re
from dataclasses import replace

from .intent import CREATE

PREFIX_QUESTION = re.compile(
    r"\bwhat\s+does\s+([\w-]{1,16})\s+(?:stand\s+for|mean)\b", re.I)
PROVIDER_QUESTION = re.compile(
    r"(?=.*\b(?:ai|openai|model|wording)\b)(?=.*\b(?:unavailable|offline|failed|working|busy|error|down)\b)", re.I)
NEXT_STEP = re.compile(
    r"\b(?:finish|complete|ready|get\s+through|prepare)\b.{0,65}\b(?:approval|approve|review|submit|handover)\b", re.I)
APPROVAL_WORKFLOW = re.compile(
    r"\b(?:how|what|who|explain)\b.{0,110}\b(?:eligible\s+for\s+release|approval\s+process|"
    r"(?:submi\w*|verif\w*|approv\w*)\b.{0,55}\b(?:review|approv\w*|release))\b", re.I)
WHY_VALUES = re.compile(
    r"\bwhy\b.{0,70}\b(?:choose|chose|pick|picked|use|used|select|selected|suggest|suggested)\b"
    r".{0,55}\b(?:specs?|specifications?|values?|dimensions?|measurements?|numbers?|material|grade)\b", re.I)
SOCIAL = re.compile(
    r"^\s*(?:thanks|thank\s+you|cheers|nice\s+one|ta|great|sweet|awesome)(?:[ ,]+(?:mate|team|heaps))?[ .!?]*$", re.I)
PERSONAL_ERRAND = re.compile(
    r"\b(?:get|bring|order|buy|fetch)\b.{0,35}\b(?:burger|lunch|coffee|pizza|dinner|takeaway|sandwich)\b", re.I)
PAUSE = re.compile(r"\b(?:for\s+(?:a\s+)?(?:sec|second|minute|moment|bit)|hold\s+(?:that|on)|brb|be\s+right\s+back|"
                   r"quick\s+(?:q|question)|unrelated|off\s+topic|by\s+the\s+way|btw)\b", re.I)
RESUME = re.compile(r"\b(?:back\s+to\s+(?:work|it|business|the\s+\w+|what\s+we\s+were\s+(?:doing|looking\s+at)|that|where\s+we\s+were)|"
                    r"where\s+were\s+we|get\s+back\s+to|carry\s+on|pick\s+(?:up|it\s+up)\s+where|resume|"
                    r"what\s+were\s+we\s+(?:doing|looking\s+at))\b|"
                    # Session 17: "anyway" alone (or "anyway, back…") resumes; "what's C3 anyway?" does not.
                    r"^\W*(?:ok(?:ay)?|right|so|alright)?[,\s]*anyway\W*$|\banyway[,.]?\s+(?:back|let'?s|where|carry)\b",
                    re.I)
EXPLICIT_NEW = re.compile(r"\b(?:create|make|start|add|set\s+up|raise)\b.{0,30}\b(?:new|another)\b", re.I)

DISPATCH_FAILURES = {
    "busy": "another request was still running",
    "budget": "the testing allowance couldn't cover the request",
    "usage_review": "the spending ledger needs review",
    "timeout": "the AI didn't respond in time",
    "authentication": "the AI project rejected the credentials",
    "access": "the AI project didn't have access",
    "rate_limit": "the provider asked us to slow down",
    "quota": "the AI provider account or project can't spend any more (its spending limit or credit is used up; "
             "the owner needs to check the provider account)",
    "invalid_response": "the provider response couldn't be read safely",
    "invalid_interpretation": "the AI's interpretation didn't match the options DataDesk offered",
    "too_large": "the request was too large",
    "withheld": "the request would have included private information, so it was not sent",
    "ungrounded": "the AI's answer contained information I couldn't confirm",
    "unavailable": "the AI wasn't available for that request",
}


def override(text, state, understanding):
    """Resolve social and explanatory requests ahead of draft-edit handlers."""
    if understanding.intent in {"restricted", "suitability", "choose_reference"} or \
            understanding.reason == "reference from an earlier list":
        return understanding   # Session 21: a concrete product choice is not a "back to it" resume
    product = state.draft or state.pending_create or state.planned
    claims = understanding.extraction["claims"]
    if RESUME.search(text) and not claims and not understanding.extraction["search"] and (product or state.results) \
            and understanding.reason not in ("narrow the previous results",
                                             "asked for the result list before the current one",
                                             "earlier list named by its family"):
        # "back to it - just the EPDM ones" resumes AND narrows: the search runs on the kept criteria (S18-F05).
        return replace(understanding, intent="resume")
    if understanding.intent == "restart" and PAUSE.search(text):
        # "forget that for a sec": a pause, not an instruction to drop the work (Session 16).
        return replace(understanding, intent="casual")
    if PROVIDER_QUESTION.search(text):
        intent = "availability"
    elif PREFIX_QUESTION.search(text):
        intent = "terminology"
    elif SOCIAL.fullmatch(text):
        intent = "casual"
    elif PERSONAL_ERRAND.search(text) and not understanding.extraction["claims"]:
        intent = "off_topic"
    elif product and NEXT_STEP.search(text):
        intent = "missing"
    elif not claims and APPROVAL_WORKFLOW.search(text):
        intent = "approval_workflow"
    elif product and WHY_VALUES.search(text):
        intent = "provenance"
    elif product and understanding.intent == "help" and re.fullmatch(
            r"\s*(?:hi|hello|hey|kia ora|good morning)[.! ]*", text, re.I):
        intent = "casual"
    else:
        return understanding
    return replace(understanding, intent=intent)


def seeks_new_product(text):
    return bool(CREATE.search(text) and EXPLICIT_NEW.search(text))
