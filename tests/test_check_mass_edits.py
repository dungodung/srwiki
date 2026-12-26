import importlib.util
import pathlib
import sys
import types

import pytest


@pytest.fixture
def check_mass_edits(monkeypatch):
    # The cron script imports pymysql at module level; it isn't needed here.
    monkeypatch.setitem(sys.modules, "pymysql", sys.modules.get("pymysql") or types.ModuleType("pymysql"))
    path = pathlib.Path(__file__).resolve().parent.parent / "cron" / "check_mass_edits.py"
    spec = importlib.util.spec_from_file_location("check_mass_edits", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_contributions_url_uses_underscores(check_mass_edits):
    assert check_mass_edits.contributions_url("Radun Balšić") == (
        "https://sr.wikipedia.org/wiki/Посебно:Доприноси/Radun_Balšić"
    )


def test_contributions_url_escapes_url_breaking_characters(check_mass_edits):
    assert check_mass_edits.contributions_url("A&B?x #1") == (
        "https://sr.wikipedia.org/wiki/Посебно:Доприноси/A%26B%3Fx_%231"
    )
