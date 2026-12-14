"""The library database: a single SQLite store (SQLAlchemy + Alembic) that
replaces `negative-space-roll.json` as the durable record of every roll.

The database lives at `~/Library/Application Support/NegativeSpace/library.db`
for the packaged helper, and at `.../NegativeSpace-Dev/library.db` for anything
run from source (overridable for tests and debug builds through
`NEGATIVE_SPACE_LIBRARY_DB`).
The domain objects it persists are still `roll_manifest.py`'s dataclasses —
this package is a persistence layer, not a second domain model — so the
pipelines keep reading and writing `RollManifest` exactly as before, and the
`roll info` event payload is unchanged.
"""
