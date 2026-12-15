"""Durability and ownership checks for collection publication."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-collection-publication-durability-")
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

if os.environ.get('SPENDGUARD_PUBLICATION_TEST_CHILD') != '1':
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-publication-home-') as home:
        environment = dict(os.environ, HOME=home, SPENDGUARD_HOME=home, SPENDGUARD_PUBLICATION_TEST_CHILD='1')
        raise SystemExit(subprocess.call([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                                         cwd=home, env=environment))

from spendguard.platform import distribution_user_site as publication_module

COMPLETE_COLLECTION = {'state': 'COMPLETE'}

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
            publication_module.publish_distribution_stream_exclusive(destination, ['one\n'], COMPLETE_COLLECTION, '{name}.{state}')
        assert ordering == ['file', 'directory', 'rename', 'file', 'directory'], ordering
        destination.unlink()

        child = subprocess.run([sys.executable, __file__, 'crash', str(destination)], check=False)
        assert child.returncode != 0
        abandoned = set(destination.parent.iterdir())
        assert len(abandoned) == 1, abandoned
        publication_module.publish_distribution_stream_exclusive(destination, ['two\n'], COMPLETE_COLLECTION, '{name}.{state}')
        assert set(destination.parent.iterdir()) == abandoned | {destination}
        destination.unlink()
        for path in abandoned:
            path.unlink()

        def fail_after_row():
            yield 'paid\n'
            raise ValueError('interrupted')

        try:
            publication_module.publish_distribution_stream_exclusive(destination, fail_after_row(), COMPLETE_COLLECTION, '{name}.{state}')
            raise AssertionError('failed stream was published')
        except RuntimeError as error:
            retained = next(destination.parent.iterdir())
            assert str(retained) in str(error) and retained.read_text() == 'paid\n'
        publication_module.publish_distribution_stream_exclusive(destination, ['retry\n'], COMPLETE_COLLECTION, '{name}.{state}')
        assert retained.read_text() == 'paid\n'
        destination.unlink()
        retained.unlink()

        original_fdopen = publication_module.os.fdopen

        class PartialCollectionWrite:
            def __init__(self, output):
                self.output = output

            def __enter__(self):
                self.output.__enter__()
                return self

            def __exit__(self, *args):
                return self.output.__exit__(*args)

            def fileno(self):
                return self.output.fileno()

            def write(self, line):
                self.output.write(line)
                self.output.flush()
                raise OSError('partial write')

        with patch.object(publication_module.os, 'fdopen',
                          side_effect=lambda *args, **kwargs: PartialCollectionWrite(original_fdopen(*args, **kwargs))):
            try:
                publication_module.publish_distribution_stream_exclusive(destination, ['paid\n'], COMPLETE_COLLECTION, '{name}.{state}')
                raise AssertionError('partial write succeeded')
            except RuntimeError as error:
                retained = next(destination.parent.iterdir())
                assert str(retained) in str(error) and retained.read_text() == ''
        retained.unlink()

        fsync_calls = []
        def fail_after_rename(fd):
            fsync_calls.append(fd)
            if len(fsync_calls) == 3:
                raise OSError('sync failed')
            original_fsync(fd)
        with patch.object(publication_module.os, 'fsync', side_effect=fail_after_rename):
            try:
                publication_module.publish_distribution_stream_exclusive(destination, ['published\n'], COMPLETE_COLLECTION, '{name}.{state}')
                raise AssertionError('fsync failure was hidden')
            except RuntimeError as error:
                assert str(destination) in str(error) and 'durability unconfirmed' in str(error)
        assert destination.read_text() == 'published\n'
        destination.unlink()

        entered, release = threading.Event(), threading.Event()
        failures = []

        def held_collection_lines():
            entered.set()
            release.wait()
            yield 'active\n'

        def publish_held_collection():
            try:
                publication_module.publish_distribution_stream_exclusive(destination, held_collection_lines(), COMPLETE_COLLECTION, '{name}.{state}')
            except RuntimeError as error:
                failures.append(str(error))

        thread = threading.Thread(target=publish_held_collection)
        thread.start()
        entered.wait()
        active = set(destination.parent.iterdir())
        assert len(active) == 1
        try:
            publication_module.publish_distribution_stream_exclusive(destination, ['other\n'], COMPLETE_COLLECTION, '{name}.{state}')
            assert all(path.exists() for path in active)
        finally:
            release.set()
            thread.join()
        assert failures and destination.read_text() == 'other\n'
    with tempfile.TemporaryFile(buffering=0) as stream:
        class FailOneEmbedGroupWrite:
            def __init__(self, target, failure):
                self.target, self.failure = target, failure

            def fileno(self):
                return self.target.fileno()

            def write(self, payload):
                if self.failure:
                    failure, self.failure = self.failure, None
                    self.target.write(payload[:1])
                    raise failure('injected group failure')
                return self.target.write(payload)

        for failure in (MemoryError, RecursionError, OverflowError):
            stream.seek(0)
            stream.truncate()
            stream.write(b'prior\n')
            stream.flush()
            wrapped = FailOneEmbedGroupWrite(stream, failure)
            count = publication_module._write_distribution_collection_group(
                wrapped, ('id', 'first\nsecond\n'), lambda custom_id, error: 'gap\n')
            stream.seek(0)
            assert count == 1 and stream.read() == b'prior\ngap\n'
        stream.seek(0)
        stream.truncate()
        stream.write(b'prior\n')
        stream.flush()
        try:
            publication_module._write_distribution_collection_group(
                FailOneEmbedGroupWrite(stream, OSError), ('id', 'first\nsecond\n'),
                lambda custom_id, error: 'gap\n')
            raise AssertionError('staging OSError was hidden')
        except OSError:
            stream.seek(0)
            assert stream.read() == b'prior\n'
        stream.seek(0)
        stream.truncate()
        records = iter([('same', 'first\n', False), ('same', 'gap\n', True),
                        ('next', 'next\n', False)])
        count = publication_module._stream_distribution_collection_rows(
            stream, records, lambda custom_id, error: 'gap\n')
        stream.seek(0)
        assert count == 2 and stream.read() == b'gap\nnext\n'
        for failure in (MemoryError, RecursionError, OverflowError, OSError):
            stream.seek(0)
            stream.truncate()
            failures = []
            def note_embed_gap_write_failure(custom_id, error, gap_failed=False, *, failures=failures):
                failures.append((custom_id, type(error), gap_failed))
                return None
            wrapped = FailOneEmbedGroupWrite(stream, failure)
            count = publication_module._stream_distribution_collection_rows(
                wrapped, iter([('id', 'gap\n', True), ('next', 'next\n', False)]),
                note_embed_gap_write_failure)
            stream.seek(0)
            assert count == 1 and stream.read() == b'next\n'
            assert failures == [('id', failure, True)]
    print('collection publication durability: PASS')


def crash_during_collection_stage(destination):
    def interrupted_collection_lines():
        yield 'retained\n'
        os._exit(os.EX_SOFTWARE)
    publication_module.publish_distribution_stream_exclusive(Path(destination), interrupted_collection_lines(), COMPLETE_COLLECTION, '{name}.{state}')


if __name__ == '__main__':
    if len(sys.argv) > 1:
        crash_during_collection_stage(sys.argv[2])
    else:
        run_collection_publication_durability_checks()
