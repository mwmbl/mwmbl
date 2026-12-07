import importlib
import json
import os
from pathlib import Path

from mwmbl.tinysearchengine.indexer import Document, TinyIndex


def test_beta_serves_the_development_index(monkeypatch):
    monkeypatch.setenv("DJANGO_SECRET_KEY", "test")
    prod = importlib.import_module("mwmbl.settings_prod")
    beta = importlib.import_module("mwmbl.settings_beta")

    beta_index_path = os.path.normpath(f"{beta.DATA_PATH}/{beta.INDEX_NAME}")
    assert beta_index_path == "/app/devdata/index-v2.tinysearch"
    assert beta_index_path != os.path.normpath(f"{prod.DATA_PATH}/{prod.INDEX_NAME}")

    development_index = TinyIndex(item_factory=Document, index_path="devdata/index-v2.tinysearch")
    assert development_index.num_pages == beta.NUM_PAGES


def test_beta_app_json_has_production_healthchecks_and_no_cron():
    # Beta deploys the production image with app.beta.json, which must not run production's
    # crons: they would upload Staan copies twice and dump beta's development index.
    repository = Path(__file__).parent.parent
    production = json.loads((repository / "app.json").read_text())
    beta = json.loads((repository / "app.beta.json").read_text())

    assert "cron" not in beta
    assert beta["healthchecks"] == production["healthchecks"]
