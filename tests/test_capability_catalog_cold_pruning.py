"""Cold cache entries are reclaimed safely and rebuilt when needed."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-catalog-cold-pruning-")
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from unittest.mock import patch

from spendguard.interface import capability_catalog_connection as catalog
from spendguard.interface import capability_ast_source_extraction as sources

CACHE_MAX_AGE_DAYS = 7
SECONDS_PER_DAY = 24 * 60 * 60
OLD_AGE_DAYS = CACHE_MAX_AGE_DAYS + 1


def verify_cold_catalog_pruning_and_rebuild():
    with tempfile.TemporaryDirectory(prefix="sg-catalog-pruning-") as temporary:
        home = Path(temporary).resolve()
        cache = home / "catalog"
        cache.mkdir()
        keys = {name: hashlib.sha256(name.encode()).hexdigest() for name in ("old", "current", "recent", "held")}
        now = time.time()
        old = now - OLD_AGE_DAYS * SECONDS_PER_DAY
        for name, key in keys.items():
            (cache / (key + ".sqlite3")).write_bytes(name.encode())
            (cache / (key + catalog.CAPABILITY_SIGNATURE_SUFFIX)).write_text(json.dumps({"key": key}))
            (cache / (key + catalog.CAPABILITY_SIGNATURE_SUFFIX + ".lock")).touch()
            (cache / (key + ".lock")).touch()
            if name != "recent":
                os.utime(cache / (key + ".sqlite3"), (old, old))
                os.utime(cache / (key + catalog.CAPABILITY_SIGNATURE_SUFFIX), (old, old))
        shared_index = cache / ("source-tree" + catalog.CAPABILITY_SIGNATURE_SUFFIX)
        shared_index.write_text(json.dumps({"key": keys["old"]}))
        (cache / (shared_index.name + ".lock")).touch()
        locks_before = {path.name: path.stat().st_ino for path in cache.glob("*.lock")}
        with patch.dict(os.environ, {"SPENDGUARD_CAPABILITY_CATALOG_DIR": str(cache)}), \
                patch.object(sources, "capability_catalog_source_key", return_value=keys["current"]):
            with (cache / (keys["held"] + ".lock")).open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                assert catalog.prune_cold_capability_catalogs(home, CACHE_MAX_AGE_DAYS, now) == 1
                assert not (cache / (keys["old"] + ".sqlite3")).exists()
                assert not (cache / (keys["old"] + catalog.CAPABILITY_SIGNATURE_SUFFIX)).exists()
                assert not shared_index.exists()
                for name in ("current", "recent", "held"):
                    assert (cache / (keys[name] + ".sqlite3")).exists()
                assert locks_before == {path.name: path.stat().st_ino for path in cache.glob("*.lock")}
            def compile_test_catalog(destination, key):
                with sqlite3.connect(destination) as connection:
                    connection.execute("CREATE TABLE compile_meta (key TEXT, value TEXT)")
                    connection.execute("INSERT INTO compile_meta VALUES (?, ?)", ("source_content_hash", key))
            with patch.object(catalog, "capability_compile_checked_cache", side_effect=compile_test_catalog):
                connection = catalog.capability_open_or_compile_cache(keys["old"])
                connection.close()
                rebuilt = cache / (keys["old"] + ".sqlite3")
                assert rebuilt.exists()
                os.utime(rebuilt, (old, old))
                connection = catalog.capability_open_cached_catalog(keys["old"])
                connection.close()
                assert catalog.prune_cold_capability_catalogs(home, CACHE_MAX_AGE_DAYS, now) == 1
                assert rebuilt.exists(), "a recently read entry must remain"
    print("cold catalog prune, preservation, held lock, and rebuild: PASS")


if __name__ == "__main__":
    verify_cold_catalog_pruning_and_rebuild()
