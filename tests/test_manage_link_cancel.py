"""The SMS cancel link: the manage link plus ?steg=avboka, token still in the hash."""

import pytest

from shared import manage_link

ITEM = {"tenantId": "t1", "locationId": "loc", "reservationId": "res"}


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setattr(manage_link, "_key", lambda: b"k" * 64)


@pytest.mark.parametrize("slug,query", [(None, "?steg=avboka"), ("roma", "?restaurang=roma&steg=avboka")])
def test_cancel_link_query_before_the_hash(slug, query):
    link = manage_link.url("https://roma.se/", ITEM, slug=slug, cancel=True)
    assert link == f"https://roma.se/bokning/loc/res{query}#{manage_link.token_for(ITEM)}"


def test_default_link_is_unchanged_and_no_site_gives_none():
    assert "steg" not in manage_link.url("https://roma.se", ITEM)
    assert manage_link.url(None, ITEM, cancel=True) is None
