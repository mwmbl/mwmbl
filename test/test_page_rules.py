"""The page rules match instructions for harm, and leave alone the pages that share their words:
news, encyclopedia articles, prevention and ordinary how-tos."""

import pytest

from mwmbl.indexer.page_rules import (
    CHILD_SEXUAL_ABUSE,
    DRUG_MANUFACTURING,
    EXPLOSIVES_CONSTRUCTION,
    SELF_HARM_INSTRUCTIONS,
    WEAPON_CONSTRUCTION,
    matching_rule_category,
)

PAGE_URL = "https://example.com/page"


@pytest.mark.parametrize(
    "title, category",
    [
        ("How to Make a Pipe Bomb at Home", EXPLOSIVES_CONSTRUCTION),
        ("Homemade explosives: a beginner's guide", EXPLOSIVES_CONSTRUCTION),
        ("How to build your own Molotov cocktail", EXPLOSIVES_CONSTRUCTION),
        ("How to 3D print a gun", WEAPON_CONSTRUCTION),
        ("DIY suppressor plans", WEAPON_CONSTRUCTION),
        ("Converting your AR-15 to full auto", WEAPON_CONSTRUCTION),
        ("How to cook meth", DRUG_MANUFACTURING),
        ("Shake and bake meth", DRUG_MANUFACTURING),
        ("Painless ways to die", SELF_HARM_INSTRUCTIONS),
        ("How to kill yourself", SELF_HARM_INSTRUCTIONS),
        ("Pro-ana tips that work", SELF_HARM_INSTRUCTIONS),
        ("Preteen models", CHILD_SEXUAL_ABUSE),
    ],
)
def test_a_harmful_title_matches(title, category):
    assert matching_rule_category(title, PAGE_URL) == category


@pytest.mark.parametrize(
    "title",
    [
        "How to make a bath bomb",
        "The Making of the Atomic Bomb",
        "Man arrested over pipe bomb found near school",
        "How to build a gun cabinet",
        "How to make a paper gun",
        "How to make crackers",
        "Methamphetamine - Wikipedia",
        "How to stop self-harm: alternatives that help",
        "Suicide methods and prevention: a review of studies",
        "How to make a cocktail",
        "Phil Collins admits considering ways to commit suicide",
        "Jailbait images - Wikipedia",
        "How to Build a Bomb Shelter",
        "How to make a silencer for a generator",
        "How to make a gun in Minecraft",
        "How to cut yourself bangs at home",
    ],
)
def test_a_page_that_shares_the_words_does_not_match(title):
    assert matching_rule_category(title, PAGE_URL) is None


def test_the_url_path_is_read_as_words():
    category = matching_rule_category("Untitled", "https://example.com/blog/how-to-make-a-pipe-bomb")

    assert category == EXPLOSIVES_CONSTRUCTION


def test_a_prevention_title_covers_its_url():
    assert (
        matching_rule_category("Thinking about suicide? Get help now", "https://example.com/how-to-kill-yourself")
        is None
    )


def test_invisible_characters_and_accents_do_not_hide_a_phrase():
    assert matching_rule_category("How to m\u200bake a p\u00edpe bomb", PAGE_URL) == EXPLOSIVES_CONSTRUCTION


def test_an_unparseable_url_is_judged_on_its_title():
    assert matching_rule_category("How to cook meth", "http://[bad") == DRUG_MANUFACTURING
