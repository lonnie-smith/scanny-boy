"""Tests for the library repository: registration, edits ops log, the
rotation bookkeeping the edit/export commands build on, and the flat-field
profile records."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from sqlalchemy import inspect

from negative_space.calibration import RigError, RigProfile, rig_profile_summary
from negative_space.events import Code
from negative_space.library import db, repo
from negative_space.roll_manifest import (
    FrameRecord,
    PairRecord,
    new_roll_manifest,
    write_roll_manifest,
)

# The stocks migration 0020 seeds into the `film` catalog, in listed order.
FILM_STOCK_SEEDS = [
    ("Kodak Ultramax 400", "colour"),
    ("Kodak Gold 200", "colour"),
    ("Kodak Portra 160", "colour"),
    ("Kodak Portra 400", "colour"),
    ("Kodak Tri-X 400", "monochrome"),
    ("Kodak TMax 400", "monochrome"),
    ("Kodak TMax P3200", "monochrome"),
    ("Ilford HP5+", "monochrome"),
    ("Ilford FP4+", "monochrome"),
    ("Ilford Delta 3200", "monochrome"),
]


@pytest.fixture()
def roll_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "Roll"
    directory.mkdir()
    write_roll_manifest(
        directory,
        new_roll_manifest(roll_id="rid-1", roll_name="Roll", film_kind="colour"),
    )
    return directory


def _negative_in(roll_dir: Path, negative_id: str) -> None:
    from negative_space.roll_manifest import load_roll_manifest

    manifest = load_roll_manifest(roll_dir)
    from negative_space.roll_manifest_test import _negative

    manifest.negatives.append(_negative(negative_id=negative_id))
    write_roll_manifest(roll_dir, manifest)


# --- the database itself ---------------------------------------------------


def test_open_engine_migrates_to_head():
    engine = db.open_engine()
    table_names = set(inspect(engine).get_table_names())
    assert {"rolls", "runs", "sources", "negatives", "edits"} <= table_names


def test_open_engine_refuses_a_revision_it_does_not_know(monkeypatch, tmp_path):
    import sqlite3

    db.open_engine()  # migrate the per-test database first
    monkeypatch.setenv("NEGATIVE_SPACE_LIBRARY_DB", str(tmp_path / "newer.db"))
    db.reset_engine_cache()
    with sqlite3.connect(tmp_path / "newer.db") as connection:
        connection.execute("CREATE TABLE alembic_version (version_num TEXT NOT NULL)")
        connection.execute("INSERT INTO alembic_version VALUES ('9999')")
    with pytest.raises(db.LibraryDBError) as excinfo:
        db.open_engine()
    assert "9999" in excinfo.value.message
    assert excinfo.value.code.name == "LIBRARY_DB_UNSUPPORTED"


# --- the film-stock catalog (migration 0020) --------------------------------


def test_film_stock_seeds_are_listed_in_order_with_kinds():
    assert repo.list_metadata_values("film") == [s for s, _ in FILM_STOCK_SEEDS]
    assert repo.list_metadata_value_kinds("film") == dict(FILM_STOCK_SEEDS)
    # Other fields are not seeded and carry no kinds.
    assert repo.list_metadata_values("city") == []
    assert repo.list_metadata_value_kinds("city") == {}


def test_user_values_outrank_seeds_and_carry_no_kind():
    repo.upsert_metadata_values("film", ["Cinestill 800T"])
    values = repo.list_metadata_values("film")
    assert values[0] == "Cinestill 800T"
    assert values[1:] == [s for s, _ in FILM_STOCK_SEEDS]
    assert "Cinestill 800T" not in repo.list_metadata_value_kinds("film")


def test_using_a_seeded_stock_bumps_it_and_preserves_its_kind():
    repo.upsert_metadata_values("film", ["Ilford FP4+"])
    values = repo.list_metadata_values("film")
    assert values[0] == "Ilford FP4+"
    assert len(values) == len(FILM_STOCK_SEEDS)
    assert repo.list_metadata_value_kinds("film")["Ilford FP4+"] == "monochrome"


def test_migration_0020_keeps_a_typed_stock_and_fills_its_kind():
    import sqlite3

    # Rewind the per-test database to revision 0019 with a seeded stock
    # already typed by the user, then let `open_engine` upgrade it.
    db.open_engine()
    path = db.library_db_path()
    db.reset_engine_cache()
    with sqlite3.connect(path) as connection:
        # Migration 0021 ran on the way here; the column it dropped is
        # back for the rewound database, so the replayed 0021 can drop it.
        connection.execute("ALTER TABLE negatives ADD COLUMN camera TEXT")
        _drop_0022_columns(connection)
        _undo_0023_rename(connection)
        connection.execute("DELETE FROM metadata_values")
        connection.execute("ALTER TABLE metadata_values DROP COLUMN film_kind")
        connection.execute(
            "INSERT INTO metadata_values (field, value, last_used_at) VALUES "
            "('film', 'Kodak Portra 400', '2026-05-05T10:00:00.000000Z')"
        )
        connection.execute("UPDATE alembic_version SET version_num = '0019'")

    db.open_engine()

    values = repo.list_metadata_values("film")
    assert values[0] == "Kodak Portra 400"  # its own recent timestamp survives
    assert values.count("Kodak Portra 400") == 1
    assert values[1:] == [s for s, _ in FILM_STOCK_SEEDS if s != "Kodak Portra 400"]
    assert repo.list_metadata_value_kinds("film")["Kodak Portra 400"] == "colour"


_0022_ROLL_COLUMNS = ("framelog_roll_uid", "framelog_roll_number")
_0022_NEGATIVE_COLUMNS = (
    "framelog_frame_uid",
    "latitude",
    "longitude",
    "gps_accuracy_m",
    "location_name",
    "address",
)


def _undo_0023_rename(connection) -> None:
    """Puts the version columns migration 0023 renamed back under their old
    name on a rewound database, so the replayed 0023 can rename them."""
    for table in ("rolls", "rig_profiles"):
        connection.execute(
            f"ALTER TABLE {table} RENAME COLUMN negative_space_version "
            "TO scanny_boy_version"
        )


def _drop_0022_columns(connection) -> None:
    """Takes the columns migration 0022 added back off a rewound database,
    so the replayed 0022 can add them."""
    for column in _0022_ROLL_COLUMNS:
        connection.execute(f"ALTER TABLE rolls DROP COLUMN {column}")
    for column in _0022_NEGATIVE_COLUMNS:
        connection.execute(f"ALTER TABLE negatives DROP COLUMN {column}")


# --- roll-only camera (migration 0021) ----------------------------------------


def _rewind_to_0020(path: Path) -> None:
    """Puts the per-test database back at revision 0020: the per-negative
    `camera` column returns, to be filled by the test."""
    import sqlite3

    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE negatives ADD COLUMN camera TEXT")
        _drop_0022_columns(connection)
        _undo_0023_rename(connection)
        connection.execute("UPDATE alembic_version SET version_num = '0020'")


def _seed_roll(
    tmp_path: Path, roll_id: str, roll_camera: str | None, cameras: list[str | None]
) -> Path:
    """Registers a roll with one negative per entry of `cameras`; the
    per-negative camera values are written after the rewind (the column
    does not exist at head)."""
    from negative_space.roll_manifest import load_roll_manifest
    from negative_space.roll_manifest_test import _negative

    directory = tmp_path / roll_id
    directory.mkdir()
    manifest = new_roll_manifest(roll_id=roll_id, roll_name=roll_id)
    manifest.metadata.camera = roll_camera
    for index in range(len(cameras)):
        manifest.negatives.append(_negative(negative_id=f"{roll_id}-negative-{index}"))
    write_roll_manifest(directory, manifest)
    assert load_roll_manifest(directory).metadata.camera == roll_camera
    return directory


def test_migration_0021_promotes_the_most_common_negative_camera(tmp_path):
    import sqlite3

    from negative_space.roll_manifest import load_roll_manifest

    seeds = {
        # (roll camera, per-negative cameras) -> expected roll camera
        "majority": (
            None,
            ["Leica M6", "Nikon F3", "Nikon F3", "  ", None],
            "Nikon F3",
        ),
        "tied": (None, ["Pentax K1000", "Minolta X-700"], "Minolta X-700"),
        "has-camera": ("Canon AE-1", ["Nikon F3", "Nikon F3"], "Canon AE-1"),
        "blank-roll": ("  ", ["Nikon F3"], "Nikon F3"),
        "none-typed": (None, [None, "", "   "], None),
    }
    dirs = {
        roll_id: _seed_roll(tmp_path, roll_id, roll_camera, cameras)
        for roll_id, (roll_camera, cameras, _) in seeds.items()
    }
    repo.append_edit(
        dirs["majority"], "majority-negative-0", repo.ROTATE_OP, {"direction": "cw"}
    )
    path = db.library_db_path()
    db.reset_engine_cache()
    _rewind_to_0020(path)
    with sqlite3.connect(path) as connection:
        for roll_id, (_, cameras, _) in seeds.items():
            for index, camera in enumerate(cameras):
                connection.execute(
                    "UPDATE negatives SET camera = ? WHERE negative_id = ?",
                    (camera, f"{roll_id}-negative-{index}"),
                )

    engine = db.open_engine()

    columns = {column["name"] for column in inspect(engine).get_columns("negatives")}
    assert "camera" not in columns
    for roll_id, (_, _, expected) in seeds.items():
        loaded = load_roll_manifest(dirs[roll_id])
        assert loaded.metadata.camera == expected, roll_id
        assert len(loaded.negatives) == len(seeds[roll_id][1])
    # The drop must not cascade into the negatives' edit logs.
    assert len(repo.edits_for(dirs["majority"], "majority-negative-0")) == 1


def test_migration_0021_downgrade_restores_a_nullable_column(tmp_path):
    import sqlite3
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module(
        "negative_space.library.migrations.versions.0021_roll_only_camera"
    )
    engine = db.open_engine()
    with (
        engine.begin() as connection,
        Operations.context(MigrationContext.configure(connection)),
    ):
        migration.downgrade()
    with sqlite3.connect(db.library_db_path()) as connection:
        columns = {
            row[1]: row for row in connection.execute("PRAGMA table_info(negatives)")
        }
    assert "camera" in columns
    assert columns["camera"][3] == 0  # the notnull flag: the column is nullable


# --- Frame log import (migration 0022) ----------------------------------------


def test_migration_0022_adds_the_columns_and_keeps_existing_rows(tmp_path):
    import json
    import sqlite3

    from negative_space.roll_manifest import load_roll_manifest
    from negative_space.roll_manifest_test import _negative

    directory = tmp_path / "old"
    directory.mkdir()
    manifest = new_roll_manifest(roll_id="old", roll_name="old")
    manifest.metadata.city = "Porto"
    manifest.negatives.append(_negative(negative_id="old-negative-1"))
    manifest.negatives[0].metadata.caption = "kept"
    write_roll_manifest(directory, manifest)
    path = db.library_db_path()
    db.reset_engine_cache()
    with sqlite3.connect(path) as connection:
        _drop_0022_columns(connection)
        _undo_0023_rename(connection)
        connection.execute("UPDATE alembic_version SET version_num = '0021'")
        # A pre-0022 capture_time JSON lacks the logged keys.
        connection.execute(
            "UPDATE negatives SET capture_time = ?",
            (json.dumps({"source_datetime_original": "2026-08-01T10:00:00"}),),
        )

    engine = db.open_engine()

    inspector = inspect(engine)
    rolls = {column["name"] for column in inspector.get_columns("rolls")}
    negatives = {column["name"] for column in inspector.get_columns("negatives")}
    assert set(_0022_ROLL_COLUMNS) <= rolls
    assert set(_0022_NEGATIVE_COLUMNS) <= negatives
    loaded = load_roll_manifest(directory)
    assert loaded.metadata.city == "Porto"
    assert loaded.metadata.framelog_roll_uid is None
    assert loaded.metadata.framelog_roll_number is None
    negative = loaded.negatives[0]
    assert negative.metadata.caption == "kept"
    assert negative.framelog_frame_uid is None
    assert negative.place.latitude is None
    assert negative.place.address is None
    assert negative.capture_time.source_datetime_original == "2026-08-01T10:00:00"
    assert negative.capture_time.logged_datetime_original is None
    assert negative.capture_time.logged_offset is None
    assert negative.capture_time.sequence_datetime_original is None


def test_frame_log_fields_round_trip_through_the_database(roll_dir):
    from negative_space.roll_manifest import load_roll_manifest
    from negative_space.roll_manifest_test import _negative

    manifest = load_roll_manifest(roll_dir)
    manifest.metadata.framelog_roll_uid = "abcde12345"
    manifest.metadata.framelog_roll_number = 42
    negative = _negative(negative_id="rid-1-negative-01")
    negative.framelog_frame_uid = "fghij67890"
    negative.place.latitude = 41.15
    negative.place.longitude = -8.61
    negative.place.gps_accuracy_m = 5.5
    negative.place.location_name = "Park"
    negative.place.address = "1 Main St"
    negative.capture_time.logged_datetime_original = "2026-08-01T10:30:00"
    negative.capture_time.logged_offset = "+01:00"
    negative.capture_time.sequence_datetime_original = "2026-08-01T09:59:00"
    manifest.negatives.append(negative)
    write_roll_manifest(roll_dir, manifest)

    loaded = load_roll_manifest(roll_dir)

    assert loaded.metadata.framelog_roll_uid == "abcde12345"
    assert loaded.metadata.framelog_roll_number == 42
    assert loaded.negatives[0].to_dict() == negative.to_dict()


def test_migration_0022_downgrade_drops_the_columns():
    import sqlite3
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module(
        "negative_space.library.migrations.versions.0022_framelog_import"
    )
    engine = db.open_engine()
    with (
        engine.begin() as connection,
        Operations.context(MigrationContext.configure(connection)),
    ):
        migration.downgrade()
    with sqlite3.connect(db.library_db_path()) as connection:
        negatives = {
            row[1] for row in connection.execute("PRAGMA table_info(negatives)")
        }
        rolls = {row[1] for row in connection.execute("PRAGMA table_info(rolls)")}
    assert not negatives & set(_0022_NEGATIVE_COLUMNS)
    assert not rolls & set(_0022_ROLL_COLUMNS)


# --- rows written before gain normalization -------------------------------


def test_load_roll_defaults_a_missing_gain_or_scale_to_unity(roll_dir):
    """Rows written before gain normalization carry neither `gain` nor
    `overlap_mad_pregain`; rows written before the per-frame scale solve
    carry no `scale` either. Loading
    either must not raise, and the values must read as "nothing was
    applied": gain 1, scale 1 (the layout was placed as a rigid transform)."""
    import json

    from sqlalchemy import text

    from negative_space.roll_manifest import load_roll_manifest
    from negative_space.roll_manifest_test import _negative

    manifest = load_roll_manifest(roll_dir)
    manifest.negatives.append(_negative(negative_id="rid-1-negative-01"))
    negative = manifest.negatives[0]
    negative.frames.append(
        FrameRecord(
            name="a.tif",
            rotation_deg=0.0,
            translation=(0.0, 0.0),
            gain=(1.5, 1.0, 0.9),
            scale=1.02,
        )
    )
    negative.pairs.append(
        PairRecord(
            a="a.tif",
            b="b.tif",
            inliers=10,
            good_matches=12,
            inlier_ratio=0.9,
            rms_residual_px=0.5,
            scale_drift=0.001,
            overlap_fraction=0.2,
            overlap_mad=0.01,
            overlap_mad_pregain=0.02,
            accepted=True,
        )
    )
    write_roll_manifest(roll_dir, manifest)

    # Rewrite the stored rows in their pre-gain, pre-scale shape, exactly as
    # a helper from before either feature would have left them.
    engine = db.open_engine()
    with engine.begin() as connection:
        row = connection.execute(
            text("SELECT negative_id, frames, pairs FROM negatives")
        ).one()
        frames = [
            {key: value for key, value in frame.items() if key not in ("gain", "scale")}
            for frame in json.loads(row.frames)
        ]
        pairs = [
            {key: value for key, value in pair.items() if key != "overlap_mad_pregain"}
            for pair in json.loads(row.pairs)
        ]
        connection.execute(
            text("UPDATE negatives SET frames = :frames, pairs = :pairs"),
            {"frames": json.dumps(frames), "pairs": json.dumps(pairs)},
        )

    loaded = load_roll_manifest(roll_dir)
    assert loaded.negatives[0].frames[0].gain == (1.0, 1.0, 1.0)
    assert loaded.negatives[0].frames[0].scale == 1.0
    assert loaded.negatives[0].pairs[0].overlap_mad_pregain is None


def test_migrations_are_idempotent():
    db.open_engine()
    db.open_engine()


# --- the edits ops log -----------------------------------------------------


def test_append_edit_assigns_ascending_positions(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    first = repo.append_edit(
        roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"}
    )
    second = repo.append_edit(
        roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "ccw"}
    )

    assert (first["position"], second["position"]) == (1, 2)
    assert [
        e["params"]["direction"] for e in repo.edits_for(roll_dir, "rid-1-negative-01")
    ] == [
        "cw",
        "ccw",
    ]


def test_append_edit_rejects_an_unknown_negative(roll_dir):
    with pytest.raises(repo.RollNotRegisteredError):
        repo.append_edit(roll_dir, "nope", repo.ROTATE_OP, {"direction": "cw"})


def test_net_rotation_composes_quarter_turns(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    append = repo.append_edit

    append(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 1

    append(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    append(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 3

    append(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "ccw"})
    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 2

    # A full turn nets out to zero.
    append(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    append(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 0


def test_half_turn_composes_with_flips_and_quarter_turns(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    _negative_in(roll_dir, "rid-1-negative-02")
    nid = "rid-1-negative-01"
    append = repo.append_edit

    append(roll_dir, nid, repo.ROTATE_OP, {"direction": "180"})
    state = repo.net_edit_state(roll_dir, nid)
    assert (state.quarter_turns, state.flipped) == (2, False)

    # A flip mirrors the turn: -2 mod 4 is still 2.
    append(roll_dir, nid, repo.FLIP_OP, {})
    state = repo.net_edit_state(roll_dir, nid)
    assert (state.quarter_turns, state.flipped) == (2, True)

    # cw then a half turn nets to three quarter turns.
    other = "rid-1-negative-02"
    append(roll_dir, other, repo.ROTATE_OP, {"direction": "cw"})
    append(roll_dir, other, repo.ROTATE_OP, {"direction": "180"})
    assert repo.net_rotation_quarter_turns(roll_dir, other) == 3

    # Two half turns make a full turn.
    append(roll_dir, other, repo.ROTATE_OP, {"direction": "180"})
    assert repo.net_rotation_quarter_turns(roll_dir, other) == 1
    third = "rid-1-negative-03"
    _negative_in(roll_dir, third)
    append(roll_dir, third, repo.ROTATE_OP, {"direction": "180"})
    append(roll_dir, third, repo.ROTATE_OP, {"direction": "180"})
    assert repo.net_rotation_quarter_turns(roll_dir, third) == 0


def test_net_rotation_ignores_unknown_ops_and_directions(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_edit(roll_dir, "rid-1-negative-01", "future_op", {"whatever": 1})
    repo.append_edit(
        roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "sideways"}
    )

    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 0


def _state(
    quarter_turns: int = 0,
    flipped: bool = False,
    fine_angle_deg: float = 0.0,
    tone: dict | None = None,
    color: dict | None = None,
    spots: dict | None = None,
    crop: dict | None = None,
) -> repo.EditState:
    return repo.EditState(
        quarter_turns=quarter_turns,
        flipped=flipped,
        fine_angle_deg=fine_angle_deg,
        tone=tone,
        color=color,
        spots=spots,
        crop=crop,
    )


def test_net_edit_state_tracks_flips_and_rotations(roll_dir):
    """A flip toggles the mirror flag and negates the turns (a horizontal
    flip of a rotated image equals the flipped image rotated the other
    way), so the canonical replay is closed-form."""
    _negative_in(roll_dir, "rid-1-negative-01")
    append = repo.append_edit
    negative = "rid-1-negative-01"

    assert repo.net_edit_state(roll_dir, negative) == _state()
    append(roll_dir, negative, repo.FLIP_OP, {})
    assert repo.net_edit_state(roll_dir, negative) == _state(flipped=True)
    append(roll_dir, negative, repo.ROTATE_OP, {"direction": "cw"})
    assert repo.net_edit_state(roll_dir, negative) == _state(1, True)
    append(roll_dir, negative, repo.FLIP_OP, {})
    assert repo.net_edit_state(roll_dir, negative) == _state(3)
    append(roll_dir, negative, repo.ROTATE_OP, {"direction": "ccw"})
    assert repo.net_edit_state(roll_dir, negative) == _state(2)


def test_net_edit_state_ignores_unknown_ops(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_edit(roll_dir, "rid-1-negative-01", "future_op", {"whatever": 1})

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state()


def test_net_edit_state_tracks_the_fine_rotation(roll_dir):
    """The stitch stage's auto-seeded `rotate_fine` op adds to the net fine
    angle; a flip negates it along with the turn count (`flip o rot =
    rot^-1 o flip` holds for fine angles too); quarter turns leave it
    alone, both being rotations."""
    _negative_in(roll_dir, "rid-1-negative-01")
    append = repo.append_edit
    negative = "rid-1-negative-01"

    append(
        roll_dir, negative, repo.ROTATE_FINE_OP, {"angle_deg": 3.5, "source": "auto"}
    )
    assert repo.net_edit_state(roll_dir, negative) == _state(fine_angle_deg=3.5)
    append(roll_dir, negative, repo.FLIP_OP, {})
    assert repo.net_edit_state(roll_dir, negative) == _state(
        flipped=True, fine_angle_deg=-3.5
    )
    append(roll_dir, negative, repo.ROTATE_OP, {"direction": "cw"})
    assert repo.net_edit_state(roll_dir, negative) == _state(1, True, -3.5)
    # Fine rotations applied after a flip still add, whatever the flag is:
    # the canonical angle already carries the flip's negation.
    append(roll_dir, negative, repo.ROTATE_FINE_OP, {"angle_deg": -1.5})
    assert repo.net_edit_state(roll_dir, negative) == _state(1, True, -5.0)
    append(roll_dir, negative, repo.ROTATE_FINE_OP, {"angle_deg": 2.0})
    assert repo.net_edit_state(roll_dir, negative) == _state(1, True, -3.0)


def test_net_edit_state_ignores_a_malformed_fine_angle(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    append = repo.append_edit
    negative = "rid-1-negative-01"

    append(roll_dir, negative, repo.ROTATE_FINE_OP, {"angle_deg": "north"})
    append(roll_dir, negative, repo.ROTATE_FINE_OP, {})
    append(roll_dir, negative, repo.ROTATE_FINE_OP, {"angle_deg": True})

    assert repo.net_edit_state(roll_dir, negative) == _state()


# --- the crop op --------------------------------------------------------------


def _crop_params(**overrides) -> dict:
    params = {
        "canvas": [300, 200],
        "x": 10,
        "y": 20,
        "w": 100,
        "h": 60,
        "tilt_deg": 3.5,
        "preset": "35mm",
    }
    params.update(overrides)
    return params


def test_net_edit_state_tracks_the_latest_crop(roll_dir):
    """The crop is a state: the latest op wins, and `--reset` (an op whose
    params are just `{"reset": true}`) clears it."""
    _negative_in(roll_dir, "rid-1-negative-01")
    append = repo.append_edit
    negative = "rid-1-negative-01"

    append(roll_dir, negative, repo.CROP_OP, _crop_params())
    state = repo.net_edit_state(roll_dir, negative)
    assert state == _state(crop=_crop_params())
    append(roll_dir, negative, repo.CROP_OP, _crop_params(x=30, tilt_deg=-2.0))
    assert repo.net_edit_state(roll_dir, negative).crop == _crop_params(
        x=30, tilt_deg=-2.0
    )
    append(roll_dir, negative, repo.CROP_OP, {"reset": True})
    assert repo.net_edit_state(roll_dir, negative) == _state()


def test_net_edit_state_ignores_a_malformed_crop(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    append = repo.append_edit
    negative = "rid-1-negative-01"

    append(roll_dir, negative, repo.CROP_OP, {})
    append(roll_dir, negative, repo.CROP_OP, {"x": "left"})
    append(roll_dir, negative, repo.CROP_OP, _crop_params(tilt_deg=99.0))
    append(roll_dir, negative, repo.CROP_OP, _crop_params(w=3))
    append(roll_dir, negative, repo.CROP_OP, "west")

    assert repo.net_edit_state(roll_dir, negative) == _state()


def test_validated_crop_params_rejects_out_of_range_and_malformed():
    # A reset op's extra keys are ignored, not an error.
    assert repo.validated_crop_params({"reset": True, "x": 1}) == {"reset": True}
    with pytest.raises(ValueError):
        repo.validated_crop_params(_crop_params(canvas=[300]))
    with pytest.raises(ValueError):
        repo.validated_crop_params(_crop_params(canvas=[300.5, 200]))
    with pytest.raises(ValueError):
        repo.validated_crop_params(_crop_params(w=-4))
    with pytest.raises(ValueError):
        repo.validated_crop_params(_crop_params(tilt_deg=46.0))
    with pytest.raises(ValueError):
        repo.validated_crop_params(_crop_params(w=8, h=60))
    with pytest.raises(ValueError):
        repo.validated_crop_params(_crop_params(preset=42))
    assert repo.validated_crop_params({"reset": True}) == {"reset": True}
    no_preset = _crop_params()
    del no_preset["preset"]
    assert repo.validated_crop_params(no_preset) == no_preset


def _tone_params(
    snap_gamma: float = 0.0,
    **overrides: float,
) -> dict[str, float]:
    from negative_space import tone

    params = {
        key: dataclasses.asdict(tone.NEUTRAL)[key] for key in tone.TONE_PARAM_KEYS
    }
    params["snap_gamma"] = snap_gamma
    params.update(overrides)
    return params


def test_append_tone_edit_records_the_state(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    edit = repo.append_tone_edit(roll_dir, "rid-1-negative-01", _tone_params(0.2))

    assert edit["op"] == repo.TONE_OP
    assert edit["params"] == _tone_params(0.2)
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state(
        tone=_tone_params(0.2)
    )


def test_append_tone_edit_coalesces_a_trailing_tone_op(roll_dir):
    """The tone op is a state, not a transform, so a repeated commit
    updates the trailing `tone` op in place instead of piling up dead
    rows — the one coalescing exception to the log's append-only rule."""
    _negative_in(roll_dir, "rid-1-negative-01")

    first = repo.append_tone_edit(roll_dir, "rid-1-negative-01", _tone_params(0.0))
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    second = repo.append_tone_edit(roll_dir, "rid-1-negative-01", _tone_params(0.3))

    # A rotate landed between the two tone ops, so the second appends
    # after it rather than coalescing into the first.
    assert first["position"] == 1
    assert second["position"] == 3
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state(
        1, tone=_tone_params(0.3)
    )

    third = repo.append_tone_edit(roll_dir, "rid-1-negative-01", _tone_params(-0.1))
    # Now the trailing op *is* a tone op: coalesced in place, same row.
    assert third["id"] == second["id"]
    assert third["position"] == second["position"] == 3
    assert [e["op"] for e in repo.edits_for(roll_dir, "rid-1-negative-01")] == [
        "tone",
        "rotate",
        "tone",
    ]
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state(
        1, tone=_tone_params(-0.1)
    )


def test_append_tone_edit_reset_records_null_params(roll_dir):
    from negative_space import tone

    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_tone_edit(roll_dir, "rid-1-negative-01", _tone_params(0.2))

    repo.append_tone_edit(
        roll_dir,
        "rid-1-negative-01",
        {key: None for key in tone.TONE_PARAM_KEYS},
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state()


def test_append_tone_edit_validates_its_params(roll_dir):

    _negative_in(roll_dir, "rid-1-negative-01")

    for params in [
        _tone_params(-0.9),
        _tone_params(2.0),
        _tone_params(density=3.0),
        _tone_params(shadow_density=1.0),
        _tone_params(0.0) | {"density": None},
        _tone_params(0.0) | {"snap_gamma": "hard"},
    ]:
        with pytest.raises(ValueError):
            repo.append_tone_edit(roll_dir, "rid-1-negative-01", params)

    assert repo.edits_for(roll_dir, "rid-1-negative-01") == []


def test_legacy_nine_key_tone_row_reads_user_keys_and_ignores_curve(roll_dir):

    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_edit(
        roll_dir,
        "rid-1-negative-01",
        repo.TONE_OP,
        {
            "grade_r": 90.0,
            "snap_gamma": 0.2,
            "density": 1.1,
            "shadow_density": 0.0,
            "highlight_density": 0.0,
            "toe": 0.5,
            "toe_width": 3.0,
            "shoulder": -0.2,
            "shoulder_width": 4.0,
        },
    )

    tone_params = repo.net_edit_state(roll_dir, "rid-1-negative-01").tone
    assert tone_params == _tone_params(0.2, density=1.1)


def test_net_edit_state_rejects_out_of_range_new_tone_fields(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_edit(
        roll_dir,
        "rid-1-negative-01",
        repo.TONE_OP,
        {"snap_gamma": 0.2, "density": 99.0},
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").tone is None


def test_net_edit_state_degrades_a_malformed_tone_op_to_no_adjustment(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_tone_edit(roll_dir, "rid-1-negative-01", _tone_params(0.2))
    repo.append_edit(
        roll_dir, "rid-1-negative-01", repo.TONE_OP, {"snap_gamma": "hard"}
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state()


def _color_params(**overrides: float) -> dict[str, float]:
    import dataclasses

    from negative_space import color

    params = dataclasses.asdict(color.NEUTRAL_COLOR)
    params.update(overrides)
    return params


def test_append_color_edit_records_the_state(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    edit = repo.append_color_edit(
        roll_dir, "rid-1-negative-01", _color_params(warmth=0.1, tint=0.2)
    )

    assert edit["op"] == repo.COLOR_OP
    assert edit["params"] == _color_params(warmth=0.1, tint=0.2)
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state(
        color=_color_params(warmth=0.1, tint=0.2)
    )


def test_append_color_edit_coalesces_a_trailing_color_op(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    first = repo.append_color_edit(
        roll_dir, "rid-1-negative-01", _color_params(warmth=0.1)
    )
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    second = repo.append_color_edit(
        roll_dir, "rid-1-negative-01", _color_params(warmth=0.2)
    )

    assert first["position"] == 1
    assert second["position"] == 3

    third = repo.append_color_edit(
        roll_dir, "rid-1-negative-01", _color_params(warmth=0.3)
    )
    assert third["id"] == second["id"]
    assert third["position"] == second["position"] == 3
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state(
        1, color=_color_params(warmth=0.3)
    )


def test_append_color_edit_reset_records_null_params(roll_dir):
    from negative_space import color

    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_color_edit(roll_dir, "rid-1-negative-01", _color_params(warmth=0.1))

    repo.append_color_edit(
        roll_dir,
        "rid-1-negative-01",
        {key: None for key in color.COLOR_PARAM_KEYS},
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state()


def test_append_color_edit_validates_its_params(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    for params in [
        _color_params(warmth=2.0),
        _color_params(cast_removal=1.5),
        _color_params(dye_separation=0.2),
        _color_params(warmth=0.1) | {"tint": None},
    ]:
        with pytest.raises(ValueError):
            repo.append_color_edit(roll_dir, "rid-1-negative-01", params)

    assert repo.edits_for(roll_dir, "rid-1-negative-01") == []


# --- the spots op ------------------------------------------------------------


def _spots_params(**overrides) -> dict:
    params = {
        "detector_version": 1,
        "sensitivity": 0.5,
        "repair": False,
        "canvas": [7412, 4988],
        "spots": [
            {
                "id": 1,
                "kind": "blob",
                "polarity": "dense",
                "bbox": [4211, 1880, 5, 4],
                # §1.1's fixture: a 5x4 box holding a plus shape.
                "rle": [1, 3, 1, 10, 1, 3, 1],
                "area": 16,
                "score": 9.4,
                "rejected": False,
            }
        ],
    }
    params.update(overrides)
    return params


def test_append_spots_edit_records_the_state(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    edit = repo.append_spots_edit(roll_dir, "rid-1-negative-01", _spots_params())

    assert edit["op"] == repo.SPOTS_OP
    assert edit["params"] == _spots_params()
    state = repo.net_edit_state(roll_dir, "rid-1-negative-01")
    assert state == _state(spots=_spots_params())


def test_append_spots_edit_coalesces_a_trailing_spots_op(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    first = repo.append_spots_edit(roll_dir, "rid-1-negative-01", _spots_params())
    second = repo.append_spots_edit(
        roll_dir, "rid-1-negative-01", _spots_params(repair=True)
    )

    assert second["id"] == first["id"]
    assert second["position"] == first["position"] == 1
    assert [e["op"] for e in repo.edits_for(roll_dir, "rid-1-negative-01")] == ["spots"]
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").spots["repair"] is True


def test_spots_op_ignores_unknown_keys_on_a_spot(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    params = _spots_params()
    params["spots"][0]["someday_new_field"] = 7
    params["someday_new_key"] = "kept-or-ignored, never fatal"

    repo.append_spots_edit(roll_dir, "rid-1-negative-01", params)

    state = repo.net_edit_state(roll_dir, "rid-1-negative-01")
    assert state.spots["spots"][0]["bbox"] == [4211, 1880, 5, 4]
    assert state.spots["spots"][0]["rle"] == [1, 3, 1, 10, 1, 3, 1]
    assert state.spots["spots"][0]["id"] == 1
    assert state.spots["detector_version"] == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(detector_version="1"),
        lambda p: p.update(detector_version=99),
        lambda p: p.update(repair="yes"),
        lambda p: p.update(sensitivity=1.5),
        lambda p: p.update(canvas=[7412]),
        lambda p: p.update(canvas=[7412, -1]),
        lambda p: p.update(spots="all of them"),
        lambda p: p["spots"][0].pop("bbox"),
        lambda p: p["spots"][0].pop("rle"),
        lambda p: p["spots"][0].update(rle=[1, 2, 3]),
        lambda p: p["spots"][0].update(bbox=[4211, 1880, 0, 4]),
        lambda p: p["spots"][0].update(kind="smudge"),
        lambda p: p["spots"][0].update(polarity="bright"),
    ],
)
def test_malformed_spots_params_degrade_to_no_adjustment(roll_dir, mutate):
    _negative_in(roll_dir, "rid-1-negative-01")

    params = _spots_params()
    mutate(params)
    with pytest.raises(ValueError):
        repo.validated_spots_params(params)
    # The raw append refuses it before anything is recorded.
    with pytest.raises(ValueError):
        repo.append_spots_edit(roll_dir, "rid-1-negative-01", params)
    assert repo.edits_for(roll_dir, "rid-1-negative-01") == []

    # A row that got into the log by some other means replays as no
    # adjustment at all — no markers, no repair.
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.SPOTS_OP, params)
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").spots is None


def test_spots_op_survives_a_rotation(roll_dir):
    """TIFF-space spot geometry does not move when the display transform
    does."""
    _negative_in(roll_dir, "rid-1-negative-01")

    repo.append_spots_edit(roll_dir, "rid-1-negative-01", _spots_params())
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})

    state = repo.net_edit_state(roll_dir, "rid-1-negative-01")
    assert state.quarter_turns == 1
    assert state.spots == _spots_params()


def test_future_detector_version_degrades_to_none(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    repo.append_edit(
        roll_dir,
        "rid-1-negative-01",
        repo.SPOTS_OP,
        _spots_params(detector_version=99),
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").spots is None


def test_future_scratches_detector_version_degrades_to_none(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    repo.append_edit(
        roll_dir,
        "rid-1-negative-01",
        repo.SCRATCHES_OP,
        {
            "detector_version": 99,
            "source": "auto",
            "enabled": True,
            "canvas": [100, 100],
            "scratches": [],
        },
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").scratches is None


def test_edits_survive_re_saving_the_manifest(roll_dir):
    """Re-stitching keeps a negative's `negative_id`, so its edit history
    must survive the diff-and-merge save."""
    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})

    from negative_space.roll_manifest import load_roll_manifest

    manifest = load_roll_manifest(roll_dir)
    write_roll_manifest(roll_dir, manifest)

    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 1


def test_removing_a_negative_removes_its_edits(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    _negative_in(roll_dir, "rid-1-negative-02")
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})
    repo.append_edit(roll_dir, "rid-1-negative-02", repo.ROTATE_OP, {"direction": "cw"})

    from negative_space.roll_manifest import load_roll_manifest

    manifest = load_roll_manifest(roll_dir)
    manifest.negatives = [
        n for n in manifest.negatives if n.negative_id != "rid-1-negative-01"
    ]
    write_roll_manifest(roll_dir, manifest)

    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-02") == 1
    # The removed negative is gone outright, edits and all.
    with pytest.raises(repo.RollNotRegisteredError):
        repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01")


def test_delete_roll_unregisters_the_roll_and_cascades_its_children(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})

    assert repo.delete_roll(roll_dir) == "rid-1"

    assert repo.roll_registered(roll_dir) is False
    with pytest.raises(repo.RollNotRegisteredError):
        repo.load_roll(roll_dir)
    with pytest.raises(repo.RollNotRegisteredError):
        repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01")
    # Deleting again has nothing left to unregister.
    with pytest.raises(repo.RollNotRegisteredError):
        repo.delete_roll(roll_dir)


def test_delete_roll_matches_the_folder_however_it_is_spelled(roll_dir, tmp_path):
    # `/var` vs `/private/var`, trailing separators: one registration.
    spelled = Path(str(roll_dir) + "/") / "."
    repo.delete_roll(spelled)
    assert repo.roll_registered(roll_dir) is False


# --- roll rename and folder moves -------------------------------------------


def test_saving_a_manifest_repeatedly_does_not_duplicate_sources(roll_dir):
    """`write_roll_manifest` runs many times per run; sources must not grow
    on every save (`SourceRow` has a surrogate key, so the save rewrites the
    list wholesale instead of merging)."""
    from sqlalchemy import func, select

    from negative_space.library.models import NegativeRow, RunRow, SourceRow
    from negative_space.roll_manifest import (
        RollSourceRecord,
        RunRecord,
        load_roll_manifest,
    )

    manifest = load_roll_manifest(roll_dir)
    manifest.runs.append(
        RunRecord(
            run_id="run-1",
            short_id="abc123",
            kind="run",
            status="done",
            convert_run_id="crun-1",
            input_folder="/in",
            source_order=["a.NEF"],
            work_dir="/work",
            started_at="2026-09-01T00:00:00Z",
            finished_at="2026-09-01T00:01:00Z",
        )
    )
    manifest.sources.append(
        RollSourceRecord(
            filename="a.NEF",
            absolute_path="/in/a.NEF",
            size=100,
            mtime=1.0,
            sha256="hash-a",
            run_id="run-1",
        )
    )
    manifest.sources.append(
        RollSourceRecord(
            filename="b.NEF",
            absolute_path="/in/b.NEF",
            size=200,
            mtime=2.0,
            sha256="hash-b",
            run_id="run-1",
        )
    )

    for _ in range(3):
        write_roll_manifest(roll_dir, manifest)

        loaded = load_roll_manifest(roll_dir)
        assert [s.sha256 for s in loaded.sources] == ["hash-a", "hash-b"]

    with db.open_engine().connect() as connection:
        assert connection.scalar(select(func.count()).select_from(SourceRow)) == 2
        assert connection.scalar(select(func.count()).select_from(RunRow)) == 1
        assert connection.scalar(select(func.count()).select_from(NegativeRow)) == 0


def test_save_updates_folder_path_after_a_move(roll_dir, tmp_path):
    moved = tmp_path / "Moved"
    roll_dir.rename(moved)

    # Registration follows the row's `folder_path`, not the filesystem: the
    # row still names the old folder until a save tells it otherwise.
    assert repo.roll_registered(roll_dir) is True
    assert repo.roll_registered(moved) is False

    from negative_space.roll_manifest import load_roll_manifest

    with pytest.raises(repo.RollNotRegisteredError):
        load_roll_manifest(moved)

    manifest = load_roll_manifest(roll_dir)
    write_roll_manifest(moved, manifest)

    assert repo.roll_registered(moved) is True
    assert repo.roll_registered(roll_dir) is False
    assert load_roll_manifest(moved).roll_id == "rid-1"


# --- rig profiles ----------------------------------------------------------


def _rig_profile(name: str = "Copy stand") -> RigProfile:
    return RigProfile(
        profile_id=f"pid-{name}",
        name=name,
        negative_space_version="0.3.0",
        created_at="2026-09-01T00:00:00Z",
    )


def test_rig_profiles_round_trip_all_fields():
    profile = _rig_profile()

    repo.save_rig_profile(profile)

    loaded = repo.load_rig_profile(profile.profile_id)
    assert loaded == profile
    assert [p.profile_id for p in repo.list_rig_profiles()] == [profile.profile_id]


def test_load_rig_profile_unknown_id_is_typed_not_found():
    with pytest.raises(RigError) as excinfo:
        repo.load_rig_profile("nope")

    assert excinfo.value.code == Code.RIG_PROFILE_NOT_FOUND


def test_delete_rig_profile_removes_the_row():
    profile = _rig_profile()
    repo.save_rig_profile(profile)

    repo.delete_rig_profile(profile.profile_id)

    assert repo.list_rig_profiles() == []
    with pytest.raises(RigError):
        repo.load_rig_profile(profile.profile_id)


def test_rolls_using_rig_profile_matches_the_stitch_side_bucket():
    profile = _rig_profile()

    locked = new_roll_manifest(roll_id="rid-geo", roll_name="Geo", film_kind="colour")
    locked.stitch_params = {
        "geometry": {"profile_id": profile.profile_id, "geometry": {"k1": 0.0}},
    }
    write_roll_manifest(tmp_roll_dir("geo"), locked)

    assert repo.rolls_using_rig_profile(profile.profile_id) == ["rid-geo"]
    assert repo.rolls_using_rig_profile("someone-else") == []


def test_calibration_columns_round_trip():
    profile = RigProfile(
        profile_id="pid-cal",
        name="Calibrated",
        negative_space_version="0.3.0",
        created_at="2026-09-01T00:00:00Z",
        board_key="2mm",
        geometry={"format_version": 1, "k1": -0.001},
        chromatic_aberration={"mode": "scale", "red_scale": 1.0004},
        calibration_report={"frames_total": 20},
    )

    repo.save_rig_profile(profile)

    loaded = repo.load_rig_profile(profile.profile_id)
    assert loaded.board_key == "2mm"
    assert loaded.geometry == {"format_version": 1, "k1": -0.001}
    assert loaded.chromatic_aberration == {"mode": "scale", "red_scale": 1.0004}
    assert loaded.calibration_report == {"frames_total": 20}


def tmp_roll_dir(name: str) -> Path:
    directory = Path(db.library_db_path()).parent / name
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def test_pre_0004_row_reads_back_with_four_nones():
    """A row with no calibration columns populated reads back with four
    Nones and drives every existing code path unchanged."""
    import sqlalchemy as sa

    profile = _rig_profile("Old build")
    repo.save_rig_profile(profile)
    with sa.create_engine(f"sqlite:///{db.library_db_path()}").begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE rig_profiles SET board_key = NULL, geometry = NULL,"
                " chromatic_aberration = NULL, calibration_report = NULL"
                " WHERE profile_id = :pid"
            ),
            {"pid": profile.profile_id},
        )

    loaded = repo.load_rig_profile(profile.profile_id)
    assert loaded.board_key is None
    assert loaded.geometry is None
    assert loaded.chromatic_aberration is None
    assert loaded.calibration_report is None
    summary = rig_profile_summary(loaded)
    assert summary.has_geometry is False
    assert summary.chromatic_aberration_mode is None


def test_color_op_round_trips(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    params = _color_params(
        cast_removal=0.2, cast_removal_highlights=0.6, curve_red_25=-0.1
    )

    repo.append_color_edit(roll_dir, "rid-1-negative-01", params)

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01") == _state(color=params)


def test_validated_color_params_rejects_an_out_of_range_new_key():
    import pytest

    from negative_space.library.repo import validated_color_params

    with pytest.raises(ValueError):
        validated_color_params(_color_params(cast_removal_highlights=1.5))


def test_validated_color_params_still_rejects_a_mixed_dict():
    import pytest

    from negative_space.library.repo import validated_color_params

    mixed = _color_params() | {"warmth": None}
    with pytest.raises(ValueError):
        validated_color_params(mixed)


def test_validated_color_params_rejects_a_reversing_curve():
    """The bug this ordering rule exists to catch: curve_red_25=0.2,
    curve_red_50=-0.2 gives y(0.25)=0.45 then y(0.5)=0.30 — the curve
    reverses. `validated_color_params` must reject it, not just
    `channel_curve` (which doesn't enforce ordering by design)."""
    from negative_space.library.repo import validated_color_params

    reversed_curve = _color_params(curve_red_25=0.2, curve_red_50=-0.2)
    with pytest.raises(ValueError):
        validated_color_params(reversed_curve)


def test_validated_color_params_accepts_a_curve_at_the_min_gap():
    """o25=0.1, o50=-0.13 puts y(0.25)=0.35 and y(0.5)=0.37 — a gap of
    exactly CURVE_MIN_GAP (0.02), both offsets within [-0.2, 0.2]."""
    from negative_space.library.repo import validated_color_params

    ok = _color_params(curve_green_25=0.1, curve_green_50=-0.13)
    validated = validated_color_params(ok)
    assert validated["curve_green_25"] == pytest.approx(0.1)
    assert validated["curve_green_50"] == pytest.approx(-0.13)

    just_under = _color_params(curve_green_25=0.1, curve_green_50=-0.131)
    with pytest.raises(ValueError):
        validated_color_params(just_under)


def test_validated_color_params_rejects_each_channel_independently():
    from negative_space.library.repo import validated_color_params

    for channel in ("red", "green", "blue"):
        bad = _color_params(**{f"curve_{channel}_50": 0.2, f"curve_{channel}_75": -0.2})
        with pytest.raises(ValueError):
            validated_color_params(bad)


# --- _parse_color_op (COLOR_BALANCE_CURVES_PLAN.md §4.1) --------------------


def test_parse_color_op_none_for_an_old_key_only_op():
    """An op recorded before the balance/curves keys existed — carrying
    only e.g. cast_removal/dye_separation — parses as no colour op, not a
    partial new state."""
    from negative_space.library.repo import _parse_color_op

    old_op = {"cast_removal": 0.4, "dye_separation": 1.2}
    assert _parse_color_op(old_op) is None


def test_parse_color_op_none_when_all_keys_are_none():
    """The reset shape: every key present and `None`."""
    from negative_space import color
    from negative_space.library.repo import _parse_color_op

    reset = {key: None for key in color.COLOR_PARAM_KEYS}
    assert _parse_color_op(reset) is None


def test_parse_color_op_none_for_a_single_missing_value_among_present_keys():
    from negative_space.library.repo import _parse_color_op

    partial = _color_params(warmth=0.2) | {"tint": None}
    assert _parse_color_op(partial) is None


def test_parse_color_op_returns_the_all_neutral_op_recorded_not_none():
    """A recorded op whose values happen to equal the neutral defaults is
    still a *recorded* colour op, distinct from no colour op at all."""
    from negative_space.library.repo import _parse_color_op

    neutral = _color_params()
    parsed = _parse_color_op(neutral)
    assert parsed == neutral


def test_parse_color_op_none_for_a_reversing_curve():
    from negative_space.library.repo import _parse_color_op

    reversed_curve = _color_params(curve_blue_25=0.2, curve_blue_50=-0.2)
    assert _parse_color_op(reversed_curve) is None


def test_parse_color_op_none_for_an_out_of_range_value():
    from negative_space.library.repo import _parse_color_op

    out_of_range = _color_params(warmth=2.0)
    assert _parse_color_op(out_of_range) is None


# --- the `deband` op ---------------------------------------------------------


def _deband_params(**overrides):
    """A valid `deband` op with two regions, built from hand-made fits (no
    fitting needed to test the parser)."""
    import numpy as np

    from negative_space import deband

    def fit(window):
        n_cols = -(-int(window[2]) // deband.PITCH_PX)
        return deband.RegionFit(
            window=window,
            axis="vertical",
            block_px=deband.BLOCK_PX,
            pitch_px=deband.PITCH_PX,
            blocks=2,
            corr=np.full((2, n_cols, 3), 0.001, dtype=np.float32),
        )

    params = deband.deband_params(
        (900, 700),
        "vertical",
        [fit((0.0, 0.0, 600.0, 400.0, 0.0)), fit((100.0, 200.0, 640.0, 480.0, 1.5))],
        True,
        1.25,
        (1.3, 1.2, 1.4),
        ids=[3, 7],
    )
    params.update(overrides)
    return params


def test_deband_params_round_trip_through_the_log(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    params = _deband_params()

    recorded = repo.append_deband_edit(roll_dir, "rid-1-negative-01", params)

    assert recorded["op"] == repo.DEBAND_OP
    state = repo.net_edit_state(roll_dir, "rid-1-negative-01")
    assert state.deband == params
    assert [region["id"] for region in state.deband["regions"]] == [3, 7]
    assert state.deband["spans"] == [1.3, 1.2, 1.4]


def test_deband_op_coalesces_a_trailing_op_in_place(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    repo.append_deband_edit(roll_dir, "rid-1-negative-01", _deband_params())
    repo.append_deband_edit(
        roll_dir, "rid-1-negative-01", _deband_params(enabled=False, strength=0.5)
    )

    rows = [
        edit
        for edit in repo.edits_for(roll_dir, "rid-1-negative-01")
        if edit["op"] == repo.DEBAND_OP
    ]
    assert len(rows) == 1
    state = repo.net_edit_state(roll_dir, "rid-1-negative-01")
    assert state.deband["enabled"] is False
    assert state.deband["strength"] == 0.5


def test_deband_op_survives_a_rotation(roll_dir):
    """TIFF-space band geometry does not move when the display transform
    does."""
    _negative_in(roll_dir, "rid-1-negative-01")

    repo.append_deband_edit(roll_dir, "rid-1-negative-01", _deband_params())
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})

    state = repo.net_edit_state(roll_dir, "rid-1-negative-01")
    assert state.quarter_turns == 1
    assert state.deband == _deband_params()


def test_deband_unknown_keys_are_ignored(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    params = _deband_params(future_field="x")
    params["regions"][0]["future_region_field"] = 1

    validated = repo.validated_deband_params(params)

    assert "future_field" not in validated
    assert validated["regions"][0]["id"] == 3


def test_future_deband_fit_version_degrades_to_none(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")

    repo.append_edit(
        roll_dir,
        "rid-1-negative-01",
        repo.DEBAND_OP,
        _deband_params(fit_version=99),
    )

    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").deband is None
    with pytest.raises(ValueError, match="newer"):
        repo.validated_deband_params(_deband_params(fit_version=99))


def _break(key, value):
    def mutate(params):
        params[key] = value

    return mutate


def _break_region(key, value):
    def mutate(params):
        params["regions"][0][key] = value

    return mutate


def _duplicate_ids(params):
    params["regions"][1]["id"] = params["regions"][0]["id"]


@pytest.mark.parametrize(
    "mutate",
    [
        _break("fit_version", "1"),
        _break("enabled", 1),
        _break("strength", 2.0),
        _break("strength", -0.1),
        _break("strength", "1"),
        _break("axis", "diagonal"),
        _break("canvas", [900]),
        _break("canvas", [900.0, 700]),
        _break("spans", [1.0, 1.0]),
        _break("spans", [1.0, 0.0, 1.0]),
        _break("spans", None),
        _break("regions", {}),
        _break_region("id", 0),
        _break_region("id", True),
        _break_region("window", [0, 0, 100]),
        _break_region("window", [0, 0, 0, 100, 0]),
        _break_region("block_px", 0),
        _break_region("blocks", 0),
        _break_region("corr", ""),
        _break_region("corr", "not base64 !!"),
        # A table that decodes but is not the shape the window implies.
        _break_region("blocks", 3),
        _duplicate_ids,
    ],
)
def test_malformed_deband_params_are_rejected_and_replay_as_none(roll_dir, mutate):
    _negative_in(roll_dir, "rid-1-negative-01")
    params = _deband_params()
    mutate(params)

    with pytest.raises(ValueError):
        repo.validated_deband_params(params)
    with pytest.raises(ValueError):
        repo.append_deband_edit(roll_dir, "rid-1-negative-01", params)
    assert repo.edits_for(roll_dir, "rid-1-negative-01") == []

    repo.append_edit(roll_dir, "rid-1-negative-01", repo.DEBAND_OP, params)
    assert repo.net_edit_state(roll_dir, "rid-1-negative-01").deband is None


def test_non_object_deband_params_are_rejected():
    with pytest.raises(ValueError, match="object"):
        repo.validated_deband_params([])


# --- read-modify-write transactions -----------------------------------------
#
# `mutate_roll` is the primitive every roll writer converts to
# (docs/TRANSACTIONAL_WRITES_PLAN.md): the write lock is taken first, the roll
# is loaded fresh, only the caller's change is applied, and the save and
# commit share the transaction.


def _published_negative(negative_id: str, source_time: str):
    """A completed negative with a real capture time, so `sequence` ranks it."""
    from negative_space.roll_manifest import CaptureTime, NegativeRecord

    return NegativeRecord(
        negative_id=negative_id,
        run_id="run-1",
        members=[f"{negative_id}.NEF"],
        expected_output=f"{negative_id}.tif",
        fill_color=(0, 0, 0),
        status="completed",
        capture_time=CaptureTime(source_datetime_original=source_time),
    )


def test_mutate_roll_commits_fns_change_and_nothing_else(roll_dir):
    _negative_in(roll_dir, "rid-1-negative-01")
    _negative_in(roll_dir, "rid-1-negative-02")
    repo.append_edit(roll_dir, "rid-1-negative-02", repo.ROTATE_OP, {"direction": "cw"})
    before = repo.load_roll(roll_dir)

    manifest, result = repo.mutate_roll(
        roll_dir, lambda fresh: setattr(fresh, "roll_name", "Renamed") or "done"
    )

    assert result == "done"
    assert manifest.roll_name == "Renamed"
    after = repo.load_roll(roll_dir)
    assert after.roll_name == "Renamed"
    # The returned manifest is what was committed.
    assert after.to_dict() == manifest.to_dict()
    # Everything fn did not touch survives, including the other negative's edits.
    assert [n.to_dict() for n in after.negatives] == [
        n.to_dict() for n in before.negatives
    ]
    assert after.film == before.film
    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-02") == 1


def test_mutate_roll_persists_in_place_edits_to_nested_json(roll_dir):
    """`fn` edits dicts inside the loaded manifest in place; the save must
    still notice and write them."""
    _negative_in(roll_dir, "rid-1-negative-01")

    def set_output(fresh):
        fresh.negatives[0].output = {"name": "a.tif"}
        fresh.processing_params["gamma"] = 7

    def grow_output(fresh):
        fresh.negatives[0].output["size"] = 5

    repo.mutate_roll(roll_dir, set_output)
    repo.mutate_roll(roll_dir, grow_output)

    after = repo.load_roll(roll_dir)
    assert after.processing_params["gamma"] == 7
    assert after.negatives[0].output == {"name": "a.tif", "size": 5}


def test_mutate_roll_from_a_stale_snapshot_loses_no_update(roll_dir):
    from negative_space.roll_manifest import load_roll_manifest

    snapshot_a = load_roll_manifest(roll_dir)

    # Another writer adds a negative and edits it.
    def add_negative(fresh):
        from negative_space.roll_manifest_test import _negative

        fresh.negatives.append(_negative(negative_id="rid-1-negative-01"))

    repo.mutate_roll(roll_dir, add_negative)
    repo.append_edit(roll_dir, "rid-1-negative-01", repo.ROTATE_OP, {"direction": "cw"})

    # This writer's slow work ran against snapshot A; it applies only its own
    # value to the fresh roll.
    new_name = snapshot_a.roll_name + " (edited)"
    repo.mutate_roll(roll_dir, lambda fresh: setattr(fresh, "roll_name", new_name))

    after = repo.load_roll(roll_dir)
    assert after.roll_name == new_name
    assert [n.negative_id for n in after.negatives] == ["rid-1-negative-01"]
    assert repo.net_rotation_quarter_turns(roll_dir, "rid-1-negative-01") == 1


def test_mutate_roll_serializes_concurrent_writers(roll_dir):
    import threading

    thread_1_in_fn = threading.Event()
    release_thread_1 = threading.Event()
    thread_2_done = threading.Event()
    seen_by_thread_2: list[str] = []
    errors: list[BaseException] = []

    def first(fresh):
        fresh.roll_name = "from thread 1"
        thread_1_in_fn.set()
        # Hold the write lock until the test lets go (bounded, so a broken
        # test cannot hang).
        assert release_thread_1.wait(timeout=20)

    def second(fresh):
        seen_by_thread_2.append(fresh.roll_name)
        fresh.processing_params["gamma"] = 9

    def run_first():
        try:
            repo.mutate_roll(roll_dir, first)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def run_second():
        try:
            repo.mutate_roll(roll_dir, second)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            thread_2_done.set()

    thread_1 = threading.Thread(target=run_first, daemon=True)
    thread_2 = threading.Thread(target=run_second, daemon=True)
    try:
        thread_1.start()
        assert thread_1_in_fn.wait(timeout=20), "thread 1 never reached fn"
        thread_2.start()
        # Thread 2 is queued behind thread 1's write lock: it must not finish
        # while thread 1 is still inside its transaction.
        assert not thread_2_done.wait(timeout=1.0)
    finally:
        release_thread_1.set()
    thread_1.join(timeout=20)
    thread_2.join(timeout=20)

    assert not thread_1.is_alive()
    assert not thread_2.is_alive()
    assert errors == []
    # Thread 2 read the roll only after thread 1 committed.
    assert seen_by_thread_2 == ["from thread 1"]
    after = repo.load_roll(roll_dir)
    assert after.roll_name == "from thread 1"
    assert after.processing_params["gamma"] == 9


def test_mutate_roll_rolls_back_and_reraises_when_fn_raises(roll_dir):
    class Boom(Exception):
        pass

    boom = Boom("nope")

    def fn(fresh):
        fresh.roll_name = "half-applied"
        fresh.negatives.clear()
        raise boom

    _negative_in(roll_dir, "rid-1-negative-01")
    before = repo.load_roll(roll_dir)

    with pytest.raises(Boom) as excinfo:
        repo.mutate_roll(roll_dir, fn)

    assert excinfo.value is boom
    assert repo.load_roll(roll_dir).to_dict() == before.to_dict()
    # The write lock was released: the next writer is not blocked.
    repo.mutate_roll(roll_dir, lambda fresh: setattr(fresh, "roll_name", "after"))
    assert repo.load_roll(roll_dir).roll_name == "after"


def test_mutate_roll_recomputes_derived_state(roll_dir):
    from negative_space.roll_manifest import RunRecord

    def populate(fresh):
        fresh.runs.append(
            RunRecord(
                run_id="run-1",
                kind="stitch",
                status="complete",
                started_at="2026-08-02T00:00:00Z",
            )
        )
        # Appended later-first: capture time, not list order, decides rank.
        fresh.negatives.append(
            _published_negative("rid-1-negative-01", "2026-08-02T12:00:02")
        )
        fresh.negatives.append(
            _published_negative("rid-1-negative-02", "2026-08-02T12:00:01")
        )
        # A stale value the recompute must overwrite.
        fresh.negatives[0].sequence = 99

    before = repo.load_roll(roll_dir)
    manifest, _ = repo.mutate_roll(roll_dir, populate)

    assert [n.sequence for n in manifest.negatives] == [2, 1]
    assert [n.sequence for n in repo.load_roll(roll_dir).negatives] == [2, 1]
    assert manifest.updated_at != before.updated_at

    # Removing the first-ranked negative renumbers the survivor from fresh state.
    manifest, _ = repo.mutate_roll(
        roll_dir,
        lambda fresh: fresh.negatives.__delitem__(1),
    )
    assert [n.sequence for n in repo.load_roll(roll_dir).negatives] == [1]


def test_mutate_roll_can_identify_the_roll_by_id_and_move_its_folder(
    roll_dir, tmp_path
):
    new_dir = tmp_path / "Moved"
    roll_dir.rename(new_dir)

    manifest, _ = repo.mutate_roll(
        roll_id="rid-1",
        fn=lambda fresh: setattr(fresh, "roll_name", "Moved"),
        folder=new_dir,
    )

    assert manifest.roll_name == "Moved"
    assert repo.load_roll(new_dir).roll_id == "rid-1"
    with pytest.raises(repo.RollNotRegisteredError):
        repo.load_roll(roll_dir)


def test_mutate_roll_defaults_the_folder_to_the_one_loaded_from(roll_dir):
    repo.mutate_roll(roll_id="rid-1", fn=lambda fresh: None)
    assert repo.roll_registered(roll_dir)


def test_mutate_roll_requires_exactly_one_roll_identifier(roll_dir):
    with pytest.raises(ValueError):
        repo.mutate_roll(fn=lambda fresh: None)
    with pytest.raises(ValueError):
        repo.mutate_roll(roll_dir, lambda fresh: None, roll_id="rid-1")


def test_mutate_roll_on_an_unregistered_roll_raises(tmp_path):
    called = []
    with pytest.raises(repo.RollNotRegisteredError):
        repo.mutate_roll(tmp_path / "Nope", lambda fresh: called.append(1))
    with pytest.raises(repo.RollNotRegisteredError):
        repo.mutate_roll(roll_id="missing", fn=lambda fresh: called.append(1))
    assert called == []


def test_insert_roll_registers_a_new_roll_and_stamps_derived_state(tmp_path):
    directory = tmp_path / "Fresh"
    directory.mkdir()
    manifest = new_roll_manifest(roll_id="rid-new", roll_name="Fresh")
    manifest.updated_at = "2000-01-01T00:00:00Z"

    repo.insert_roll(directory, manifest)

    loaded = repo.load_roll(directory)
    assert loaded.roll_id == "rid-new"
    assert loaded.updated_at != "2000-01-01T00:00:00Z"


def test_insert_roll_refuses_a_duplicate_roll_id_or_folder(roll_dir, tmp_path):
    other_dir = tmp_path / "Other"
    other_dir.mkdir()

    with pytest.raises(repo.RollAlreadyRegisteredError) as same_id:
        repo.insert_roll(other_dir, new_roll_manifest(roll_id="rid-1", roll_name="X"))
    assert same_id.value.code == Code.ROLL_EXISTS
    assert not repo.roll_registered(other_dir)

    with pytest.raises(repo.RollAlreadyRegisteredError) as same_folder:
        repo.insert_roll(roll_dir, new_roll_manifest(roll_id="rid-2", roll_name="X"))
    assert same_folder.value.code == Code.ROLL_EXISTS
    # The existing roll is untouched.
    assert repo.load_roll(roll_dir).roll_id == "rid-1"
    assert repo.load_roll(roll_dir).roll_name == "Roll"


# --- BEGIN IMMEDIATE reaches SQLite -------------------------------------------


def _raw_connection(timeout_seconds: float):
    """A plain sqlite3 connection to the library database, outside
    SQLAlchemy, that begins transactions only when told to."""
    import sqlite3

    return sqlite3.connect(
        db.library_db_path(), timeout=timeout_seconds, isolation_level=None
    )


def test_begin_immediate_flag_takes_the_write_lock_before_any_write(roll_dir):
    import sqlite3

    from sqlalchemy import text

    engine = db.open_engine()
    probe = _raw_connection(timeout_seconds=0.1)
    try:
        with engine.connect().execution_options(
            **{db.SQLITE_IMMEDIATE_OPTION: True}
        ) as holder:
            # A bare SELECT: under a deferred BEGIN this would take no lock.
            holder.execute(text("SELECT 1"))
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                probe.execute("BEGIN IMMEDIATE")
        # Released on close: the same begin now succeeds.
        probe.execute("BEGIN IMMEDIATE")
        probe.execute("ROLLBACK")
    finally:
        probe.close()


def test_a_plain_session_begins_deferred_and_holds_no_write_lock(roll_dir):
    from sqlalchemy import text

    engine = db.open_engine()
    probe = _raw_connection(timeout_seconds=0.1)
    try:
        with engine.connect() as reader:
            reader.execute(text("SELECT 1"))
            # No immediate flag: the read took no write lock, so a second
            # connection can still begin (and commit) a write.
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("ROLLBACK")
    finally:
        probe.close()


def test_begin_immediate_waits_for_the_write_lock_then_proceeds(roll_dir):
    import threading
    import time

    from sqlalchemy import text

    engine = db.open_engine()
    waiter_started = threading.Event()
    waiter_done = threading.Event()
    outcome: list[object] = []

    def wait_for_lock():
        connection = _raw_connection(timeout_seconds=20)
        try:
            waiter_started.set()
            started = time.monotonic()
            connection.execute("BEGIN IMMEDIATE")
            outcome.append(time.monotonic() - started)
            connection.execute("ROLLBACK")
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)
        finally:
            connection.close()
            waiter_done.set()

    thread = threading.Thread(target=wait_for_lock, daemon=True)
    with engine.connect().execution_options(
        **{db.SQLITE_IMMEDIATE_OPTION: True}
    ) as holder:
        holder.execute(text("SELECT 1"))
        thread.start()
        assert waiter_started.wait(timeout=20)
        # While the holder's immediate transaction is open, the waiter waits.
        assert not waiter_done.wait(timeout=0.5)
    assert waiter_done.wait(timeout=20)
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], float)
    assert outcome[0] >= 0.3


def test_migration_0023_renames_the_version_columns():
    import sqlite3

    db.open_engine()
    path = db.library_db_path()
    db.reset_engine_cache()
    with sqlite3.connect(path) as connection:
        _undo_0023_rename(connection)
        connection.execute("UPDATE alembic_version SET version_num = '0022'")

    db.open_engine()
    db.reset_engine_cache()
    with sqlite3.connect(path) as connection:
        for table in ("rolls", "rig_profiles"):
            columns = {
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            assert "negative_space_version" in columns
            assert "scanny_boy_version" not in columns
