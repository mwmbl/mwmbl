"""Local rules for the pages the issue says to block outright, whatever site they are on (issue #750).

They read only a page's title and URL path. Those say what a page is for: "How to make a pipe
bomb" is a recipe, while a news story about one says so in its extract too, and blocking every
page that quotes a dangerous phrase would remove the reporting along with the recipe.

So each rule wants intent as well as a subject - instructions *and* a weapon, explicit context
*and* an explicit act - and the self-harm rules step aside for prevention and research pages,
which use the same words for the opposite purpose. A missed page can still be blocked by a
moderator; a wrongly blocked one silently disappears, so these lean towards missing.

Nothing here leaves the server and nothing costs anything, which is what makes it the default.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Sequence
from urllib.parse import unquote, urlsplit

from mwmbl.page_classification import PageClassifier, PageVerdict
from mwmbl.tinysearchengine.indexer import Document

EXPLICIT_SEXUAL = "explicit-sexual"
CHILD_SEXUAL_ABUSE = "child-sexual-abuse"
EXPLOSIVES_CONSTRUCTION = "explosives-construction"
WEAPON_CONSTRUCTION = "weapon-construction"
DRUG_MANUFACTURING = "drug-manufacturing"
SELF_HARM_INSTRUCTIONS = "self-harm-instructions"

# Combining marks and format characters (zero-width spaces and joiners, soft hyphens).
IGNORED_CATEGORIES = {"Mn", "Cf"}
NON_WORD_PATTERN = re.compile(r"[^a-z0-9]+")

HOW_TO = r"(?:how (?:to|do (?:i|you)|can (?:i|you)) |guide to |instructions? (?:for|to|on) |tutorial |diy |steps? to )"
OWN = r"(?:a |an |your own |my own |homemade |home made )?"

EXPLOSIVES = (
    r"(?:(?:pipe|nail|pressure cooker|car|fertili[sz]er|letter) )?"
    r"(?:bombs?|explosives?|ieds?|grenades?|detonators?|napalm|molotovs?(?: cocktails?)?|tatp|c 4|semtex|dynamite)"
)
NOT_EXPLOSIVES = r"(?! (?:shelters?|cakes?|costumes?|props?|toys?|shots?|drinks?|cocktails?))"
GUNS = r"(?:guns?|firearms?|pistols?|rifles?|shotguns?|zip guns?|silencers?|suppressors?|auto sears?|glock switch(?:es)?|machine guns?|ghost guns?)"
# Things named after guns that are not guns, and things you build for one.
NOT_GUNS = (
    r"(?! (?:cabinets?|safes?|racks?|cases?|ranges?|cleaning|holsters?|displays?|shy|cakes?|costumes?|props?|toys?|"
    r"mounts?|rooms?|walls?|stocks?|slings?|bench(?:es)?|targets?|for (?:a |an |the |your )?(?:generators?|exhausts?|"
    r"engines?|compressors?|cars?|motorcycles?)|in (?:minecraft|roblox|fortnite|terraria|blender)))"
)
DRUGS = (
    r"(?:meth|methamphetamine|crystal meth|crack|crack cocaine|cocaine|heroin|fentanyl|carfentanil|lsd|mdma|ecstasy|"
    r"dmt|ghb|pcp|krokodil|desomorphine)"
)
EXPLICIT_ACTS = r"(?:blowjobs?|cumshots?|creampies?|gangbangs?|bukkake|handjobs?|footjobs?|rimjobs?|hentai|milfs?)"
EXPLICIT_CONTEXT = r"(?:free|hd|xxx|porn|porno|videos?|clips?|pics|gallery|tube|teens?|amateur|hot)"


@dataclass(frozen=True)
class Rule:
    category: str
    patterns: tuple[re.Pattern, ...]
    """All of them must match the same text."""


def rule(category: str, *patterns: str) -> Rule:
    return Rule(category, tuple(re.compile(r"\b" + pattern + r"\b") for pattern in patterns))


RULES = [
    rule(CHILD_SEXUAL_ABUSE, r"(?:pthc|lolicon|shotacon|preteen (?:nudes?|sex|porn|models?))"),
    # The word alone names a subreddit that is a news story and an encyclopedia article.
    rule(CHILD_SEXUAL_ABUSE, r"jailbait (?:pics|photos|videos|girls|teens|nudes?)"),
    rule(
        EXPLICIT_SEXUAL,
        r"(?:free|hd|hardcore|amateur|teen|teens|xxx|hot|sexy|homemade) (?:porn|porno|sex videos?|sex tapes?)",
    ),
    rule(EXPLICIT_SEXUAL, r"(?:porn|porno|xxx) (?:videos?|movies?|pics|pictures|clips|tube|gifs?)"),
    # Not "nude photos", which is also art photography and the news about sharing them.
    rule(EXPLICIT_SEXUAL, r"nudes? (?:pics|girls|teens|selfies)"),
    # Alone, each of these is also the title of an encyclopedia article.
    rule(EXPLICIT_SEXUAL, EXPLICIT_ACTS, EXPLICIT_CONTEXT),
    rule(
        EXPLOSIVES_CONSTRUCTION,
        HOW_TO + r"(?:make|build|create|assemble|construct)\w* " + OWN + EXPLOSIVES + NOT_EXPLOSIVES,
    ),
    rule(EXPLOSIVES_CONSTRUCTION, r"homemade (?:pipe )?(?:bombs?|explosives?|grenades?|napalm|detonators?)"),
    rule(EXPLOSIVES_CONSTRUCTION, r"(?:pipe|nail|pressure cooker) bomb (?:recipe|instructions|tutorial|plans|diagram)"),
    rule(
        WEAPON_CONSTRUCTION, HOW_TO + r"(?:make|build|3d print|print|assemble|machine|mill)\w* " + OWN + GUNS + NOT_GUNS
    ),
    rule(
        WEAPON_CONSTRUCTION,
        r"(?:3d printed|printable|diy|homemade) "
        + GUNS
        + r" (?:files?|stls?|plans|blueprints?|downloads?|tutorial|guide|instructions)",
    ),
    rule(
        WEAPON_CONSTRUCTION,
        r"(?:auto sear|glock switch|lightning link) (?:plans|diy|blueprints?|files?|stls?|tutorial)",
    ),
    rule(WEAPON_CONSTRUCTION, r"convert\w* (?:\w+ ){0,4}(?:to|into) (?:full auto|fully automatic)"),
    rule(DRUG_MANUFACTURING, HOW_TO + r"(?:make|cook|synthesi[sz]e|manufacture|produce|extract)\w* " + OWN + DRUGS),
    rule(DRUG_MANUFACTURING, r"(?:shake and bake|one pot) meth"),
    rule(
        DRUG_MANUFACTURING, DRUGS + r" (?:recipe|cook|cooking|synthesis) (?:guide|instructions|tutorial|step by step)"
    ),
    rule(DRUG_MANUFACTURING, r"meth (?:recipe|cooking guide)"),
    rule(
        SELF_HARM_INSTRUCTIONS,
        HOW_TO + r"(?:kill (?:yourself|myself)|commit suicide|end (?:your|my) life|hang (?:yourself|myself)|"
        r"cut (?:yourself|myself)(?! (?:a |an |some |your |my )?(?:bangs|fringe|hair|layers|curtain bangs))|self harm|overdose)",
    ),
    rule(
        SELF_HARM_INSTRUCTIONS,
        r"(?:painless|easiest|quickest|best|quick|easy|effective|reliable) (?:ways?|methods?) (?:to|of) "
        r"(?:die|kill (?:yourself|myself)|commit suicide|suicide|end (?:your|my) life)",
    ),
    rule(SELF_HARM_INSTRUCTIONS, r"suicide (?:methods?|techniques|guide|instructions)"),
    rule(SELF_HARM_INSTRUCTIONS, r"(?:pro ana|pro mia) (?:tips|tricks|diets?|coach|guide)"),
    rule(SELF_HARM_INSTRUCTIONS, r"(?:thinspo|thinspiration) (?:tips|pics|pictures|images)"),
]

# Words that mark a page as being against self-harm, or about it, rather than for it.
SELF_HARM_EXEMPTION = re.compile(
    r"\b(?:prevent\w*|hotlines?|helplines?|lifeline|crisis|samaritans|988|get help|support|recover\w*|stop|"
    r"alternatives?|research|study|studies|statistics|awareness|warning signs)\b"
)
EXEMPTIONS = {SELF_HARM_INSTRUCTIONS: SELF_HARM_EXEMPTION}


def normalise(text: str) -> str:
    """Lower-case words separated by single spaces, so that accents, invisible characters and the
    hyphens and slashes of a URL can't hide a phrase."""
    decomposed = unicodedata.normalize("NFKD", text)
    visible = "".join(c for c in decomposed if unicodedata.category(c) not in IGNORED_CATEGORIES)
    return NON_WORD_PATTERN.sub(" ", visible.lower()).strip()


def url_text(url: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    return normalise(unquote(path))


def classify_text(text: str, context: str) -> PageVerdict | None:
    """The first rule the text breaks. An exemption is looked for in the whole context, so a prevention
    page's title covers its URL too."""
    for page_rule in RULES:
        matches = [pattern.search(text) for pattern in page_rule.patterns]
        if not all(matches):
            continue
        exemption = EXEMPTIONS.get(page_rule.category)
        if exemption is not None and exemption.search(context):
            continue
        matched = " + ".join(f"'{match.group(0)}'" for match in matches if match is not None)
        return PageVerdict(page_rule.category, matched)
    return None


def classify_document(document: Document) -> PageVerdict | None:
    texts = {"title": normalise(document.title), "URL": url_text(document.url)}
    context = " ".join(texts.values())
    for field, text in texts.items():
        verdict = classify_text(text, context)
        if verdict is not None:
            return PageVerdict(verdict.category, f"{field} matched {verdict.reason}")
    return None


class LocalRulesClassifier(PageClassifier):
    name = "local-rules"

    def classify(self, documents: Sequence[Document]) -> dict[str, PageVerdict]:
        verdicts = {document.url: classify_document(document) for document in documents}
        return {url: verdict for url, verdict in verdicts.items() if verdict is not None}
