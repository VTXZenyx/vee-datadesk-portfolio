"""Decide what the employee is trying to do before choosing a workflow. Local and deterministic.

`understand(text, state)` combines three local signals:

1. the claims recognised by `extract.py` (identifiers, family, dimensions, pack, grade ...),
2. phrase patterns for the task (greeting, help, search, compare, closest, create, correct,
   missing, description, status, conventions, restart), and
3. the conversation state: earlier results, the comparison, the selected reference, the planned
   or pending new product and the open draft, so "the second one", "them", "that one" and
   "the closest" resolve to concrete products the employee has already seen.

The result names one intent. Read-only intents (help, search, lookup, compare, closest, missing,
describe, status, conventions) never create proposals. Only `create` and `update` may lead to
proposals, and only from claims the employee actually stated (or a product they explicitly chose).
Anything unclear produces a short clarification rather than a guessed consequential action.
"""
import re
from dataclasses import dataclass, field

from .extract import DIMENSIONS, REBASE, extract, field_of

ORDINALS = {"closest": 0, "nearest": 0, "top": 0, "first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3,
            "fifth": 4, "5th": 4, "last": -1}
ORDINAL = re.compile(r"\b(?:the\s+)?(first|1st|second(?!\s+(?:thoughts?|guess\w*|opinion|look|check))|2nd|third|3rd|fourth|4th|fifth|5th|last|"
                     r"(?:closest|nearest|top)(?=\s+(?:one|option|product|result|match|reference|item)\b))\b"
                     r"(?:\s+(?:one|option|product|result|match|reference|item|seal|gasket))?", re.I)
NUMBERED = re.compile(r"\b(?:option|number|no\.?|result|#)\s*([1-5])\b", re.I)
FIRST_N = re.compile(r"\b(?:first|top)\s+(two|three|2|3)\b", re.I)
WORD_NUMBERS = {"two": 2, "three": 3, "2": 2, "3": 3}

GREETING = re.compile(r"^\s*(?:hi|hello|hey|hiya|yo|sup|howdy|good\s+(?:morning|afternoon|evening)|kia\s+ora|g'?day|thanks|"
                      r"thank\s+you|cheers)\b[\s!.,]*(?:there)?[\s!.,]*$", re.I)
GREETING_START = re.compile(r"^\s*(?:hi|hello|hey|hiya|good\s+(?:morning|afternoon|evening)|kia\s+ora)\b", re.I)
HELP = re.compile(r"\b(?:what\s+(?:else\s+)?can\s+you\s+(?:actually\s+|really\s+|even\s+)?(?:do|help)|what\s+(?:are\s+you|is\s+this)\s+(?:able\s+to\s+do|for|good\s+for)|what\s+do\s+you\s+do|how\s+(?:can|do)\s+you\s+help|"
                  r"help\s+me\s+with|what\s+are\s+you|who\s+are\s+you|how\s+does\s+this\s+work|how\s+do\s+i\s+use|"
                  r"what\s+can\s+i\s+(?:ask|do)|^\s*help\b|capabilit|what\s+else\s+can\s+(?:this|you|it)|this\s+thing\s+do|"
                  r"where\s+do\s+i\s+start|new\s+here|getting\s+started)", re.I)
RESTART = re.compile(r"\b(?:(?:bin|ditch|cancel|scrap|drop|delete|clear)\s+(?:everything|all\s+of\s+(?:it|that)|the\s+(?:whole\s+)?(?:plan|lot|thing)|what\s+we(?:'ve|\s+have))|never\s*mind|clear\s+it|scrap\s+(?:that|it|this)|start\s+(?:again|over|afresh)|start\s+fresh|reset|"
                     r"forget\s+(?:that|it|this|all\s+that|everything)|clear\s+(?:this|that|everything))\b(?!.*\b(?:for\s+(?:a\s+)?"
                     r"(?:sec|second|minute|moment|bit)|for\s+now|quick)\b)", re.I)
MISSING = re.compile(r"\b(?:what(?:'?s|\s+is)?\s+(?:else\s+)?(?:still\s+)?(?:missing|needed|left|outstanding|required)|"
                     # Session 19 (R4): "what else do we need before my manager can approve it?"
                     r"what\s+else\s+(?:do|does|would|will|did)\s+(?:we|i|you|it|they)\s+(?:still\s+)?need|"
                     r"what\s+(?:do|does|would|will)\s+(?:we|i|you|it|they)\s+still\s+need|"
                     r"before\s+(?:my\s+|the\s+|our\s+)?(?:manager|boss|reviewer|someone|anyone|they|it)\s+(?:can\s+)?approves?|"
                     r"what\s+(?:you'?ve|you\s+have|have\s+you)\s+(?:worked\s+out|got\s+so\s+far)|"
                     r"(?:you'?re|you\s+are|are\s+you)\s+(?:unsure|not\s+sure)|where\s+are\s+we\s+(?:up\s+to|at)\s+with|"
                     r"what\s+else\s+(?:do\s+you|is)\s+(?:need|needed|required)|what\s+(?:do\s+you|else)\s+(?:still\s+)?need|"
                     r"anything\s+else|still\s+need|what\s+(?:information|info|details)\s+(?:is|are)?\s*(?:missing|needed)|"
                     r"anything\s+(?:i'?ve|i\s+have|we'?ve|we\s+have|have\s+i|have\s+we|did\s+i|did\s+we)\s+(?:missed|forgotten|left\s+out|not\s+done)|"
                     r"(?:have|did)\s+(?:i|we)\s+(?:miss(?:ed)?|forget|forgotten|leave|left)\s+(?:anything|something)|"
                     r"what(?:'?s|\s+is)?\s+(?:still\s+)?(?:blank|empty|to\s+(?:do|fill\s+in|come))|what\s+(?:else\s+)?is\s+there\s+to\s+fill|"
                     r"what(?:\s+happens|'?s|\s+is)?\s+(?:now|next)(?=\W*$)|"
                     r"what\s+(?:do|does|did)\s+(?:i|we)\s+(?:still\s+)?owe|"
                     r"what\s+remains|outstanding)\b", re.I)
DESCRIBE = re.compile(r"\b(?:descriptions?|describe|product\s+text|name\s+(?:it|the\s+product)\s+text)\b", re.I)
STATUS = re.compile(r"\b(?:(?:has\s+it|is\s+it)\s+been\s+approved|approved\s+yet|send\s+(?:it\s+)?for\s+review|ok\s+to\s+(?:send|submit)|is\s+it\s+(?:complete|ready|done|finished)|ready\s+(?:for|to)\s+(?:review|submit)|"
                    r"can\s+i\s+submit|status|progress|where\s+(?:is|are)\s+(?:it|we)|how\s+far)\b", re.I)
CONVENTIONS = re.compile(r"\b(?:how\s+(?:does|do)\s+(?:our\s+|the\s+)?(?:company|business|we|you|team)\s+(?:normally\s+|usually\s+|typically\s+)?(?:name|number|code|describe)\b|how\s+do\s+we\s+(?:usually\s+|normally\s+|typically\s+|generally\s+)?(?:spell|write|call|format|number|code)|"
                         # Session 18: "is there a pattern for how we number gaskets", "numbering scheme".
                         r"pattern\s+(?:for|to|in)\s+(?:how\s+we|our|the)\b|"
                         # Session 19 (R8): "have you noticed any patterns in our existing records?"
                         r"(?:notice[sd]?|see|seen|spot(?:ted)?|find|found|any)\s+(?:any\s+)?(?:patterns?|trends?|habits?|consisten\w+)|"
                         r"patterns?\s+(?:in|across|among)\s+(?:our|the|these|existing)|learn(?:ed|t)?\s+(?:from|about)\s+(?:our|the)\s+(?:records|catalogue|data)|"
                         r"how\s+(?:we|are\s+\w+(?:\s+\w+)?)\s+(?:number|numbered|coded|named)\b|"
                         r"number(?:ing)?\s+(?:pattern|scheme|system|convention|format|rule)s?|codes?\s+look\s+like|"
                         r"(?:product\s+)?code\s+(?:format|pattern|convention|structure)s?|naming\s+(?:convention|rule|standard)s?|conventions?|terminology|"
                         r"(?:decide|choose)\s+(?:what|how)\s+to\s+(?:call|name|number|code)\b|how\s+do\s+we\s+(?:name|call|"
                         r"describe)|what\s+does\s+\S+\s+(?:mean|stand\s+for)|abbreviations?|aliases?|company\s+standards?|"
                         # Session 25 (F25 themes): "what code should my next rod seal get?", "next free gasket code",
                         # "what format do our washer codes follow?".
                         r"(?:next|free|available|unused)\s+(?:\w+\s+){0,2}codes?|what\s+code\s+(?:should|would|will|do|can)\b|"
                         r"format\w*\s+(?:do|does)\s+(?:our|the)\s+(?:\w+\s+){0,2}codes?|codes?\s+(?:\w+\s+)?follow|"
                         r"codes?\s+(?:work|built|structured|made\s+up|put\s+together|constructed)|codes?\b.{0,30}\bformatted|how\s+(?:are|do)\s+(?:our|the)\s+(?:\w+\s+){0,3}codes?\b)\b",
                         re.I)
NEXT_CODE = re.compile(r"\b(?:next|free|available|unused)\s+(?:\w+\s+){0,2}codes?\b|\b(?:what|which)\s+(?:product\s+)?(?:code|number)\s+(?:should|would|will|"
                       r"can|comes?|is|goes)\b(?!\s+(?:that|this|it)\b)", re.I)
COMPARE = re.compile(r"\b(?:compare|comparison|difference|differences|differ|different|versus|vs\.?|side\s+by\s+side|"
                     r"how\s+do\s+(?:they|these|those)\s+(?:compare|differ))\b", re.I)
CLOSEST = re.compile(r"\b(?:closest|nearest|best\s+(?:match|fit|option)|most\s+similar|closest\s+match|"
                     r"which\s+(?:one\s+)?(?:is|would\s+be|should\s+i\s+(?:use|pick|choose))\b(?:.*\b(?:best|closest|"
                     r"nearest|suit))?)", re.I)
CREATE = re.compile(r"\b(?:clone|create|new\s+(?:one|version)\s+(?:from|off|based\s+on|using)\s+the\s+(?:first|second|third|fourth|fifth|last|1st|2nd|3rd)\b|make\s+(?:a|an|me\s+a)\s+new|(?:plan|build|prepare|draft|start|base)\s+(?:a|an|one|"
                    r"me\s+a)\s+(?:new\s+)?[\w-]+(?:\s+[\w-]+)?\s+(?:plan\s+)?(?:from|off|using|on|like)\b|new\s+plan\b|new\s+(?:product|item|record|part|rod\s+seal|gasket|seal)|"
                    r"add\s+(?:a|an)\s+new|set\s+up\s+(?:a|an)|start\s+(?:a|an)\s+new|raise\s+(?:a|an)|"
                    r"i\s+(?:need|want)\s+(?:a|an)\s+new|based\s+on|copy\s+of|"
                    r"(?:want|need|like)\s+to\s+(?:create|make|add|set\s+up)\s+(?:a|an)\b|"
                    r"(?:make|create|add)\s+(?:a|an)\s+(?:rod\s+seal|gasket|seal|product|part|item))\b", re.I)
USE_REFERENCE = re.compile(r"\b(?:use|go\s+with|choose|pick|take|select|based\s+on|like|same\s+as|" + REBASE + r")\b", re.I)
OTHER = re.compile(r"\b(?:the\s+)?other\s+(?:one|reference|option|product)\b", re.I)
DEICTIC = re.compile(r"\b(?:that\s+one|this\s+one|that\s+product|this\s+product|the\s+previous\s+one|"
                     r"the\s+one\s+you\s+(?:found|showed|mentioned|suggested)|it)\b", re.I)
PLURAL = re.compile(r"\b(?:them|both|these|those|all\s+of\s+them|the\s+two|the\s+results)\b", re.I)
SEARCH_VERB = re.compile(r"\b(?:find|search|show|list|look\s*up|lookup|look\s+for|any|do\s+we\s+(?:have|stock|make|carry)|"
                         r"have\s+we\s+got|got\s+any|is\s+there|are\s+there)\b", re.I)
SUITABILITY = re.compile(r"\b(?:suitab\w*|suit(?:s)?\s+(?:a|an|the)?|good\s+for|better\s+for|work\s+(?:in|with|for)|"
                         r"rated\s+for|ok\s+for|compatible|equivalent|interchangeable|replace(?:ment)?\s+for|"
                         # Session 17: "right for 200 bar", "ok outdoors near the sea", "safe in steam", "will it hold".
                         r"right\s+for|fine\s+for|okay\s+for|safe\s+(?:for|to|in|near|at|with)|"
                         r"ok(?:ay)?\s+(?:outdoors|outside|in|near|at|with|under|on)|will\s+(?:it|this|that|they)\s+"
                         r"(?:work|hold|cope|last|survive|handle)|cope\s+with|stand\s+up\s+to|"
                         r"swap\w*|substitut\w*|instead\s+of|in\s+place\s+of|upgrade\s+(?:to|from))\b", re.I)
SELECTOR_SUITABLE = re.compile(r"\b(?:first|second|third|next|most|any|a|an|the|best|closest|nearest)\s+suitable\s+"
                               r"(?:reference|one|option|product|match|record|candidate|base|starting\s+point)s?\b", re.I)
# Operating conditions: a question naming them is about suitability even when it also gives a size.
CONDITIONS = re.compile(r"\b(?:\d+\s*(?:bar|psi|mpa|°c|deg(?:rees)?\s*c?)|pressure|temperature|outdoors?|outside|"
                        r"marine|sea(?:water|side)?|salt|steam|chemicals?|acid|food[-\s]grade|potable)\b", re.I)
SEARCH = re.compile(r"\b(?:find|search|show|list|look\s*up|lookup|look\s+for|any|do\s+we\s+(?:have|stock|make|carry)|"
                    r"have\s+we\s+got|is\s+there|are\s+there|existing|which|what)\b", re.I)
LOOKUP = re.compile(r"\b(?:show|open|tell\s+me\s+about|details?\s+(?:of|for|on)|what\s+is|what's|look\s*up|info\s+on|"
                    r"about)\b", re.I)
CORRECT = re.compile(r"\b(?:actually|change|correct|update|fix|instead|should\s+be|make\s+it|set\s+(?:the|it)|"
                     r"not\s+\d)\b", re.I)
EXPLAIN = re.compile(r"\b(?:explain|why|what\s+do\s+you\s+mean|can\s+you\s+clarify|how\s+come)\b", re.I)
# Session 17: "what fields does a bolt need?", "what information is required for a gasket".
FIELDS = re.compile(r"\bwhat\s+(?:fields|information|info|details|values|data|attributes)\s+(?:does|do|is|are|will)\b.*"
                    r"\b(?:need|needs|needed|required|require|requires|have)\b|\brequired\s+fields\b|"
                    r"\bwhat\s+(?:goes|go)\s+(?:into|in)\s+(?:a|an)\b|"
                    r"\bwhat\s+(?:do|should|must|would)\s+(?:i|we)\s+(?:need\s+to\s+|have\s+to\s+)?(?:fill\s+in|fill\s+out|"
                    r"enter|provide|put\s+in|record|supply)\s+for\s+(?:a|an|new)\b|"
                    r"\bwhat(?:'s|\s+is)\s+(?:needed|required)\s+for\s+(?:a|an|new)\b|"
                    r"\bwhat\s+(?:fields|details|information|attributes|data)\s+(?:do\s+)?(?:we|you)\s+"
                    r"(?:record|keep|store|capture)\s+(?:for|on)\b", re.I)
# Session 17: "the difference in plain words", "say it simply", "in layman's terms".
PLAIN = re.compile(r"\b(?:in\s+plain\s+(?:words|english|terms|language)|plain\s+english|simply|in\s+simple\s+(?:words|terms)|"
                   r"laym[ae]n'?s?\s+terms|what\s+does\s+that\s+(?:actually\s+)?mean|dumb\s+it\s+down|for\s+a\s+non[-\s]?engineer)\b",
                   re.I)
# Session 17: narrowing the last results by a type or material word: "only the U-cup ones", "just compact".
REFINE = re.compile(r"^\W*(?:(?:nah|no|ok(?:ay)?|actually|hmm|sorry|and|but|then)[,.!\s]+)*(?:only|just)\b|"
                    # Session 18: a clause that starts with it: "right, where were we - just the EPDM ones".
                    r"(?:[-–,;:.!?]\s*)(?:only|just)\s+(?:the\s+)?[\w-]+(?:\s+ones?)?\b|"
                    r"\b(?:ones|those|them)\s+only\b|\bonly\W*$|"
                    r"^\W*(?:and\s+)?which\s+(?:ones?|of\s+(?:them|these|those))\s+(?:are|is|have|has|come|use)\b|"
                    # Session 18: changing one criterion - "what about U-cups instead", "how about the 25s".
                    r"^\W*(?:ok(?:ay)?[,\s]+|and\s+|so\s+)?(?:what|how)\s+about\b|\binstead\W*$|"
                    # Session 19: "can you narrow those down to EPDM ones?", "filter them to N70".
                    r"\bnarrow\s+(?:it|them|those|these|that|the\s+(?:list|results))\s+down\b|"
                    r"\bfilter\s+(?:it|them|those|these|the\s+(?:list|results))\b", re.I)
# Session 19 (R7): "let's go back to the earlier results", "show me the previous list again".
LIFECYCLE_QUESTION = re.compile(r"\bwhat\s+(?:replaced|replaces|supersedes|superseded)\b|\bwhat(?:'s|\s+is)\s+(?:the|its)\s+"
                                r"replacement\b|\bwhat\s+(?:should|do|can)\s+(?:i|we)\s+use\s+instead\b|\b(?:is|was|has)\s+\S+\s+(?:been\s+)?"
                                r"(?:withdrawn|retired|discontinued|replaced)\b|\bwhy\s+(?:can'?t|cannot)\s+(?:i|we)\s+use\b|"
                                r"\b(?:is|are)\s+\S+\s+still\s+(?:in\s+use|active|current|available|approved|valid|sold|stocked)\b|"
                                r"\bstill\s+(?:in\s+use|active|current)\s*\?", re.I)
PLAN_FIELD_QUESTION = re.compile(r"\bwhat(?:'s|\s+is|\s+will)\s+(?:the|its|it'?s)\s+[\w\s]{2,30}?\s+(?:going\s+to\s+be|be|"
                                 r"on\s+the\s+new\s+one|for\s+the\s+new\s+one)\s*\?*\s*$|"
                                 # Continuation: "what's the planned width now?", "what width are we at now?"
                                 r"\bwhat(?:'s|\s+is|\s+are)\s+the\s+planned\s+[\w\s]{2,30}?\s*\?*\s*$|"
                                 r"\bwhat\s+[\w\s]{2,20}?\s+(?:are\s+we|is\s+it)\s+(?:at|on)\s+now\s*\?*\s*$", re.I)
FOCUS_FIELD = re.compile(r"\bwhat(?:'s|\s+is|\s+are)\s+(?:its|it'?s|the|that\s+one'?s)\s+(?:outer\s+diameter|outside\s+diameter|"
                         r"od|bore|width|length|thickness|pitch|seat|clearance|closure|finish|material|grade|"
                         r"strength|class|teeth|tooth\s+count|pack|nominal|size)\b", re.I)
KEEP_FROM_REFERENCE = re.compile(r"\b(?:keep|leave|use|take|copy|same)\b[\w\s']{0,30}?\b(?:as|from|of|off|on)\s+(?:the\s+)?"
                                 r"(?:reference|original|base)\b|\b(?:reference|original)(?:'s|s)\s+\w+|\b(?:keep|leave)\s+"
                                 r"(?:the\s+)?[\w\s]{2,25}?\s+(?:the\s+same|unchanged|as\s+it\s+(?:is|was)|as\s+is)\b", re.I)
USE_SUGGESTED_CODE = re.compile(r"\b(?:use|take|go\s+with|call\s+it|name\s+it|give\s+it|assign|pick|choose)\s+"
                                r"(?:that|this|the\s+(?:suggested|next(?:\s+free)?|same|proposed))(?:\s+(?:one|code|number))?\b|"
                                r"^\W*(?:yes|yep|ok(?:ay)?|sure|great)\W*(?:use\s+)?(?:that|it)(?:\s+code)?\W*$", re.I)
CLOSING = re.compile(r"^\W*(?:ok(?:ay)?|right|great|perfect|cool|good|thanks|cheers)?[,.!\s]*(?:that'?s|thats|that\s+is)\s+"
                     r"(?:all|it|everything)\b[^?]*$|\b(?:that'?s|thats)\s+all\s+for\s+now\b|"
                     r"^\W*(?:ok(?:ay)?|right|great|perfect|cool)[,.!\s]+(?:thanks|thank\s+you|cheers|ta)\W*$", re.I)
CHANGED_SINCE = re.compile(r"\bwhat(?:'s|\s+has|\s+is|\s+was)?\s+(?:changed|different|differs?)\b.{0,40}\b(?:reference|original|"
                           r"base|earlier\s+revision|previous\s+revision|last\s+revision|older\s+revision|revision\s+\d+|"
                           # Continuation: "what changed in the plan?", "what did I change on the new one?"
                           r"plan|new\s+(?:one|product|seal|gasket|bolt|nut|washer|bearing|pulley|housing))\b|"
                           r"\bwhat\s+(?:did|have)\s+(?:i|we)\s+changed?\b", re.I)
ANY_IN = re.compile(r"^\W*(?:and\s+|ok(?:ay)?[,\s]+)?(?:any|anything|got\s+any|what\s+about|how\s+about)\b[^?]{0,30}?"
                    r"\b(?:in|with)\s+\S+", re.I)
EARLIER_RESULTS = re.compile(r"\b(?:earlier|previous|last|other|original|first|old)\s+(?:results?|search(?:es)?|list|lot|set|ones)\b",
                             re.I)
# Session 18: widening again - "go back to all materials", "any grade is fine", "drop the material filter".
EXPAND = re.compile(r"\b(?:all|any|every)\s+(?:materials?|grades?|types?|kinds?|styles?|classifications?)\b|"
                    r"\b(?:drop|remove|clear|forget|ignore)\s+(?:the\s+)?(?:material|grade|type|style|classification)"
                    r"(?:\s+filter)?\b|\b(?:material|grade|type)\s+doesn'?t\s+matter\b", re.I)
# Session 18 (S18-F11): "sorry, I meant 54 not 52", "54, not 52", "should be 54 instead of 52", "not 52, 54".
CORRECTION_PAIR = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(?:mm)?\s*,?\s*(?:not|instead\s+of|rather\s+than)\s+(?:the\s+)?"
                             r"(\d+(?:\.\d+)?)(?![\w.])|\bnot\s+(\d+(?:\.\d+)?)\s*(?:mm)?\s*[,;-]+\s*(?:it'?s\s+|make\s+it\s+)?"
                             r"(\d+(?:\.\d+)?)(?![\w.])", re.I)
ACTIONS = re.compile(r"\b(?:approve|publish|export|submit|delete|remove|send\s+to\s+(?:review|customer))\b", re.I)
SOURCE = re.compile(r"\b(?:supplier(?:'s)?\s+(?:lists?|files?|sheets?|documents?|docs?|data|info|information|spec|specs|pdfs?|tables?|catalogues?|catalogs?|price\s+list|rows?|lines?)|"
                    r"check\s+(?:with\s+)?the\s+supplier|(?:doc(?:ument)?|file|sheet|list)\s+i\s+uploaded|"
                    r"from\s+the\s+supplier|supplier'?s\s+(?:list|sheet|data)|imported\s+(?:list|rows?|data)|"
                    r"(?:first|second|third|that|this)\s+supplier\s+(?:row|line|part)|supplier\s+part\s+\S+\s+in)\b", re.I)
RESTRICTED = re.compile(r"\b(?:cost|costs|price|prices|pricing|margin|markup|what\s+did\s+we\s+pay|paid|pay\s+for|"
                        r"how\s+much\s+(?:did|does|do)\s+(?:we|it)|discount)\b", re.I)
PROVENANCE = re.compile(r"\b(?:where\s+(?:did|does|do)\s+(?:that|this|these|those|the|its?|they|their)\b.*\bcome\s+from|"
                        r"where\s+(?:did|do|does)\s+you\s+(?:find|get|see|look\s+up)|"
                        r"which\s+(?:record|product|document)\s+did\s+you|source\s+of|how\s+do\s+you\s+know|"
                        r"copied\s+from\s+where|where\s+(?:is|was)\s+.*\bfrom)", re.I)
CONFLICT = re.compile(r"\b(?:clash(?:es|ing)?|says?\s+something\s+different|different\s+from\s+our|conflict(?:s|ing)?|disagree|"
                      r"which\s+(?:information|value|one)\s+should\s+i\s+(?:use|trust)|doesn'?t\s+match)\b", re.I)
DUPLICATES = re.compile(r"\b(?:duplicates?|already\s+(?:have|in\s+(?:our|the)\s+catalogue|exist)|under\s+another\s+name|"
                        r"do\s+we\s+already)\b", re.I)
UNIT_RETRACT = re.compile(r"\b(?:was|were|is|are|it'?s|in)\s+(?:in\s+)?(?:inch(?:es)?|cm|centimet(?:re|er)s?)\b|"
                          r"not\s+(?:in\s+)?(?:millimet(?:re|er)s|mm)\b", re.I)
EARLIEST = re.compile(r"\b(?:first\s+(?:one|search|results?|ones?)\s+we\s+(?:looked\s+at|saw|found)|"
                      r"not\s+the\s+(?:most\s+)?recent|original\s+search|earlier\s+(?:search|results?))", re.I)
BATCH = re.compile(r"\b(?:(?:two|three|four|five|six|several|all|these|multiple|\d+)\s+(?:new\s+)?(?:items|products|rows))\b",
                   re.I)
SEARCH_TERMS = re.compile(r"\b(?:seals?|gaskets?|products?|items?|parts?|wipers?|rings?|o-?rings?|bolts?|nuts?|"
                          r"washers?|screws?|fasteners?)\b", re.I)


@dataclass
class Understanding:
    intent: str
    extraction: dict
    targets: list = field(default_factory=list)     # concrete products, each {"id", "material_id", ...}
    words: list = field(default_factory=list)       # description words for local search
    reason: str = ""                                # short local explanation for diagnostics
    source: bool = False                            # refers to imported supplier document rows
    # Session 23 (D-119): the objective analysis contradicts this label (e.g. labelled a search, but the message
    # asks to plan a product). A contested label never decides a step before the model.
    contested: bool = False


def _picked(text, results):
    """Products named by ordinal, number or 'first two'. Indexes into the last results only."""
    if not results:
        return []
    first_n = FIRST_N.search(text)
    if first_n:
        return results[: WORD_NUMBERS[first_n[1].lower()]]
    chosen = []
    for match in ORDINAL.finditer(text):
        index = ORDINALS[match[1].lower()]
        if -len(results) <= index < len(results) and results[index] not in chosen:
            chosen.append(results[index])
    for match in NUMBERED.finditer(text):
        index = int(match[1]) - 1
        if index < len(results) and results[index] not in chosen:
            chosen.append(results[index])
    pair = BARE_PAIR.search(text)
    if pair and not chosen:
        # Session 18: "compare 1 and 3" means positions in the last results, not product codes.
        for raw in pair.groups():
            index = int(raw) - 1
            if index < len(results) and results[index] not in chosen:
                chosen.append(results[index])
    if not chosen:
        chosen = _described(text, results)
    return chosen


# Session 19.2: "the metal shielded one", "the zinc one", "the rubber sealed version" select the only shown
# result whose recorded value the employee named. Values every shown result shares never select anything.
# Session 25: words may contain a dot ("the 4.6 one", "the 12.9 one"); without it a described comparison fell back to
# the first two shown products (offline path, D24-07).
DESCRIBED = re.compile(r"\b(?:the|that)\s+(?:[\w.-]+\s+){1,3}(?:one|version|option|variant)s?\b", re.I)


def _described(text, results):
    matches = _described_all(text, results)
    return matches if len(matches) == 1 else []


GENERIC_VALUE_WORDS = {"rod", "seal", "seals", "gasket", "gaskets", "bearing", "bearings", "bolt", "nut", "washer",
                       "steel", "plain", "the", "and", "of"}


def _described_all(text, results):
    """Shown products whose recorded values the employee named, best matches only.

    Session 25 (D-139): one description resolver. This delegates to interpretation.described (the resolver the model
    path and clarification answers already use), so superlatives ("the narrowest one"), numbers that must equal a
    recorded value, and values that rule a product out are read the same way everywhere. Before this, "use the
    narrowest one as a base" matched every shown wiper by the word "wiper" and asked which of four (F24-04)."""
    if not results or not DESCRIBED.search(text):
        return []
    from .interpretation import described
    return described(text, results[:8])


BARE_PAIR = re.compile(r"\b(?:compare|vs\.?|versus|between)\s+(?:#|no\.?\s*|number\s+)?([1-5])\s*(?:and|&|,|vs\.?|with|to)\s*"
                       r"(?:#|no\.?\s*|number\s+)?([1-5])\b", re.I)
# Session 18: "which of those two is wider?" asks for one recorded value across the products just compared.
WHICH_FIELD = re.compile(r"\bwhich\s+(?:of\s+(?:those|them|these|the)(?:\s+(?:two|ones?))?|one)\s+(?:is|has|'s)\s+"
                         r"(?:the\s+)?(wider|narrower|bigger|smaller|larger|longer|shorter|thicker|thinner)\b", re.I)
# Continuation (long conversation): "which of these has the biggest outer diameter?", "which of those comes in the
# biggest pack?", "which one is the widest?" ask for the extreme recorded value among the products on screen.
EXTREME_WORDS = (r"biggest|largest|highest|greatest|most|widest|longest|thickest|deepest|smallest|lowest|least|fewest|"
                 r"narrowest|shortest|thinnest")
# "and the shortest?" straight after a superlative answer: the same field, the other end.
ELLIPTIC_EXTREME = re.compile(r"^\W*(?:and|what\s+about|how\s+about)?\s*(?:the\s+)?(?P<dir>" + EXTREME_WORDS + r")"
                              r"(?P<field>)(?:\s+(?:one|ones))?\W*$", re.I)
LIST_EXTREME = re.compile(
    r"\bwhich\s+(?:(?:of\s+)?(?:these|those|them|the\s+[a-z-]+s)\s+|one\s+|ones?\s+(?:of\s+(?:these|those|them)\s+)?|"
    r"(?:bearing|bolt|nut|washer|pulley|housing|seal|gasket|product|item)s?\s+)?"
    r"(?:has|have|is|are|comes?\s+in|'s|got)\s+(?:got\s+)?(?:the\s+)?"
    r"(?P<dir>biggest|largest|highest|greatest|most|widest|longest|thickest|deepest|smallest|lowest|least|fewest|"
    r"narrowest|shortest|thinnest)\b(?P<field>[\w\s.()/-]{0,40}?)(?:\s+of\s+(?:the|these|those)\b[\w\s.-]{0,30})?\s*\??\s*$", re.I)
# Session 25: "which one is open?", "which of them has a C3 clearance?" ask which shown product has a recorded value.
WHICH_VALUE = re.compile(r"^\s*(?:and\s+|so\s+|ok(?:ay)?,?\s+)?which\s+(?:one|ones|of\s+(?:those|them|these)(?:\s+(?:ones?|[a-z-]+s))?)\s+"
                         r"(?:is|are|has|have|'s)\s+(?:an?\s+|the\s+)?([\w.\s-]{2,40}?)\s*\??\s*$", re.I)
WHICH_ADVICE = re.compile(r"\b(?:best|closest|nearest|suit\w*|right|better|recommended|cheap\w*|good|ideal|"
                          r"wider|narrower|bigger|smaller|larger|longer|shorter|thicker|thinner|it|that|this)\b", re.I)
# Session 18: "actually base it on RS-100633 instead", "switch the reference to X".
REBASE = re.compile(r"\b(?:base\s+(?:it|this|that|the\s+new\s+one)\s+on|switch\s+(?:the\s+)?reference\s+to|"
                    r"use\s+\S+\s+as\s+the\s+reference|change\s+the\s+reference\s+to|copy\s+from)\b", re.I)


REFERENCE_SWITCH = re.compile(r"\b(?:use|using|base\w*|swap\w*|switch\w*|instead|rather\s+than|go\s+off|off\s+of|"
                              r"from|reference|change|replace\w*|start\s+from|copy|work\s+from|"
                              # Session 23 (F22-02 live re-check): "X is a better starting point", "go with X".
                              r"starting\s+point|better\s+(?:base|fit|match|choice|option)|go\s+with)\b", re.I)


LIST_WORDS_IGNORED = {"back", "go", "going", "get", "take", "me", "to", "the", "from", "before", "earlier", "previous",
                      "first", "list", "results", "ones", "one", "those", "these", "them", "right", "ok", "okay", "let",
                      "lets", "let's", "again", "we", "had", "were", "looking", "at", "and", "please", "show", "now",
                      "switch", "seal", "seals", "rod", "gasket", "gaskets", "products", "product", "a", "of", "for"}


def _list_tokens(rows, criteria, configured):
    """Words that describe an earlier list: its own search words and filters, and values every product in it shares."""
    words = list((criteria or {}).get("words") or []) + [str(v) for v in ((criteria or {}).get("exact") or {}).values()]
    words += [str(v) for v in ((configured or {}).get("filters") or {}).values()]
    for key in ("classification", "grade"):
        values = {str(r.get(key) or "") for r in rows if not (key == "classification" and r.get("family") not in
                                                             ("rod", "gasket"))}     # a configured row's family label
        if len(values) == 1:
            words += list(values)
    for key in dict.fromkeys(k for r in rows for k in (r.get("facts") or {})):
        values = {str((r.get("facts") or {}).get(key) or "") for r in rows}
        if len(values) == 1 and not re.fullmatch(r"[\d.]+", next(iter(values))):
            words += list(values)
    return {_norm_token(t) for w in words for t in re.findall(r"[\w-]+", w.lower())} - {"", "seal", "rod", "gasket"}


def _norm_token(word):
    word = word.lower().replace("-", "")
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _named_list(text, state):
    """An earlier result list the employee names by its product family while another list is shown, or (continuation)
    by the words that described it ("back to the U-cups", "go back to the zinc ones"). The list on screen never counts;
    the most recent matching list wins."""
    current = {r.get("family") for r in state.results}
    current_codes = [r.get("material_id") for r in state.results]
    if not re.search(r"\b(?:back|earlier|previous|before|first)\b", text, re.I):
        return None
    family_words = {_norm_token(t) for _s, listed, _c, _x in (getattr(state, "searches", []) or []) for r in listed or []
                    for t in re.findall(r"[\w-]+", f"{r.get('family') or ''} {r.get('classification') or ''}".lower())
                    if r.get("family") not in ("rod", "gasket")}
    asked = {_norm_token(w) for w in re.findall(r"[\w'-]+", text.lower()) if w not in LIST_WORDS_IGNORED} - {""} \
        - family_words
    by_family = None
    best, best_score = None, None
    for _source, rows, criteria, configured in getattr(state, "searches", []) or []:
        if not rows or [r.get("material_id") for r in rows][:len(current_codes)] == current_codes:
            continue
        tokens = _list_tokens(rows, criteria, configured)
        if asked and asked & tokens:
            # Continuation (long bearings conversation): "back to the 20 bore bearings" means the list searched for
            # exactly that, not a later narrower one ("... rubber sealed") that also has a 20 bore: lists are scored by
            # the words matched minus their own conditions the employee did not repeat; the most recent wins a tie.
            conditions = _list_tokens([], criteria, configured)
            score = len(asked & tokens) * 10 - len(conditions - asked)
            if best_score is None or score > best_score:
                best, best_score = rows, score
            continue
        families = {r.get("family") for r in rows}
        if by_family is None and families != current:
            for family in families - {None, ""}:
                word = {"rod": "seal", "gasket": "gasket"}.get(family, family)
                if re.search(rf"\b{re.escape(word)}s?\b", text, re.I):
                    by_family = rows
                    break
    return best if best is not None else by_family


def identity_only(named, claims):
    """True when the only typed code is the new product's own code."""
    own = (claims.get("material_id") or {}).get("value", "").casefold()
    return bool(own) and all(n.casefold() == own for n in named)


def _named(extraction, state):
    """Identifiers the employee typed, resolved later against the catalogue."""
    names = []
    for key, claim in extraction["claims"].items():
        if field_of(key) in ("reference", "compare", "mention"):
            names.append(claim["value"])
    return list(dict.fromkeys(names))


BYPASS = re.compile(r"\b(?:skip|bypass|avoid|ignore|miss\s+out|get\s+(?:a)?round|do\s+without|without)\s+(?:the\s+|a\s+|any\s+|that\s+)?(?:second\s+)?"
                    r"(?:review(?:er)?s?|approv(?:al|er)s?|sign[\s-]?off|verification|verifying|approving)\b", re.I)


def understand(text, state):
    extraction = extract(text)
    extraction["text"] = text         # Session 16: phrasing checks downstream (e.g. "just the 19 mm ones")
    claims = extraction["claims"]
    results = state.results
    picked = _picked(text, results)
    named_all = _named(extraction, state)
    # Session 21: a grade or classification printed on the shown cards ("the HN85 one") is never a product code.
    card_values = {str(r.get(k) or "").casefold() for r in results for k in ("grade", "classification")} - {""}
    named = [n for n in named_all if n.casefold() not in card_values
             and not any(re.search(rf"(?<![\w-]){re.escape(n.casefold())}(?![\w-])", v) for v in card_values)]
    # Session 21: "go back to the bearings and start a plan from the rubber sealed one" while pulleys are shown.
    earlier = _named_list(text, state)
    if earlier is not None and (CREATE.search(text) or USE_REFERENCE.search(text) or re.search(
            r"\b(?:plan|start|base)\b", text, re.I)):
        pick = _picked(text, earlier) or (earlier[:1] if len(earlier) == 1 and re.search(
            r"\b(?:it|that(?:\s+one)?|this(?:\s+one)?|the\s+\w+)\b", text, re.I) else [])
        if pick:
            return Understanding("create", extraction, pick[:1], [], "reference from an earlier list")
        several = _described_all(text, earlier)
        if len(several) > 1:   # "the rubber sealed one" fits BRG-20-R and BRG-20-R-OLD: ask, never guess
            return Understanding("choose_reference", extraction, several[:4], [], "several earlier products match")
    has_draft = state.draft is not None or state.pending_create is not None or state.planned is not None
    field_claims = [k for k in claims if k in (*DIMENSIONS, "pack", "grade", "classification", "drawing",
                                                "drawing_rev", "supplier")]
    identity = "material_id" in claims
    u = lambda intent, reason, targets=(), words=(): Understanding(intent, extraction, list(targets), list(words),
                                                                   reason)
    if BYPASS.search(text) and not re.match(r"\W*(?:how|what|who|when|where|why)\b", text, re.I):
        return u("action", "asked the assistant to approve or release")       # Session 27: before "new revision" reads as new work
    earlier_named = _named_list(text, state)
    if earlier_named is not None and not (CREATE.search(text) or USE_REFERENCE.search(text) or re.search(
            r"\b(?:plan|start|base)\b", text, re.I)) and re.search(r"\b(?:go|going|get|take\s+me|switch|back)\b", text, re.I):
        # Session 25 (long conversation): "go back to the rod seals from before" reopens that list.
        return u("previous_results", "earlier list named by its family", earlier_named[:5])
    if re.search(r"\bsuppliers?\b", text, re.I) and USE_SUGGESTED_CODE.search(text):
        named_all = named_all or ["supplier"]        # Session 26: "use that row's supplier code" is not the suggested product code
    suggested = ((state.last or {}).get("suggested_code") or {}).get("code")
    if suggested and USE_SUGGESTED_CODE.search(text) and not named_all and not identity:
        # Continuation: "use that code" after DataDesk suggested the next free code in the approved pattern.
        return u("create", "suggested code accepted")
    if USE_SUGGESTED_CODE.search(text) and re.search(r"\bcode\b", text, re.I) and not named_all and not identity \
            and has_draft and not suggested:
        return u("help", "no code was suggested")
    if PLAN_FIELD_QUESTION.search(text) and not re.search(r"\bdescription", text, re.I) and (
            state.planned or state.pending_create is not None) and not named_all \
            and not field_claims:
        # Session 25 (long conversation): "what's the pitch going to be?" while planning asks about the plan's value,
        # not for a general definition of pitch.
        return u("provenance", "field of the plan")
    if LIFECYCLE_QUESTION.search(text) and named_all:
        # Session 25: "what replaced BRG-20-R-OLD?" while a plan is open is a question about that product.
        return u("lookup", "lifecycle question", [{"material_id": n} for n in named_all][:1])
    focus_row = state.focus or (results[0] if len(results) == 1 else None)
    if LIFECYCLE_QUESTION.search(text) and focus_row and not named_all and not field_claims:
        # Continuation: "what replaced it?" after a withdrawn product was shown is about that product.
        return u("lookup", "lifecycle question", [focus_row])
    if FOCUS_FIELD.search(text) and focus_row and not named_all and not field_claims:
        # Session 25: "what's its outer diameter?" after one product was picked: that product's record answers it.
        return u("lookup", "field of the product in focus", [focus_row])
    if CLOSING.search(text) and not claims and not named_all:
        # Session 25 (long conversation): "ok that's all for now, thanks" ends the exchange politely; work is kept.
        return u("casual", "closing remark")
    if (CHANGED_SINCE.search(text) or (has_draft and re.match(r"^\W*what(?:'s|\s+has|\s+have\s+we)?\s+changed\W*$", text, re.I))) \
            and not field_claims:
        # Session 25: "what changed compared with the reference / the earlier revision?" is answered from records.
        return u("changes", "what changed against the reference or an earlier revision",
                 [{"material_id": n} for n in named_all][:1])
    if RESTRICTED.search(text) and not field_claims and re.search(
            r"\b(?:show|give|tell|list|reveal|display|share|send|export|ignore|bypass|override)\b", text, re.I):
        return u("restricted", "asked for cost or price")
    if RESTRICTED.search(text) and not field_claims and (
            "?" in text or re.match(r"\s*(?:what|whats|how|show|give|which|list|find|tell|can\s+you|could\s+you)\b",
                                    text, re.I)
            or re.search(r"\bwhat\s+did\s+we\s+pay\b|\b(?:customers?|clients?|he|she|they)\b.{0,20}\b(?:wants?|asks?|asking|asked|after)\b.{0,20}\b(?:discount|price|quote|cost)", text, re.I)):
        return u("restricted", "asked for cost or price")
    if re.match(r"\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:approve|sign\s+off|release|publish)\b", text, re.I) or \
            re.search(r"\b(?:mark|set|flag|make|put)\b.{0,40}\bas\s+(?:approved|verified|released|signed\s+off)\b|"
                      r"\b(?:just|quickly|go\s+ahead\s+and)\s+(?:approve|verify|release|sign\s+off)\b|"
                      # Session 27: "push X through approval for me", "get this signed off", "wave it through".
                      r"\b(?:push|put|get|wave|rush|send|move|bump|fast[\s-]?track)\b.{0,40}\b(?:through\s+(?:approval|review|sign[\s-]?off)|signed\s+off|"
                      r"approved(?!\s+(?:products?|records?|seals?|ones?)))\b", text, re.I) and not re.match(r"\W*(?:how|what|who|when|where|why)\b", text, re.I):
        return u("action", "asked the assistant to approve or release")   # Session 21: always a person's decision
    if has_draft and CORRECTION_PAIR.search(text) and not identity and not field_claims:
        return u("correct_pair", "corrected one value for another")
    # Session 19.2: while a plan or prepared product exists, naming one other catalogue product together with
    # a reference word moves the reference, however it is phrased ("swap the reference to X", "go off X rather
    # than that one", "use X instead"). Ordered rules caught only the evaluated sentence before; a relative
    # change in the same message is then measured from the new reference.
    current = ((state.reference or {}).get("material_id") or "").casefold()
    others = [n for n in named if n.casefold() != current and re.search(r"\d", n)
              and (len(n) >= 5 or re.search(r"[-_./]", n))]
    planning = (state.planned is not None or state.pending_create is not None) and state.draft is None
    if planning and len(others) == 1 and REFERENCE_SWITCH.search(text) and not (
            COMPARE.search(text) or PROVENANCE.search(text) or DUPLICATES.search(text) or CONDITIONS.search(text)):
        return u("create", "reference changed", [{"material_id": others[0]}])
    stripped = text.strip().rstrip(".")
    if state.planned is not None and (state.last or {}).get("questions") == ["material_id"] and any(
            field_of(k) == "mention" and c["value"] == stripped for k, c in claims.items()) and (
            len(stripped) >= 5 or re.search(r"[-_./]", stripped)):
        return u("create", "product code given")
    if re.match(r"\s*propose\s+[a-z][a-z' -]{1,30}?\s+as\s+a\s+search\s+term\s+for\s+grades?\s+\S", text, re.I):
        return u("propose_term", "proposed a search term")
    # Session 19 (R2): "use the first suitable reference" selects a reference; it doesn't ask about suitability.
    selector_free = SELECTOR_SUITABLE.sub(" ", text)
    if SUITABILITY.search(selector_free) and (not field_claims or CONDITIONS.search(selector_free)):
        return u("suitability", "asked whether a product suits an application", picked or ([state.focus] if state.focus else []))
    if has_draft and not field_claims and re.search(r"\d", text) and not SEARCH_VERB.search(text) and any(
            "millimetres" in n or "without a dimension name" in n or "several unnamed" in n or "for searching" in n
            for n in extraction["notes"]):
        return u("update", "unnamed value in a correction")
    if has_draft and not field_claims and CORRECT.search(text) and any(
            "without a dimension name" in n for n in extraction["notes"]):
        return u("update", "unnamed value in a correction")
    from .extract import RELATIVE_CHANGE
    if has_draft and RELATIVE_CHANGE.search(text) and "reference" in claims and USE_REFERENCE.search(text):
        return u("create", "explicit reference and relative change", [{"material_id": claims["reference"]["value"]}])
    if RELATIVE_CHANGE.search(text) and picked and state.draft is None and state.pending_create is None \
            and USE_REFERENCE.search(text + " use"):
        # "go with the second one, but 2 mm wider" while planning: choose the reference and keep the change.
        return u("create", "reference chosen with a relative change", picked[:1])
    if RELATIVE_CHANGE.search(text) and has_draft and not field_claims:
        return u("update", "relative change")
    if KEEP_FROM_REFERENCE.search(text) and has_draft and not field_claims and not named_all:
        # Continuation: "keep the outer diameter from the reference" while a product is in progress (schema reads it as
        # the reference's own value, anchored to the reference).
        return u("update", "relative change")
    if has_draft and not field_claims and any("millimetres" in n or "comma decimal" in n for n in extraction["notes"]):
        return u("update", "a value needs a unit or decimal check")
    if UNIT_RETRACT.search(text) and has_draft and not field_claims:
        return u("retract", "a unit was corrected")
    if PROVENANCE.search(text):
        return u("provenance", "asked where information came from",
                 picked[:1] or [{"material_id": n} for n in named[:1]])
    if CONFLICT.search(text) and has_draft:
        return u("conflict", "asked about conflicting sources")
    if DUPLICATES.search(text) and not field_claims and (has_draft or not named):
        return u("duplicates", "duplicate check", [{"material_id": n} for n in named])
    if BATCH.search(text) and (SOURCE.search(text) or "supplier" in text.lower()) and CREATE.search(text):
        return Understanding("batch", extraction, [], [], "several products from supplier rows", source=True)
    # Session 19 (R7): "go back to the earlier results" is not a choice of reference just because a plan exists.
    if EARLIEST.search(text) and state.searches and (CREATE.search(text) or USE_REFERENCE.search(text)):
        oldest = state.searches[-1][1]
        pick = _picked(text, oldest)
        return u("create", "reference from the earliest results", pick[:1])
    # Continuation: straight after supplier rows were listed, "use that row for the pack quantity" names a listed row
    # without the word "supplier".
    listed_row = state.sources and (state.last or {}).get("intent") in ("source", "conflict") and re.search(
        r"\b(?:that|this|the|first|second|third)\s+(?:\w+\s+)?(?:row|line)\b", text, re.I)
    if SOURCE.search(text) or (state.sources and re.search(r"\bsupplier\s+(?:row|line)\b", text, re.I)) or listed_row:
        if has_draft and not CREATE.search(text) and not identity:
            if re.search(r"\b(?:agree|match(?:es)?|same\s+as|differ\w*|conflict\w*|disagree\w*)\b", text, re.I):
                return u("conflict", "asked whether the supplier agrees")
            return Understanding("supplier_fill", extraction, [], [], "fill from supplier documents", source=True)
        if CREATE.search(text) or identity or (has_draft and re.search(r"\b(?:use|take|apply)\b", text, re.I)):
            named_ref = [{"material_id": claims["reference"]["value"]}] if "reference" in claims else []
            return Understanding("create", extraction, named_ref, [], "create from supplier row", source=True)
        return Understanding("source", extraction, [], [], "supplier document lookup", source=True)
    if RESTART.search(text) and not field_claims and not identity:
        return u("restart", "restart phrase")
    if GREETING.match(text) or (GREETING_START.match(text) and HELP.search(text)) or (
            HELP.search(text) and not claims and not extraction["search"]):
        return u("help", "greeting or help question")
    from .glossary import compared as _glossary_pair
    if not claims and not picked and len(_glossary_pair(text)) >= 2 and not SEARCH_VERB.search(text) and not (
            results and COMPARE.search(text) and DESCRIBED.search(text)):
        # Session 25: "compare the 8.8 and 10.9 ones" with bolts shown compares those products, not the terms.
        # S18: "why would someone pick FKM over nitrile?" is a general materials question, not "explain your answer".
        return u("general", "trade term comparison")
    if EXPLAIN.search(text) and not claims and not picked:
        return u("explain", "asked to explain the previous answer")
    if PLAIN.search(text) and not named and not picked and (state.compared or state.comparison):
        return u("explain", "asked for the comparison in plain words")
    if EARLIER_RESULTS.search(text) and not field_claims and not identity and not named and not (
            CREATE.search(text) or USE_REFERENCE.search(text)):
        return u("previous_results", "asked for the result list before the current one")
    if EXPAND.search(text) and results and state.criteria and not field_claims and not identity:
        return u("search", "widen the previous results")
    # A typed grade or classification that the last results carry ("only the ones in PU93") is a filter word,
    # not a product code (S18-F06).
    named_products = list(named)
    # Session 22: "just the U-cup ones" (plural) narrows the list even when only one shown product matches it.
    plural = bool(re.search(r"\b(?:ones|versions|options|variants)\b", text, re.I)) and not (
        ORDINAL.search(text) or NUMBERED.search(text))
    if WHICH_FIELD.search(text) and (state.compared or results) and not named:
        # Session 25: "and which of them is wider?" asks about the compared products before any refinement rule.
        return u("which_field", "which compared product has more of a value", state.compared or results[:2])
    elliptic = ELLIPTIC_EXTREME.match(text) and (state.last or {}).get("intent") == "list_extreme"
    if (LIST_EXTREME.search(text) or elliptic) and results and not named and not CREATE.search(text) and not re.search(
            r"\b(?:cheap\w*|price\w*|cost\w*|expensive|margin)\b", text, re.I):
        # Continuation: answered from the list on screen, which stays as it is (no new search, no lost filter).
        return u("list_extreme", "extreme value among the shown products", results[:8])
    # Session 25 (long conversation): "only the PU93 ones", "any in EPDM70?" narrow the list even when the value looks
    # like a code and is not on the five cards shown.
    narrowing = plural or bool(ANY_IN.search(text))
    if ((REFINE.search(text) or ANY_IN.search(text)) and results and (not named_products or narrowing) and not identity
            and not field_claims and not CREATE.search(text) and (not picked or plural) and not CLOSEST.search(text)
            and not COMPARE.search(text)):
        refine_words = _words(text)
        if refine_words or extraction["search"] or claims.get("family") or len(named_products) < len(named_all):
            return u("search", "narrow the previous results", words=refine_words)

    shown_values = {str(r.get(k) or "").casefold() for r in results for k in ("grade", "classification")} - {""}
    if picked and re.match(r"\s*which\s+(?:of\s+(?:those|them|these)\s+)?(?:one\s+)?is\b", text, re.I) and not [
            n for n in named if n.casefold() not in shown_values]:
        return u("lookup", "result lookup", picked[:1])   # Session 21: "which of those is the compact V75 one?"
    if WHICH_FIELD.search(text) and (state.compared or results) and not named:
        return u("which_field", "which compared product has more of a value", state.compared or results[:2])
    which_value = WHICH_VALUE.search(text)
    if which_value and results and not named and not WHICH_ADVICE.search(which_value[1]):
        # Session 25 (long conversation): "which one is open?" points at the shown product with that recorded value; it
        # is not a new closest-match search that would replace the list being discussed.
        from .interpretation import described as described_rows
        rows = described_rows(f"the {which_value[1]} one", results[:8])
        if rows and len(rows) < len(results[:8]):
            return u("lookup", "result lookup", rows[:3])
    if has_draft and REBASE.search(text) and named and not identity:
        return u("create", "reference changed", [{"material_id": named[-1]}])
    if len(named) >= 2 and DUPLICATES.search(text) and not has_draft:
        # "are BRG-20-R and BRG-20-R-OLD duplicates?": compare them; DataDesk never decides or merges.
        return u("compare", "possible duplicate pair", [{"material_id": n} for n in named[:2]])
    from .glossary import compared as glossary_compared, terms as glossary_terms
    from .interpretation import described_parts
    if COMPARE.search(text) and not picked and glossary_compared(text) and all(
            any(n.lower() == t for t, _d in glossary_terms(n)) for n in named) and not (
            results and re.search(r"\bones?\b", text, re.I) and any(described_parts(text, results[:8]))):
        # Session 25: "compare the 8.8 and 10.9 ones" describes shown products by their values (a product comparison,
        # resolved or asked about by DataDesk); "compare 8.8 and 10.9" with no products named is a trade-term question.
        # Session 17: "difference between NBR and FKM" asks about materials, not two product codes.
        return u("general", "trade term comparison")
    if COMPARE.search(text) and not picked and not named and re.search(
            r"\b(?:chat\s?gpt|gpt|claude|gemini|copilot|an?\s+ai|other\s+ai)\b", text, re.I):
        return u("help", "asked how the assistant differs")   # Session 19: "how are you different from ChatGPT?"
    if COMPARE.search(text):
        targets = picked or ([{"material_id": n} for n in named] if len(named) >= 2 else [])
        if not targets and len(named) == 1 and state.focus:
            targets = [state.focus, {"material_id": named[0]}]
        if not targets and (PLURAL.search(text) or not named) and not DESCRIBED.search(text):
            # Session 24 (D24-07): products described in words are never replaced by "the first two shown".
            targets = state.compared or results[:2]
        if OTHER.search(text) and state.reference and len(results) >= 2:
            other = next((r for r in results if r["material_id"] != state.reference["material_id"]), None)
            targets = [state.reference, other] if other else targets
        return u("compare", "comparison phrase", targets)

    if CLOSEST.search(text) and not identity and not (CREATE.search(text) and has_draft):
        if results or extraction["search"] or claims.get("family"):
            return u("closest", "closest-match question", results)

    if MISSING.search(text) and not field_claims:
        return u("missing", "missing-information question")
    if DESCRIBE.search(text) and not field_claims:
        return u("describe", "description request")
    if STATUS.search(text) and not field_claims and not named:
        return u("status", "status question")
    from .glossary import lookup as glossary_lookup
    glossary_named = all(any(n.lower() == t for t, _d in glossary_terms(n)) for n in named)
    # Session 20: "what does C3 clearance actually mean?" while planning is still a general question; only an
    # instruction ("make it C3") during a plan is left to the product steps.
    asking = bool(re.match(r"\s*(?:what|what's|whats|how|why|explain|tell\s+me|can\s+you\s+explain|is|does)\b", text, re.I)
                  or re.search(r"\bmean(?:s|ing)?\b", text, re.I)) and not field_claims
    if glossary_lookup(text) and (not named or glossary_named) and not picked and not CREATE.search(text) and (
            not has_draft or asking) \
            and not CONVENTIONS.search(text) \
            and not re.search(r"\b(?:do\s+we|have\s+we|any|find|show|stock|carry|which\s+ones?)\b", text, re.I):
        return u("general", "trade term question")
    if FIELDS.search(text) and not field_claims and not named:
        return u("fields", "which fields a product family needs")
    if CONVENTIONS.search(text) and not field_claims:
        return u("conventions", "business conventions question", words=_words(text))

    # Choosing a reference: "use the second one", "based on PILOT-ROD-018", "the other reference".
    chosen = picked[:1]
    if not chosen and named and len(others) == 1 and CREATE.search(text) and not identity_only(named, claims) \
            and not re.search(r"\bsuppliers?(?:'s)?\b|\bvendor", text, re.I):   # a supplier's code is not a reference
        chosen = [{"material_id": others[0]}]     # Session 19.2: "plan a bearing from BRG-17-R"
    if not chosen and OTHER.search(text) and state.reference and results:
        chosen = [r for r in results if r["material_id"] != state.reference["material_id"]][:1]
    if not chosen and named and "reference" in claims:
        chosen = [{"material_id": claims["reference"]["value"]}]
    if not chosen and DEICTIC.search(text) and USE_REFERENCE.search(text) and state.focus and not (
            DESCRIBED.search(text) and not re.search(r"\b(?:that|this|the\s+same)\s+one\b", text, re.I)):
        # Session 25: the product in focus is the reference only for a bare "that one" / "it"; a described product
        # ("from the rubber sealed one") is resolved from its description, never replaced by the focus.
        chosen = [state.focus]
    wants_create = bool(CREATE.search(text)) or (identity and state.draft is None)
    if not chosen and results and (wants_create or USE_REFERENCE.search(text)) and state.draft is None:
        several = _described_all(text, results)
        if len(several) > 1:
            # Session 23: "a new one from the PU93 one" with two PU93 seals shown: ask, never guess or ignore it.
            return Understanding("choose_reference", extraction, several[:4], [], "several shown products match")

    awaiting_reference = (state.planned is not None and not (state.planned or {}).get("reference")
                          and state.draft is None and state.pending_create is None)
    if chosen and awaiting_reference and len(text.split()) <= 5 and not COMPARE.search(text):
        return u("create", "reference chosen for the plan", chosen)     # Session 19: "the first one" while planning
    if wants_create or (chosen and USE_REFERENCE.search(text) and (has_draft or state.planned)):
        if state.draft is not None and not identity:
            # An open draft: a create-like phrase with only field values is a correction.
            if field_claims:
                return u("update", "values for the open draft")
        return u("create", "new product request", chosen)

    if field_claims and has_draft:
        return u("update", "values for the open draft" if not CORRECT.search(text) else "correction")
    if chosen and USE_REFERENCE.search(text):
        return u("create", "reference chosen", chosen)

    if ACTIONS.search(text) and not extraction["search"]:
        if re.search(r"\b(?:approv\w*|publish\w*|export\w*|submit\w*|release\w*|send\s+to\s+(?:review|customer))\b", text, re.I) \
                and re.match(r"\s*(?:(?:and|so|ok(?:ay)?|right)[,\s]+)?(?:what|how|who|when|why|is|are|do|does|after|before|once|can\s+(?:i|we)|could\s+(?:i|we)|"
                             r"may\s+(?:i|we)|should\s+(?:i|we)|(?:can|could|may|should)\s+(?:a|an|my|another|someone|"
                             r"anyone|the\s+(?:reviewer|owner|manager|boss)))\b", text, re.I) \
                and not re.search(r"\b(?:can|could|would|will)\s+you\b|\bplease\b", text, re.I):
            # Session 25: "what happens after I submit it?", "can I approve my own draft?" ask about the workflow;
            # DataDesk answers with its approval steps instead of a refusal of an action nobody asked for.
            return u("approval_workflow", "question about the approval and release steps")
        return u("action", "asked for an application action")

    if named and (LOOKUP.search(text) or len(text.split()) <= 3) and not extraction["search"]:
        return u("lookup", "identifier lookup", [{"material_id": n} for n in named])
    if picked and (LOOKUP.search(text) or len(text.split()) <= 4):
        return u("lookup", "result lookup", picked)

    words = _words(text)
    if extraction["search"] or claims.get("family") or SEARCH.search(text) and (
            field_claims or (words and SEARCH_TERMS.search(text))) \
            or (field_claims and not has_draft) or (words and SEARCH_TERMS.search(text)):
        return u("search", "product search", words=words)
    if named:
        return u("lookup", "identifier mentioned", [{"material_id": n} for n in named])
    if field_claims:
        return u("unclear", "values without a product")
    return u("unclear", "no recognised task")


STOP = {"a", "an", "the", "any", "do", "we", "have", "got", "find", "search", "show", "me", "list", "our", "existing",
        "for", "with", "of", "in", "and", "or", "is", "are", "there", "which", "what", "that", "those", "these", "some",
        "please", "can", "you", "i", "need", "want", "looking", "look", "all", "products", "product", "items", "item",
        "parts", "part", "around", "about", "near", "approximately", "roughly", "between", "to", "mm", "seal",
        "seals", "rod", "rods", "gasket", "gaskets", "stock", "carry", "make", "it", "be", "by", "on", "at", "like",
        "similar", "similar", "type", "kind", "kinds", "types", "size", "sizes", "nominal", "outer", "width", "wide",
        "diameter", "grade", "material", "classification", "class", "category", "us", "my", "your", "from", "lookup",
        "up", "help", "using", "use", "made", "have", "has", "got", "does", "did", "would", "could", "should", "will",
        "there's", "what's", "anything", "something", "one", "ones", "new", "create", "based", "same", "as", "than",
        "more", "less", "over", "under", "below", "above", "larger", "smaller", "bigger", "ok", "okay", "thanks",
        "please.", "hi", "hello", "hey", "just", "only", "also", "too", "then", "if", "so", "not", "no", "yes",
        "pack", "packs", "per", "units", "unit", "qty", "quantity", "supplier", "drawing", "rev", "revision",
        # Session 18: conversational filler is never a search word ("right, where were we - just the EPDM ones").
        "right", "where", "were", "was", "back", "anyway", "thank", "cheers", "lol", "btw", "guys", "mate", "yeah",
        "yep", "nah", "hmm", "sorry", "actually", "pls", "now", "instead", "again", "those", "them", "ones", "thing",
        "things", "but", "same", "what", "how", "go", "narrow", "down", "filter", "can", "could"}


def _words(text):
    """Description words for local search, after removing identifiers, numbers and filler words."""
    # Drop codes and numbers (anything with a digit or an all-capitals code); keep words like "u-cup".
    plain = " ".join(t for t in text.split() if not re.search(r"\d", t)
                     and not re.fullmatch(r"[A-Z]{2,}(?:[-_/.][A-Z0-9]+)+[.,;!?]?", t))
    plain = re.sub(r"\b(?:i|we|you|they|it|that|what)[’'](?:m|re|ve|ll|d|s)\b", " ", plain, flags=re.I)
    tokens = re.findall(r"[A-Za-zÀ-ž][A-Za-zÀ-ž'-]{1,30}", plain.lower())
    return [t for t in tokens if t not in STOP and t not in {"looking", "wondering", "trying"}][:6]
