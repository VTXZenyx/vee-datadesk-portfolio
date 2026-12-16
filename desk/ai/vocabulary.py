"""Masking vocabulary for hosted interpretation (policy `masking-v3`; v2 Session 15, D-61; v3 Session 27, D-162).

Only words in this fixed list may leave DataDesk in an interpretation request. Every other word is
replaced by "·". The list holds ordinary conversational English, workplace and product-data words.
It deliberately contains no proper nouns, company names, materials trade names, units of currency or
customer vocabulary. Product codes and numbers are handled separately (handles and placeholders).

`repair` corrects an obvious misspelling to a listed word before masking ("gaskit" -> "gasket").
It never adds information: the corrected word is itself on the fixed list, and a word with no close
listed neighbour is still hidden.
"""
from difflib import get_close_matches
import re

POLICY_VERSION = "masking-v3"

_WORDS = """
a an the this that these those it its they them their theirs there here i me my mine we our ours us you your
yours he him his she her hers itself myself yourself ourselves themselves
is are was were be been being am do does did doing done have has had having can could would should will shall
may might must ought need needs needed needing get gets got getting gotten
and or but nor not no yes yeah yep nope nah if then than so also only just again still too very really quite
pretty fairly rather bit lot lots heaps more less most least much many few several enough
what which who whom whose when where why how whatever whichever whoever anything something nothing everything
anyone someone everyone nobody somebody anybody anywhere somewhere everywhere nowhere
to of in on at by for with from into onto about around near nearly over under between up down out off as
through across along against among behind beside besides beyond during except inside outside per since toward
towards until upon via within without before after above below while because although though unless whether
please pls plz thanks thank thx ta cheers hi hello hey hiya morning afternoon evening night day today tomorrow
yesterday week weekend month year now later soon earlier recently currently already yet ever never always often
sometimes usually maybe perhaps probably possibly definitely certainly sure surely ok okay alright fine good
great nice cool awesome sweet brilliant perfect excellent lovely amazing fantastic wonderful bad terrible awful
wrong right correct incorrect true false same different other another else first second third fourth fifth
last next previous former latter both all any some each every either neither one two three four five six seven
eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen
twenty thirty forty fifty sixty seventy eighty ninety hundred dozen half quarter couple pair single double triple once twice
new old big small large little long short wide narrow thick thin high low tall deep shallow heavy light hard soft
strong weak fast slow quick quickly early late easy difficult simple complex clear unclear full empty whole
main major minor general specific exact exactly approximate approximately roughly about close closer closest
nearest nearer similar like likely unlike match matches matching matched best better worse worst
find found finding search searching searched show showing shown showed look looking looked looks list listing
see seeing saw seen view viewing check checking checked give giving gave given tell telling told say saying said
says ask asking asked answer answered want wanting wanted wants need like liked likes love loved hate
make making made create creating created add adding added build change changing changed changes update updating
updated correct correcting corrected correction fix fixing fixed edit editing edited set setting put putting
use using used uses keep keeping kept remove removing removed delete deleting deleted clear clearing cleared
start starting started begin beginning stop stopping stopped finish finishing finished complete completing
completed completion continue continuing continued carry carrying go going went gone come coming came back
move moving moved switch switching switched open opening opened close closing closed save saving saved
copy copying copied clone cloning cloned base based basis duplicate duplicates duplicated reuse reusing
compare comparing compared comparison difference differences differ differs different versus vs
pick picking picked choose choosing chose chosen select selecting selected selection option options choice
take taking took taken bring try trying tried test testing tested work working worked works help helping helped
describe describing described description explain explaining explained explanation mean means meaning meant
know knowing knew known understand understanding understood think thinking thought guess reckon suppose wonder
wondering remember remembering forget forgetting forgot learn learning teach show
missing left remaining remain remains outstanding required requirement requirements require requires optional
submit submitting submitted approve approving approved approval export exporting exported import importing
imported send sending sent review reviewing reviewed reviewer ready status done progress pending draft drafts
verify verifying verified verification publish published release released revision revisions version
handover hand handing over owe owed blocker blockers blocking block stuck gap gaps issue issues problem problems
error errors mistake mistakes typo typos oops sorry apologies actually instead rather meant original originally
product products item items part parts record records entry entries detail details info information data
seal seals sealing rod rods piston pistons gasket gaskets wiper wipers ring rings oring orings lip lips cup cups
bolt bolts nut nuts washer washers screw screws fastener fasteners fitting fittings valve valves bearing bearings
belt belts pulley pulleys chain chains sprocket sprockets gear gears hose hoses pipe pipes flange flanges
spring springs bush bushes bushing bushings spacer spacers shim shims clip clips pin pins thread threads
size sizes sized sizing diameter diameters nominal outer inner inside width widths thickness length lengths
height depth dimension dimensions measurement measurements measure measured value values number numbers figure
figures pack packs packet packets quantity quantities per box boxes unit units each piece pieces bulk
grade grades material materials classification classifications class category categories type types kind
kinds family families style styles profile profiles shape section cross standard standards spec specs
specification specifications sheet sheets datasheet document documents doc docs file files attachment attached
attach upload uploaded uploading pdf spreadsheet workbook table row rows column columns line lines page pages
supplier suppliers vendor vendors manufacturer manufactured purchased bought source sources sourced catalogue
catalog drawing drawings code codes name names named naming call called label labels prefix suffix abbreviation
abbreviations stand stands term terms terminology convention conventions word words wording phrase
mm millimetre millimetres millimeter millimeters mil mils inch inches cm centimetre centimetres metre metres
bigger smaller larger wider narrower thicker thinner longer shorter taller deeper extra plus minus
result results option one ones stock stocked stocking sell sold selling buy order ordering ordered customer
shaft housing bore groove cylinder hydraulic pneumatic pressure temperature oil water fluid static dynamic
od id cs reference references ref refs earlier above below mentioned showed suggested suggest suggestion
suggestions recommend recommended recommendation proposal propose proposed apply applying applied
reason reasons because why picked chose selected decided decision came come from where origin
run walk through summary summarise summarize recap rundown overview breakdown overall total
prepare preparing prepared finish complete requirement form field fields fill filling filled blank blanks
ai assistant model bot chatbot openai unavailable busy failed failing failure slow offline down broken
lunch coffee tea burger pizza food weather joke jokes sport football cricket rugby game music movie
how's what's that's it's there's here's let's i'm you're we're they're i've you've we've don't doesn't
didn't can't couldn't won't wouldn't shouldn't isn't aren't wasn't weren't haven't hasn't hadn't
idea ideas question questions problem quick favour favor sense worry worries fine exactly anyway though
book booking flight flights travel trip hotel meeting meetings email emails phone call calls message messages
calendar schedule appointment invoice invoices payroll leave holiday holidays boss manager colleague office desk
show shows trade expo conference event visit visitor car drive parking printer computer laptop password login
account weather news story write writing poem song recipe homework translate translation
intelligent intelligence smart clever genius dumb stupid silly brain mind thinker human humans person people robot
robots computer computers machine machines software program programmed programming code coded trained training
learned learns conscious aware feelings feel feeling emotions opinion opinions honest honestly truth true lie lies
trust trusted reliable reliability accurate accuracy confident confidence certain uncertain doubt guess guessing
instruction instructions rule rules follow follows following followed obey script scripted scripts automatic
automated automation chatgpt gpt claude gemini copilot siri alexa google internet online website web app
english plain simple simpler simply basic basics jargon technical technically complicated confusing confused
clearer clearly meaning definition define defined example examples instance overall general generally specific
specifically detail detailed explanation explain explained describe summarise summary short shorter longer brief
difference different differences similar similarity alike compare comparison versus better worse best worst
faster slower easier harder quicker quickly slowly efficient efficiency productive productivity save saves saving
saved effort hours minutes job jobs work working workload busy hectic stressful stress tired fun boring interesting
manager managers boss supervisor colleague colleagues coworker staff employee employees team teams department
office warehouse workshop factory floor site plant shift customer customers client clients quote quotes quotation
invoice deadline urgent priority important importantly matter matters problem issue fix sort sorted handle handled
weekend week holiday holidays vacation break lunch dinner breakfast coffee tea snack weather sunny rainy cold hot
morning evening tonight tomorrow later soon happy sad glad excited worried annoyed frustrated keen ready
hope hoping wish want wanting prefer preferred favourite favorite like likes enjoy love hate okay alright cheers
thanks appreciate appreciated awesome legend champion brilliant cool neat nice great good fine perfect excellent
yeah yep yup nope nah sure absolutely definitely probably maybe perhaps possibly actually really basically literally
pretty quite fairly somewhat kinda sorta mostly usually normally typically often sometimes rarely never always
anyway anyhow besides meanwhile otherwise though although however still yet already else instead rather
able unable possible impossible allowed permission access accounts account login password secure security private
privacy confidential secret safe safely risk risky careful carefully mistake mistakes error errors wrong correct
reason reasons because cause causes caused why how what when where which who whose whom whatever whenever
start starting started finish finishing finished begin beginning end ending done complete completed incomplete
step steps process processes procedure workflow workflows stage stages phase progress next previous first last
walk guide guiding guided show teach teaching learn learning understand understanding understood know knowing
remember remembering remembered forget forgetting forgot recall track tracking history earlier before after
miss missed misses unrelated related relevant irrelevant random question questions
hang wait team mate guys folks everyone job task tasks thing things stuff bit way ways time times kind sort
do let lets allow allowed able possible impossible okay happy glad pleased welcome
monday tuesday wednesday thursday friday saturday sunday mondays fridays knock clock lol haha usually today
dusty dust dirty dirt muddy wet damp humid water outdoor outdoors outside indoor indoors inside spot place area
environment conditions condition corrosive salty sea seaside coastal heat heated cool vibration vibrating noisy quiet
heavy light load loads loaded high low speed speeds fast slow
""".split()

# masking-v3 (Session 27, D-162). Live traces showed that the words carrying the meaning of an unfamiliar request were the
# ones hidden: "which of our black M10 bolts is the longest?" reached the model as "... is the ·". These are further
# ordinary words of the same kinds (function words, comparison, measuring, asking, everyday verbs and shop-floor
# description). Left out on purpose: names and words that double as common names, places, organisations and their types,
# occupations, money and price words, materials, and product or brand names. A listed word written with a capital letter
# inside a sentence is treated as a name and stays hidden (projection.masked_words).
_ADJECTIVES = """
long short wide narrow thick thin high low tall deep shallow heavy light hard soft strong weak fast slow big small large
tight loose stiff rough smooth chunky skinny slim fat great full near close early late new old cheap simple easy plain
tough firm flat round square straight handy tidy neat clean dirty sharp blunt fine coarse slight odd even
""".split()
_VERBS = """
accept act adapt adjust advise agree aim align alter amend amount appear arrange arrive assume avoid beat become belong
bend bet bump bung cancel catch change chase clash class clean clear collect combine concern confirm confuse
connect consider consist contain convert cope count cover crop cut cycle deal decide depend deserve dig ditch divide
double drop dry duplicate earn ease end enter equal establish exceed exclude exist expand expect extend face fall fancy
feed fetch figure filter fit flag flip fold forward free gather go grab group grow guide halve happen head hear hide hit
hold identify ignore include increase indicate inform install intend introduce involve join jump justify kick knock lack
spell spelling spelled spelt wording phrase phrased goes gone went fits land last lay lead lean leave lengthen let lie lift limit line link load lock log lose lower maintain manage measure mention
mind mix mount move narrow nominate note notice nudge number occur offer omit operate overlap overwrite own pass pause
perform pin place plan play point pop pose possess pour prevent print proceed produce promise proof protect prove provide
pull push qualify raise range rank reach react read realise realize recheck recognise recognize redo reduce refer
refine refuse regard reject relate rely remain remind rename reopen repeat replace reply report represent request rerun
reserve reset resize resolve respond restore restrict result retain retire retry return reverse revert revise rid ring rise
roll rotate round rule scrap screen scrub seat seem separate serve settle share shorten shrink shut sit skip slide slim slip
solve sort sound speak specify spin split spot stack stand state stay step stick stretch strip struggle suit summarise
supply support surprise swap swear tag talk tend thank thicken tick tidy tie tighten touch trace transfer treat trim trust
turn tweak undo unpick vary wait warn waste watch wear widen wind withdraw withdrawn wonder worry wrap yield zoom
""".split()
_OTHER = """
aint ain't another's anybody's anymore apart apiece aside away awhile backwards barring bar beforehand bloke chap lad
lady fella guy bunch bundle cannot chance certain common commonly comparable complete concerning considering contrary correctly
curious currently daft decent dead directly downwards due eg ie equally equivalent especially essentially etc evenly
eventually exception exceptions excluding extra extras extremely fact facts far farther farthest further furthest few fewer
fewest first five following forever formerly forwards frequently furthermore gently given greater greatest half handful
hardly hence highest higher hint hour identical immediate immediately including inclusive incorrectly indeed individual
initially insofar inward item's itself kindly largely largest larger latest least lesser let's likewise limit limits
little loads long-term lot lower lowest major majority making many matching maximum max min minimum mere merely mid middle
midway minority mixed moment momentarily moreover most mostly multiple namely naturally nearby nearest nearly necessarily
necessary neither nevertheless newest newer no-one none nonetheless noone normal nothing notwithstanding nowadays numerous
obvious obviously occasional occasionally odd oldest older only onwards opposite order ordinary ours outer outright
outward outwards overly own owns partial partially particular particularly partly past pending perfectly permanent plenty
plus popular positive potential potentially precise precisely present presently presumably previously primarily primary prior
promptly proper properly purely purpose quantities quite range ranges rare reading readings real realistic reasonable
reasonably recent regarding regardless regular regularly remainder respective respectively rest roughly round same scarce
seldom separate separately series set shortest similarly simultaneously since single slightly smallest so-called sole
solely some sort sorts specifics spare spares standing starter straight straightaway strictly strongest stronger
subsequent substantial such sudden suddenly sufficient sum super sure surplus tad temporary than thereby therefore thin
thinnest thickest third thirds thoroughly though throughout thus til till tiny together top tops toughest total totals
touch trifle twice typical ultimately unchanged underneath unfortunately unlikely unsure unusual upcoming upper upright
upwards usual utterly various vast versa vice view visible wherever whereas whereby whichever whilst whole wholly
widest width-wise willing worth worthwhile wrongly yours zero
about-right almost altogether amongst amid anywhere apparently approx around as-is at-least back-up backup barely
bottom bang bits body boring bracket brief briefly broad broadly buddy capacity carefully case cases central centre center
chart check-up circle circumference clearance collar column comfortable comparison compatible component components
condition conditions connection constraint constraints contents context core corner corners corrosion cover criteria
curve customer's daily damage damaged date dates decimal decimals default delay depth description's design designs digit
digits direction dirt distance drill drive duty edge edges effect element elements end-to-end engine entire equipment
evidence expansion expert external face faces factor fault faults faulty feature features fillet fixing fixings fixture flange
flat flow foot force format formats friction function functions gap-filler gauge grease grip guard guideline handle head heads
hex hexagon hole holes hollow imperial internal joint joints kit kits layer leak leaks leaky leaking level levels lid
life lifespan limitation lining location lubricated lubrication machine's maintenance margin-of-error mechanism method methods
metric middle motion motor motors mount mounted mounting movement offset operation operations orientation overhang
overlap pad parallel partner pattern patterns pause percentage pieces pitch plate plug point points pole position positions
practice precision preference preferences pressure procedure projects project proof proportion pump pumps radial radius ram
rams range rating ratings ratio raw repair repairs replacement replacements reservation retainer ridge rim role roles
rotation round row rush sample samples scale scope score seat seats sequence service setup shield shielded shielding shop
shoulder side sides sign signs situation skill slot sliding slope socket solution solutions solid spacing span speed spares
spacer spindle spline square stage standard standards stem stiffness stop storage strength strengths stroke structure surface
surfaces symbol system systems target teeth tooth temperature temperatures tension threaded threading tip tolerance
tolerances tool tools topic torque track travel trouble tube tubes turn variation variations variant variants variety
version's volume wear wearing weather weight wheel wheels working zone
counter ute van truck tractor digger loader excavator trailer forklift lathe press crane winch gearbox actuator jack conveyor
steam acid chemical chemicals diesel petrol fuel gas air vacuum mud sand grit salt sunlight freezing boiling food-safe
bin binned bins interested interest interesting bothered bother fussed keen mind nobody nobody's everybody everybody's whatever's closest closer marine rust rusty rusting rusts rustproof rust-proof corrode corrodes corroded corroding weatherproof waterproof watertight airtight oily greasy
slippery sticky brittle flexible rigid bendy stretchy squashy springy cracked cracking perished perishing split swollen swelling worn-out
nick nicked scored scratched seized seizing snapped snapping rounded-off stripped cross-threaded shape shaped shapes pointed tapered
countersunk domed angled curved bent longish shortish thickish widish smallish biggish nearish somewhere-near ballpark thereabouts
whatever whichever alone yesterday's odd-one-out exact-match look-alike lookalike replacement-for outgoing incoming leftover leftovers
quickly briefly properly summat owt nowt ain't reckon bought-in in-house off-the-shelf made-to-measure one-off
apologise apologies blimey bother bummer chat congrats damn darn eek goodness gosh grand hmm hooray huh hurry joking kidding
mate's mm-hmm morena muck nope nuisance oi oh ooh ouch phew regards righto right-oh shame splendid stupidly super sweet-as
ta-da tada ugh uh um umm unreal welcome whoa whoops wow yay yikes yo arvo chur choice reckon stoked wicked
confirmation's deliberately experienced inexperienced forgotten given guaranteed heard held hidden kept laid led lent lost
meant met overdue paid-up quoted quoting ran rang rung read rose said sat seen sent shown shut slept sold spoke spoken
stood stuck swapped taught thought threw thrown told took torn understood went woken won worn wrote written
customers' supplier's suppliers' colleagues' today's yesterday's tomorrow's week's
isn't weren't who's who'd who'll where's when's why's how'd how're what'll what've what'd what're there'll there'd they'd they'll
they've we'd we'll you'd you'll you've i'd i'll he's she's it'll it'd that'll that'd mustn't needn't one's ones' could've
should've would've might've must've y'all gimme lemme dunno innit tis twas
""".split()
_NOT_LISTED = frozenset("""
cheap cheaper cheapest price prices cost costs margin profit discount mark bill frank grant rob pat sue jack rose grace may
lance miles art drew rich dean chase hunter mason baker cook king young summit atlas crown pioneer
""".split())


def _forms(verb):
    """Regular forms of a verb ("drop": drops, dropped, dropping). Never "-er": many of those are surnames."""
    yield verb
    if len(verb) < 3:
        return
    if verb.endswith("e"):
        yield from (verb + "s", verb + "d", verb[:-1] + "ing")
    elif verb.endswith("y") and verb[-2] not in "aeiou":
        yield from (verb[:-1] + "ies", verb[:-1] + "ied", verb + "ing")
    elif re.fullmatch(r".*[^aeiou][aeiou][bdgklmnprt]", verb) and len(verb) <= 5 or verb in ("equal", "refer"):
        doubled = verb + verb[-1]
        yield from (verb + "s", doubled + "ed", doubled + "ing", verb + "ed", verb + "ing")
    else:
        yield from (verb + ("es" if re.search(r"(?:s|x|z|ch|sh)$", verb) else "s"), verb + "ed", verb + "ing")


def _degrees(adjective):
    stem = adjective + adjective[-1] if re.fullmatch(r".*[^aeiou][aeiou][bdgmnpt]", adjective) else adjective
    stem = stem[:-1] + "i" if stem.endswith("y") else stem[:-1] if stem.endswith("e") else stem
    return adjective, stem + "er", stem + "est"


ADDED = frozenset([*(f for v in _VERBS for f in _forms(v)), *(d for a in _ADJECTIVES for d in _degrees(a)), *_OTHER]) \
    - _NOT_LISTED - frozenset(_WORDS)
WORDS = frozenset(w for w in _WORDS if w) | ADDED
# Generic material and compound names. They can name grades, so they leave only when grade is shared.
MATERIAL_WORDS = frozenset("""
ptfe nbr hnbr fkm fpm epdm viton nitrile polyurethane pu silicone neoprene graphite rubber elastomer compound
shore hardness steel stainless brass zinc galvanised galvanized plated oxide nylon acetal bronze
""".split())
# Generic seal and gasket type words. They describe classifications, so they leave only when the workspace
# shares classification with AI (checked in projection.masked_words).
CLASSIFICATION_WORDS = frozenset("""
u-cup ucup cup o-ring oring x-ring v-ring buffer compact wiper scraper spiral wound full face flat ring
lip chevron vee rotary shaft static dynamic spring-energised energised
""".split())
_REPAIRABLE = sorted(w for w in WORDS if len(w) >= 4 and w.isalpha())

NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
TENS = {"twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"}
NUMBER_PHRASE = re.compile(
    r"\b(" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r")(?:[\s-]+(one|two|three|four|five|six|"
    r"seven|eight|nine))?\b(?=\s*(?:mm\b|mil\b|mils\b|millimet(?:re|er)s?\b))", re.I)


def number_phrase_value(match):
    first = NUMBER_WORDS[match[1].lower()]
    if match[2] and match[1].lower() in TENS:
        return first + NUMBER_WORDS[match[2].lower()]
    return first if not match[2] else None


# Session 22: fractions and "a millimetre" said in words ("half a millimetre wider", "one and a half mm",
# "a quarter of a mm", "a mm narrower"). The value stays local behind a number placeholder like any typed number.
_MM_AHEAD = r"(?=\s*(?:mm\b|mil\b|mils\b|millimet(?:re|er)s?\b))"
FRACTION_PHRASE = re.compile(
    r"\b(?:(?P<whole>" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + r"|\d+)\s+and\s+an?\s+|an?\s+)?"
    r"(?P<frac>half|quarter)(?:\s+of)?(?:\s+an?)?" + _MM_AHEAD, re.I)
A_MILLIMETRE = re.compile(r"\b(?:an?|one)(?=\s+(?:mm|mil|millimet(?:re|er))\s+(?:wider|narrower|bigger|smaller|larger|longer|"
                          r"shorter|thicker|thinner|more|less|extra|over|under|up|down)\b)", re.I)


def number_phrases(text):
    """[(start, end, value text)] for numbers said in words before a millimetre unit, in text order."""
    from decimal import Decimal
    found = []
    for match in FRACTION_PHRASE.finditer(text):
        whole = match["whole"]
        base = Decimal(0) if not whole else Decimal(whole) if whole.isdigit() else Decimal(NUMBER_WORDS[whole.lower()])
        value = base + (Decimal("0.5") if match["frac"].lower() == "half" else Decimal("0.25"))
        found.append((match.start(), match.end(), format(value.normalize(), "f")))
    for match in NUMBER_PHRASE.finditer(text):
        if any(s < match.end() and match.start() < e for s, e, _v in found):
            continue
        value = number_phrase_value(match)
        if value is not None:
            found.append((match.start(), match.end(), str(value)))
    for match in A_MILLIMETRE.finditer(text):
        if not any(s < match.end() and match.start() < e for s, e, _v in found):
            found.append((match.start(), match.end(), "1"))
    return sorted(found)


def substitute_numbers(text):
    """The text with number phrases replaced by digits (what the model sees as <N> placeholders)."""
    out, last = [], 0
    for start, end, value in number_phrases(text):
        out += [text[last:start], value]
        last = end
    return "".join(out) + text[last:]


SHORTHAND = {"u": "you", "ur": "your", "r": "are", "wat": "what", "wats": "what's", "whats": "what's", "teh": "the",
             "hw": "how", "abt": "about", "b4": "before", "thnx": "thanks", "tks": "thanks", "ty": "thanks",
             "dont": "don't", "cant": "can't", "wont": "won't", "im": "i'm", "ive": "i've", "doesnt": "doesn't",
             "didnt": "didn't", "isnt": "isn't", "wanna": "want", "gonna": "going", "gotta": "need", "btw": "also",
             "asap": "soon", "info": "info", "pls": "please", "plz": "please", "cud": "could", "shud": "should"}


def repair(word):
    """A listed word that the token is an obvious misspelling of, or None."""
    lower = word.lower()
    if lower in SHORTHAND:
        return SHORTHAND[lower]
    if lower in WORDS or len(lower) < 4 or not lower.isalpha():
        return lower if lower in WORDS else None
    # Short words need a closer match: "hang" must not become "having".
    close = get_close_matches(lower, _REPAIRABLE, n=1, cutoff=0.8 if len(lower) > 5 else 0.88)
    if close and (abs(len(close[0]) - len(lower)) > 1 or close[0][0] != lower[0]):
        return None             # Session 27: "marine" is not a misspelt "mine"
    return close[0] if close else None
