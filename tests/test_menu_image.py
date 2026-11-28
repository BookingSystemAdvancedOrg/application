"""shared/menu_image.py own_image_key: a stored imageKey must be this
tenant's own menu image for this location."""

import pytest

from shared.menu_image import own_image_key

T, L = "tenant-a", "loc-1"
OWN = f"menu-images/{T}/locations/{L}/"


@pytest.mark.parametrize("key", [
    OWN + "menu/0b7f6c1e-3a8d-4c1b-9f2e-5d6a7b8c9d0e.webp",
    OWN + "menu/x.avif", OWN + "menu/x.jpg", OWN + "menu/x.jpeg", OWN + "menu/x.png",
    OWN + "lax.JPG",  # legacy key shape from the regular menu
    f"menu-images/locations/{L}/menu/abc.jpg",  # pre-tenant upload (until 2026-10-09)
    f"locations/{L}/menu/abc.webp",  # first upload shape (until 2026-09-16)
])
def test_own_keys_pass(key):
    assert own_image_key(key, T, L) == key


@pytest.mark.parametrize("key", [None, ""])
def test_no_image_is_none(key):
    assert own_image_key(key, T, L) is None


@pytest.mark.parametrize("key", [
    f"menu-images/tenant-b/locations/{L}/menu/x.webp",
    f"menu-images/{T}/locations/loc-2/menu/x.webp",
    f"menu-images/{T}/locations/{L}1/menu/x.webp",  # a location whose id starts the same
    OWN + "../loc-2/menu/x.webp",
    OWN + "menu/x.gif", OWN + "menu/x.webp.exe", OWN + "menu/x",
    OWN + "a" * (512 - len(OWN) - 4) + ".webp",  # 513 characters
    "/" + OWN + "menu/x.webp",
    f"menu-images/locations/loc-2/menu/x.jpg",  # another location's pre-tenant upload
    f"locations/loc-2/menu/x.jpg",
    f"menu-images/locations/{L}1/menu/x.jpg",
    # percent-encoded dot segments: the browser resolves them as ..
    OWN + "%2e%2e/%2E%2e/%2e%2e/OTHER/locations/L9/menu/x.jpg",
    OWN + ".%2e/x.jpg", OWN + "%2e./x.jpg",
    # the real file hides behind a query or fragment
    OWN + "a.html#.png", OWN + "menu/x.jpg?.png",
    OWN + "menu\\..\\x.jpg", OWN + "menu\\x.jpg",
    OWN + "menu/ x.jpg", OWN + "menu//x.jpg", OWN + "./menu/x.jpg", OWN + "menu/.jpg",
    OWN + "menu/x.jpg\n",
    123, 1.5, True, ["x"], {"key": "x"},
])
def test_foreign_or_malformed_keys_raise(key):
    with pytest.raises(ValueError):
        own_image_key(key, T, L)


def test_exactly_512_characters_pass():
    key = OWN + "a" * (512 - len(OWN) - 5) + ".webp"
    assert len(key) == 512 and own_image_key(key, T, L) == key


@pytest.mark.parametrize("tenant, location", [(None, L), (T, None), ("", L), (T, "")])
def test_a_key_needs_a_tenant_and_location(tenant, location):
    with pytest.raises(ValueError):
        own_image_key(OWN + "menu/x.webp", tenant, location)
    assert own_image_key(None, tenant, location) is None
