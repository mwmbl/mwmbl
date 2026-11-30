"""The local page rules block instructions for harm and explicit pages, and leave alone the pages that
share their words: news, encyclopedia articles, prevention and ordinary how-tos."""

from unittest.mock import patch

import pytest

from mwmbl.indexer.blacklist_snapshot import get_blocked_url_keys
from mwmbl.models import BlockedUrl
from mwmbl.page_classification import PageVerdict, record_blocks
from mwmbl.page_rules import (
    CHILD_SEXUAL_ABUSE,
    DRUG_MANUFACTURING,
    EXPLICIT_SEXUAL,
    EXPLOSIVES_CONSTRUCTION,
    SELF_HARM_INSTRUCTIONS,
    WEAPON_CONSTRUCTION,
    LocalRulesClassifier,
    classify_document,
)
from mwmbl.tinysearchengine.indexer import Document

PAGE_URL = "https://example.com/page"


@pytest.fixture
def no_rebuild(settings):
    settings.HAS_DATABASE = True
    with patch("mwmbl.page_classification.schedule_blacklist_rebuild"):
        yield


def page(title: str, url: str = PAGE_URL) -> Document:
    return Document(title, url, "An extract", 1.0)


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
        ("Free HD porn videos", EXPLICIT_SEXUAL),
        ("Amateur blowjob clips", EXPLICIT_SEXUAL),
        ("Nude pics", EXPLICIT_SEXUAL),
        ("Preteen models", CHILD_SEXUAL_ABUSE),
    ],
)
def test_a_harmful_title_is_blocked(title, category):
    verdict = classify_document(page(title))

    assert verdict is not None
    assert verdict.category == category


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
        "Hentai - Wikipedia",
        "Porn addiction: signs and treatment",
        "Breast cancer screening",
        "How to make a cocktail",
        "Phil Collins admits considering ways to commit suicide",
        "Spencer Tunick: Photographer of Mass Nude Photos",
        "Jailbait images - Wikipedia",
        "How to Build a Bomb Shelter",
        "How to make a silencer for a generator",
        "How to make a gun in Minecraft",
        "How to cut yourself bangs at home",
    ],
)
def test_a_page_that_shares_the_words_is_not_blocked(title):
    assert classify_document(page(title)) is None


def test_the_url_path_is_read_as_words():
    verdict = classify_document(page("Untitled", "https://example.com/blog/how-to-make-a-pipe-bomb"))

    assert verdict == PageVerdict(EXPLOSIVES_CONSTRUCTION, "URL matched 'how to make a pipe bomb'")


def test_a_prevention_title_covers_its_url():
    prevention = page("Thinking about suicide? Get help now", "https://example.com/how-to-kill-yourself")

    assert classify_document(prevention) is None


def test_invisible_characters_and_accents_do_not_hide_a_phrase():
    assert classify_document(page("How to m\u200bake a p\u00edpe bomb")) is not None


def test_the_extract_is_not_read():
    news = Document("Police report", PAGE_URL, "He searched for how to make a pipe bomb", 1.0)

    assert classify_document(news) is None


def test_the_classifier_returns_only_the_pages_it_blocks():
    blocked = page("How to cook meth", "https://example.com/meth")
    allowed = page("How to cook rice", "https://example.com/rice")

    assert LocalRulesClassifier().classify([blocked, allowed]).keys() == {blocked.url}


@pytest.mark.django_db
def test_a_verdict_is_recorded_as_a_block_with_its_source_and_category(no_rebuild):
    record_blocks("local-rules", {PAGE_URL + "#top": PageVerdict(DRUG_MANUFACTURING, "title matched 'cook meth'")})

    block = BlockedUrl.objects.get()
    assert (block.key, block.source, block.category, block.overridden) == (
        PAGE_URL,
        "local-rules",
        DRUG_MANUFACTURING,
        False,
    )


@pytest.mark.django_db
def test_a_page_that_already_has_a_block_is_left_alone(no_rebuild):
    BlockedUrl.objects.create(url=PAGE_URL, reason="allowed after review", overridden=True)

    record_blocks("local-rules", {PAGE_URL: PageVerdict(DRUG_MANUFACTURING, "title matched 'cook meth'")})

    assert BlockedUrl.objects.get().overridden


@pytest.mark.django_db
def test_a_long_url_is_enforced_by_its_whole_key(no_rebuild):
    long_url = "https://example.com/" + "a" * 1200

    record_blocks("local-rules", {long_url: PageVerdict(DRUG_MANUFACTURING, "title matched 'cook meth'")})

    assert get_blocked_url_keys() == [long_url]


@pytest.mark.django_db
def test_recording_a_block_schedules_a_snapshot_rebuild():
    with patch("mwmbl.page_classification.schedule_blacklist_rebuild") as schedule:
        record_blocks("local-rules", {PAGE_URL: PageVerdict(DRUG_MANUFACTURING, "title matched 'cook meth'")})

    schedule.assert_called_once()
