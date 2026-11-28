"""Image keys from the menu image upload (``GET /menu-images/presigned-url``).

A stored ``imageKey`` must be one uploaded for THIS location of THIS tenant,
so a tenant can't point its dishes at another tenant's photos. The rule is
the prefix pre-signed-url writes under (the same as manage-menu's
``_require_own_image``), not the strict uuid shape, so a key copied from an
older regular menu item still passes. That includes the two pre-tenant
shapes, ``locations/{locationId}/`` (until 2026-09-16) and
``menu-images/locations/{locationId}/`` (until 2026-10-09), which regular
items may still carry: location ids are unique and the caller has already
proved the token's tenant owns the location, so those prefixes still hold
only this location's images.

Frontends build the image URL as ``{base}/{imageKey}`` without encoding, so
the rest of the key is limited to plain path characters: ``%``, ``?``,
``#``, ``\\`` and the like could make the browser fetch a different object
(``%2e%2e`` resolves as ``..``) or hide the real extension.
"""

import re

MAX_KEY_LENGTH = 512
# After the prefix: plain path characters only, no empty or dot segments,
# ending in an image extension (any letter case for older uploads).
_REST = re.compile(r"(?:[A-Za-z0-9_-][A-Za-z0-9._-]*/)*[A-Za-z0-9_-][A-Za-z0-9._-]*"
                   r"\.(?:avif|jpg|jpeg|png|webp)\Z", re.IGNORECASE)
_SAFE_PATH = re.compile(r"[A-Za-z0-9._/-]+\Z")
_ERROR = "imageKey must be an image uploaded for this location"


def prefix(tenant_id, location_id):
    return f"menu-images/{tenant_id}/locations/{location_id}/"


def legacy_prefixes(location_id):
    """The key prefixes pre-signed-url used before tenants (until 2026-10-09)."""
    return (f"menu-images/locations/{location_id}/", f"locations/{location_id}/")


def safe_path(key):
    """True when `key` holds only plain path characters and no `..`, so
    pasting it into a URL can't leave the prefix it starts with."""
    return isinstance(key, str) and bool(_SAFE_PATH.match(key)) and ".." not in key


def own_image_key(key, tenant_id, location_id):
    """The key when it is this location's own image, None for null or "".
    ValueError otherwise."""
    if key is None or key == "":
        return None
    if not isinstance(tenant_id, str) or not tenant_id or not isinstance(location_id, str) or not location_id:
        raise ValueError(_ERROR)
    if not isinstance(key, str) or len(key) > MAX_KEY_LENGTH or not safe_path(key):
        raise ValueError(_ERROR)
    for own in (prefix(tenant_id, location_id), *legacy_prefixes(location_id)):
        if key.startswith(own) and _REST.match(key, len(own)):
            return key
    raise ValueError(_ERROR)
