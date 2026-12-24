"""Strict check for an address a guest types in, so a typo is answered at the
field and never reaches SES (which refuses it later, when nobody can fix it).

Only for new input: stored addresses are read with marketing.valid_email."""

import re

# ASCII dot-atom local part: no leading, trailing or double dot.
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
# A domain label: 1-63 characters, no hyphen at either end. An å/ä/ö domain has
# to be written in punycode (xn--).
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_ADDRESS = re.compile(
    rf"(?=[^@]{{1,64}}@){_ATOM}(?:\.{_ATOM})*@(?:{_LABEL}\.)+(?:[A-Za-z]{{2,63}}|[Xx][Nn]--{_LABEL})")


def is_valid(value) -> bool:
    if not isinstance(value, str):
        return False
    value = value.strip()
    return len(value) <= 254 and bool(_ADDRESS.fullmatch(value))
