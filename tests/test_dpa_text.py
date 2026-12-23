from pathlib import Path

from shared import dpa

DRAFT = Path(__file__).resolve().parents[1] / "docs" / "dpa-draft.md"


def test_current_version_matches_the_draft_and_admin():
    # admin's dpaText.ts pins the same value in dpaText.test.ts
    assert dpa.CURRENT_VERSION == "2026-12-v1"
    assert f"Version `{dpa.CURRENT_VERSION}`" in DRAFT.read_text(encoding="utf-8")
