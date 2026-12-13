"""Where the library database lives by default: production data is reachable
only from the packaged helper."""

from __future__ import annotations

import sys

from negative_space.library import db


def test_override_wins(monkeypatch, tmp_path):
    target = tmp_path / "elsewhere" / "library.db"
    monkeypatch.setenv("NEGATIVE_SPACE_LIBRARY_DB", str(target))
    assert db.library_db_path() == target


def test_source_run_defaults_to_development_data(monkeypatch, tmp_path):
    monkeypatch.delenv("NEGATIVE_SPACE_LIBRARY_DB")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(db.Path, "home", lambda: tmp_path)
    assert db.library_db_path() == (
        tmp_path
        / "Library"
        / "Application Support"
        / "NegativeSpace-Dev"
        / "library.db"
    )


def test_packaged_helper_defaults_to_production_data(monkeypatch, tmp_path):
    monkeypatch.delenv("NEGATIVE_SPACE_LIBRARY_DB")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(db.Path, "home", lambda: tmp_path)
    assert db.library_db_path() == (
        tmp_path / "Library" / "Application Support" / "NegativeSpace" / "library.db"
    )


def test_pre_rename_support_folder_is_adopted(monkeypatch, tmp_path):
    monkeypatch.delenv("NEGATIVE_SPACE_LIBRARY_DB")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(db.Path, "home", lambda: tmp_path)
    support = tmp_path / "Library" / "Application Support"
    (support / "ScannyBoy").mkdir(parents=True)
    (support / "ScannyBoy" / "library.db").write_text("old library")

    path = db.library_db_path()

    assert path == support / "NegativeSpace" / "library.db"
    assert path.read_text() == "old library"
    assert not (support / "ScannyBoy").exists()


def test_existing_support_folder_is_not_replaced_by_the_legacy_one(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("NEGATIVE_SPACE_LIBRARY_DB")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(db.Path, "home", lambda: tmp_path)
    support = tmp_path / "Library" / "Application Support"
    (support / "ScannyBoy").mkdir(parents=True)
    (support / "NegativeSpace").mkdir()

    db.library_db_path()

    assert (support / "ScannyBoy").exists()
