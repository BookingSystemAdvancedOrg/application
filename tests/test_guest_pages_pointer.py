"""Guest-facing HTML pages served by Lambdas never change the pointer: no
cursor:pointer anywhere, and one global rule keeps the regular arrow."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "functions"
RULE = "cursor:default!important"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"ptr_{name.replace('-', '_')}", ROOT / name / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", ["marketing-public", "get-reservation"])
def test_page_templates_keep_the_regular_pointer(name):
    module = _load(name)
    body = module._html(200, "Titel", "<p>text</p>")["body"]
    assert RULE in body and "cursor:pointer" not in body
    assert "cursor:pointer" not in (ROOT / name / "app.py").read_text()
