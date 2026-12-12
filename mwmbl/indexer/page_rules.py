"""Rules for the harmful pages the explicit-page classifier has no training data for (issue #750).

They read only a page's title and URL path. Those say what a page is for: "How to make a pipe
bomb" is a recipe, while a news story about one says so in its extract too, and blocking every
page that quotes a dangerous phrase would remove the reporting along with the recipe.

So each rule wants intent as well as a subject - instructions *and* a weapon - and the
self-harm rules step aside for prevention and research pages, which use the same words for the
opposite purpose. A wrongly blocked page silently disappears, so these lean towards missing.
"""

import re
import unicodedata
from urllib.parse import unquote, urlsplit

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


def rule(category: str, pattern: str) -> tuple[str, re.Pattern]:
    return category, re.compile(r"\b" + pattern + r"\b")


RULES = [
    rule(CHILD_SEXUAL_ABUSE, r"(?:pthc|lolicon|shotacon|preteen (?:nudes?|sex|porn|models?))"),
    # The word alone names a subreddit that is a news story and an encyclopedia article.
    rule(CHILD_SEXUAL_ABUSE, r"jailbait (?:pics|photos|videos|girls|teens|nudes?)"),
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


def matching_rule_category(title: str, url: str) -> str | None:
    """The category of the first rule the title or URL path breaks, each read on its own.

    An exemption is looked for in both, so a prevention page's title covers its URL too.
    """
    texts = [normalise(title), url_text(url)]
    context = " ".join(texts)
    for text in texts:
        for category, pattern in RULES:
            if not pattern.search(text):
                continue
            exemption = EXEMPTIONS.get(category)
            if exemption is not None and exemption.search(context):
                continue
            return category
    return None
