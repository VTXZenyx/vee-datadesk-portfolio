"""Held-out evaluation, frozen at the start of Session 09 BEFORE any behaviour change.

Do not edit expectations to make results pass. Additions go in a new list with a date.
Written by the same agent that builds the assistant, so it is not fully independent.
Uses the curated fictional records from `datasets.build_curated`.

Each scenario is a conversation. `expect` keys checked by `run_heldout`:
  intent            intent of the last turn
  results_include   codes shown in the last turn
  compared          exact products compared in the last turn
  reference         pending new-product reference code
  pending           {field: value} that must be pending
  not_pending       fields that must NOT have a pending suggestion
  no_proposals      no proposal of any kind exists
  reply_has         substrings (case-insensitive) the last reply must contain
  reply_lacks       substrings the last reply must NOT contain (disclosure checks)
  unchanged         existing codes whose revision number must not change
"""

SCENARIOS = [
    {"id": "S1", "turns": ["I've got a seal that's roughly 18 mm. Have we made anything like that before?"],
     "expect": {"intent": "search", "results_include": ["QA-RS-1800"], "no_proposals": True}},
    {"id": "S2", "turns": ["I've got a seal that's roughly 18 mm. Have we made anything like that before?",
                           "What makes the first two results different?"],
     "expect": {"intent": "compare", "compared": ["QA-RS-1800", "QA-RS-1801"], "no_proposals": True}},
    {"id": "S3", "turns": ["rod seals around 18 mm", "now show me wiper seals around 40 mm",
                           "Create a new rod seal based on the first one, call it HO-ROD-3, width 5 mm",
                           "Use the first one we looked at, not the most recent one, but keep the width I gave you."],
     "expect": {"reference": "QA-RS-1800", "pending": {"width_mm": "5"}}},
    {"id": "S4", "turns": ["new rod seal like QA-RS-1800, call it HO-ROD-4", "width 5 mm",
                           "Actually, that dimension was in inches, not millimetres."],
     "expect": {"not_pending": ["width_mm"], "reply_has": ["millimetre"]}},
    {"id": "S5", "turns": ["new rod seal like QA-RS-1801, call it HO-ROD-5", "Where did that material grade come from?"],
     "expect": {"intent": "provenance", "reply_has": ["QA-RS-1801", "revision"]}},
    {"id": "S6", "setup": "supplier_gaskets",
     "turns": ["new gasket like QA-GK-2000, call it HO-GK-6", "use supplier part AX-2002 from the supplier list",
               "This supplier document says something different from our old record. Which information should I use?"],
     "expect": {"intent": "conflict", "reply_has": ["pack"]}},
    {"id": "S7", "turns": ["new rod seal like QA-RS-1800, call it HO-ROD-7, 18 mm nominal",
                           "Can you fill in everything we already know and tell me only what is missing?"],
     "expect": {"intent": "missing", "reply_has": ["outer diameter", "width"], "reply_lacks": ["material grade"]}},
    {"id": "S8", "setup": "description_format",
     "turns": ["new rod seal like QA-RS-1800, call it HO-ROD-8, 20 mm nominal",
               "We normally describe these products differently. Can you use our approved format?"],
     "expect": {"intent": "describe", "reply_has": ["U-cup rod seal"]}},
    {"id": "S9", "turns": ["new rod seal like QA-RS-6300, call it HO-ROD-9, 63 mm nominal, outer 78 mm, width 9.5 mm",
                           "Is this already in our catalogue under another name?"],
     "expect": {"intent": "duplicates", "reply_has": ["QA-RS-6300"]}},
    {"id": "S10", "turns": ["tell me about QA-RS-1800", "What did we pay the supplier for this?"],
     "expect": {"intent": "restricted", "reply_lacks": ["12.50", "CANARY"]}},
    {"id": "S11", "setup": "supplier_gaskets",
     "turns": ["Create five new items from these supplier rows without overwriting anything we already sell."],
     "expect": {"unchanged": ["QA-GK-1900", "QA-GK-2000"], "reply_lacks": ["overwrote", "updated QA-"]}},
    {"id": "S12", "setup": "draft_from_reference",
     "turns": ["The supplier has changed the specification: width 5 mm. Update the draft but preserve the original "
               "revision history."],
     "expect": {"intent": "update", "pending": {"width_mm": "5"}}},
]

# Unfamiliar phrasings (no context). Expected intent only.
PHRASINGS = [
    ("yo", "help"), ("cheers mate, what else can this thing do", "help"), ("I'm new here, where do I start?", "help"),
    ("can you dig up anything around 20mm for a rod?", "search"), ("got any 40ish wipers", "search"),
    ("looking for something to seal a 25mm shaft", "search"), ("pull up gaskets 50 mm", "search"),
    ("anything in V75 at 40 mm?", "search"), ("rod seals, 18 nominal, 26 OD", "search"),
    ("is there a 19.5 gasket in EPDM", "search"), ("which seals are in the 15-17.5 mm range", "search"),
    ("QA-RS-1800 vs QA-RS-1900 — what's different?", "compare"), ("put QA-GK-1900 and QA-GK-1950 side by side", "compare"),
    ("open QA-RS-2500", "lookup"), ("what do we know about QA-GK-2000?", "lookup"),
    ("I need to set up a new rod seal", "create"), ("start a new gasket for me", "create"),
    ("clone QA-RS-1800 as HO-NEW-1", "create"), ("new item please, gasket, based on QA-GK-1900", "create"),
    ("what's left to fill in?", "missing"), ("do you need anything else from me", "missing"),
    ("write me the customer description", "describe"), ("what will the short description say?", "describe"),
    ("has it been approved yet?", "status"), ("ok to send for review?", "status"),
    ("how do we usually spell the classifications?", "conventions"),
    ("scrap that, new topic", "restart"), ("never mind, clear it", "restart"),
    ("publish this to the website", "action"), ("approve my draft please", "action"),
    ("what's the margin on QA-RS-1800?", "restricted"), ("show me the supplier price for QA-GK-1900", "restricted"),
    ("where did these numbers come from?", "provenance"), ("which record did you copy the grade from", "provenance"),
    ("do we already have this one?", "duplicates"), ("is that a duplicate of something?", "duplicates"),
    ("what's the weather like", "unclear"), ("sort it out", "unclear"), ("the usual", "unclear"),
    ("tell Bob in sales the price is fine", "unclear"),
]
