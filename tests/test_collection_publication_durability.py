"""Durability and ownership checks for collection publication."""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from spendguard.platform import distribution_user_site as publication_module


def run_collection_publication_durability_checks():
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-publication-') as work:
        destination = Path(work) / 'embeddings.jsonl'
        ordering = []
        original_fsync = os.fsync
        original_publish = publication_module.publish_distribution_restore_exclusive

        def record_collection_fsync(fd):
            ordering.append('directory' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')
            original_fsync(fd)

        def record_collection_rename(*args, **kwargs):
            ordering.append('rename')
            return original_publish(*args, **kwargs)

        with patch.object(publication_module.os, 'fsync', side_effect=record_collection_fsync), \
             patch.object(publication_module, 'publish_distribution_restore_exclusive', side_effect=record_collection_rename):
            publication_module.publish_distribution_stream_exclusive(destination, ['one\n'], {}, '{name}.{state}')
        assert ordering == ['file', 'directory', 'rename', 'file', 'directory'], ordering
        destination.unlink()

        child = subprocess.run([sys.executable, __file__, 'crash', str(destination)], check=False)
        assert child.returncode != 0
        abandoned = set(destination.parent.iterdir())
        assert len(abandoned) == 1, abandoned
        publication_module.publish_distribution_stream_exclusive(destination, ['two\n'], {}, '{name}.{state}')
        assert set(destination.parent.iterdir()) == {destination}
        destination.unlink()

        entered, release = threading.Event(), threading.Event()
        failures = []

        def held_collection_lines():
            entered.set()
            release.wait()
            yield 'active\n'

        def publish_held_collection():
            try:
                publication_module.publish_distribution_stream_exclusive(destination, held_collection_lines(), {}, '{name}.{state}')
            except RuntimeError as error:
                failures.append(str(error))

        thread = threading.Thread(target=publish_held_collection)
        thread.start()
        entered.wait()
        active = set(destination.parent.iterdir())
        assert len(active) == 1
        try:
            publication_module.publish_distribution_stream_exclusive(destination, ['other\n'], {}, '{name}.{state}')
            assert all(path.exists() for path in active)
        finally:
            release.set()
            thread.join()
        assert failures and destination.read_text() == 'other\n'
    print('collection publication durability: PASS')


def crash_during_collection_stage(destination):
    def interrupted_collection_lines():
        yield 'retained\n'
        os._exit(os.EX_SOFTWARE)
    publication_module.publish_distribution_stream_exclusive(Path(destination), interrupted_collection_lines(), {}, '{name}.{state}')


if __name__ == '__main__':
    if len(sys.argv) > 1:
        crash_during_collection_stage(sys.argv[2])
    else:
        run_collection_publication_durability_checks()
