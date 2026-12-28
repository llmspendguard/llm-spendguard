#!/usr/bin/env python3
"""Build a fresh SQLite catalog artifact from the committed SQL seed.

The binary (catalog.sqlite) is a DISPOSABLE build artifact of the reviewable, committed
catalog_seed.sql — never committed. The wheel builds it via setup.py's build_py; dev and CI
(editable installs) build it on demand through ensure_catalog_database, called by the test
harness entry points (tests/conftest.py and scripts/test/chunked_suite.py).
"""
import argparse
import hashlib
import os
import pathlib
import sqlite3
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
REFERENCE_DATA_DIRECTORY = REPO_ROOT / "src" / "spendguard" / "store" / "reference_data"
DEFAULT_SEED_SOURCE = REFERENCE_DATA_DIRECTORY / "catalog_seed.sql"
DEFAULT_DATABASE_OUTPUT = REFERENCE_DATA_DIRECTORY / "catalog.sqlite"
CATALOG_BUILD_PROVENANCE_TABLE = "catalog_build_provenance"
CATALOG_BUILD_SEED_DIGEST_KEY = "seed_sha256"


def catalog_database_matches_seed(seed_source, database_output):
    """Check the content identity recorded by the builder, including for legacy artifacts without a digest."""
    seed_source, database_output = pathlib.Path(seed_source), pathlib.Path(database_output)
    if not seed_source.exists():
        return database_output.exists()
    if not database_output.exists():
        return False
    try:
        connection = sqlite3.connect(":memory:")
        try:
            connection.deserialize(database_output.read_bytes())
            stored = connection.execute(
                f"SELECT value FROM {CATALOG_BUILD_PROVENANCE_TABLE} WHERE key = ?",
                (CATALOG_BUILD_SEED_DIGEST_KEY,)).fetchone()
        finally:
            connection.close()
    except sqlite3.DatabaseError:
        return False
    return bool(stored and stored[0] == hashlib.sha256(seed_source.read_bytes()).hexdigest())


def build_catalog_database(seed_source, database_output):
    """Build the SQLite artifact from the seed and atomically install it at database_output.

    Writes to a per-call UNIQUE temp file in the destination directory and os.replace()s it into
    place, so concurrent callers (parallel pytest workers, chunked_suite children) converge on
    identical content without colliding on a shared temp path. Returns the emitted model-row count.
    Raises ValueError when the seed yields no models; cleans up the temp file on any failure.
    """
    database_output = pathlib.Path(database_output)
    database_output.parent.mkdir(parents=True, exist_ok=True)
    temporary_fd, temporary_name = tempfile.mkstemp(
        prefix=database_output.name + ".", suffix=".tmp", dir=str(database_output.parent))
    os.close(temporary_fd)
    temporary_output = pathlib.Path(temporary_name)
    try:
        with sqlite3.connect(":memory:") as connection:
            seed_bytes = pathlib.Path(seed_source).read_bytes()
            connection.executescript(seed_bytes.decode("utf-8"))
            model_count = connection.execute("SELECT COUNT(*) FROM models").fetchone()[0]
            if model_count <= 0:
                raise ValueError("built catalog contains no models")
            connection.execute(f"CREATE TABLE {CATALOG_BUILD_PROVENANCE_TABLE} (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute(f"INSERT INTO {CATALOG_BUILD_PROVENANCE_TABLE} (key, value) VALUES (?, ?)",
                               (CATALOG_BUILD_SEED_DIGEST_KEY, hashlib.sha256(seed_bytes).hexdigest()))
            connection.commit()
            temporary_output.write_bytes(connection.serialize())
        temporary_output.replace(database_output)
    except BaseException:
        temporary_output.unlink(missing_ok=True)
        raise
    return model_count


def ensure_catalog_database(seed_source=DEFAULT_SEED_SOURCE, database_output=DEFAULT_DATABASE_OUTPUT):
    """Build the artifact unless its recorded seed digest matches the adjacent source."""
    seed_source = pathlib.Path(seed_source)
    database_output = pathlib.Path(database_output)
    fresh = catalog_database_matches_seed(seed_source, database_output)
    if not fresh:
        build_catalog_database(seed_source, database_output)
    return database_output


def build_catalog_database_cli(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=pathlib.Path, default=DEFAULT_SEED_SOURCE)
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_DATABASE_OUTPUT)
    args = parser.parse_args(argv)
    count = build_catalog_database(args.seed, args.output)
    print(f"built model_rows={count} output={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(build_catalog_database_cli())
