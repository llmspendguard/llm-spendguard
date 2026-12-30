"""Record product uses in bounded local JSON Lines segments."""

import contextvars
from datetime import datetime, timezone
from functools import wraps
import fcntl
import getpass
import gzip
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
import heapq
from urllib.parse import urlsplit

USE_LOG_SESSION_KEYS = ("SPENDGUARD_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID")
USE_LOG_OPTION_TOKEN = re.compile(r"-{1,2}[A-Za-z][A-Za-z0-9_-]*\Z")  # Fixed CLI option grammar, not a meaning decision.
USE_LOG_LOCK_WAIT_SECONDS = 0.5
USE_LOG_LOCK_RETRY_SECONDS = 0.01
USE_LOG_APPEND_RETRY_LIMIT = 8
USE_LOG_READ_RELIST_LIMIT = 8
USE_LOG_DEFAULT_READ_LIMIT = 100
USE_LOG_TAIL_CHUNK_BYTES = 4096
# File times can lag the clock: a few milliseconds on Linux, up to two seconds on the coarsest file systems.
USE_LOG_FILE_TIME_LAG_SECONDS = 2.0
_USE_CURRENT = contextvars.ContextVar("spendguard_use", default=None)
_USE_WARNING_LOCK = threading.Lock()
_USE_WARNED = False
_USE_LAST_FAILURE = None


def use_log_path():
    from .config_store import USE_LOG_FILENAME, active_spendguard_home
    return active_spendguard_home() / USE_LOG_FILENAME


def use_log_failure():
    return _USE_LAST_FAILURE


def _use_log_warn(exc, *, action="write"):
    global _USE_WARNED, _USE_LAST_FAILURE
    _USE_LAST_FAILURE = f"{type(exc).__name__}: {exc}"
    with _USE_WARNING_LOCK:
        if not _USE_WARNED:
            _USE_WARNED = True
            print(f"spendguard: use log {action} failed: {_USE_LAST_FAILURE}", file=sys.stderr)


def _use_segments(path):
    for candidate in path.parent.glob(path.name + ".[0-9]*"):
        suffix = candidate.name[len(path.name) + 1:]
        if suffix.endswith(".gz"):
            number, kind = suffix[:-3], "gzip"
        elif suffix.endswith(".pending"):
            number, kind = suffix[:-8], "pending"
        else:
            continue
        if number.isdecimal() and int(number) > 0:
            yield int(number), kind, candidate


def _pack_use_segment(pending, packed):
    temporary = packed.with_name(packed.name + ".tmp." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as output:
            with gzip.GzipFile(fileobj=output, mode="wb", filename="", mtime=0) as compressed:
                with pending.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        compressed.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, packed)
        pending.unlink()
    finally:
        temporary.unlink(missing_ok=True)


def _append_use_line(path, line):
    # A writer can time out on the rotation lock and open the old inode.
    # The packer reads only after rename, so a matching pathname after write
    # proves this line was written before that inode could be packed.
    # A missing or changed pathname leaves the write uncertain: retry it.
    for _ in range(USE_LOG_APPEND_RETRY_LIMIT):
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
            if os.write(fd, line) != len(line):
                raise OSError("short atomic use-log append")
            written = os.fstat(fd)
            try:
                current = os.stat(path)
            except FileNotFoundError:
                current = None
            if current is not None and (written.st_dev, written.st_ino) == (current.st_dev, current.st_ino):
                return
        finally:
            os.close(fd)
    raise OSError("use log rotated during every bounded append attempt")


def _append_use_record(record):
    from .config_store import USE_LOG_MAX_BYTES_DEFAULT, USE_LOG_MAX_BYTES_ENVIRONMENT_KEY
    path = use_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    lock_fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        deadline = time.monotonic() + USE_LOG_LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _append_use_line(path, line)
                    return
                time.sleep(min(remaining, USE_LOG_LOCK_RETRY_SECONDS))
        segments = list(_use_segments(path))
        for number, kind, pending in segments:
            if kind == "pending":
                packed = path.with_name(f"{path.name}.{number}.gz")
                if packed.exists():
                    pending.unlink()
                else:
                    _pack_use_segment(pending, packed)
        maximum = int(os.environ.get(USE_LOG_MAX_BYTES_ENVIRONMENT_KEY, USE_LOG_MAX_BYTES_DEFAULT))
        if path.exists() and path.stat().st_size + len(line) > maximum:
            number = max((number for number, _, _ in segments), default=0) + 1
            pending = path.with_name(f"{path.name}.{number}.pending")
            os.replace(path, pending)
            _pack_use_segment(pending, path.with_name(f"{path.name}.{number}.gz"))
        _append_use_line(path, line)
    finally:
        if locked:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _write_use_record(record):
    try:
        _append_use_record(record)
    except Exception as exc:
        _use_log_warn(exc)


def use_argument_metadata(arguments):
    result = {}
    if not isinstance(arguments, dict):
        return result
    for name, value in arguments.items():
        if isinstance(value, (int, float, bool)):
            result[str(name)] = {"value": value}
        elif isinstance(value, str):
            result[str(name)] = {"length": len(value)}
        elif value is None:
            result[str(name)] = {}
        else:
            result[str(name)] = {"length": len(value)} if hasattr(value, "__len__") else {}
    return result


def cli_use_argument_metadata(argv):
    args = {}
    for index, arg in enumerate(argv):
        name, separator, value = arg.partition("=")
        if USE_LOG_OPTION_TOKEN.fullmatch(name):
            args[name] = value if separator else True
        else:
            args[f"argument_{index}"] = arg
    return use_argument_metadata(args)


class DeferredHttpUse:
    """Close one HTTP use after the handler has set its response status."""

    def __init__(self, surface, operation, known_operations, status, version, error_scrubber):
        self.surface = surface
        self.operation = operation
        self.known_operations = known_operations
        self.status = status
        self.version = version
        self.error_scrubber = error_scrubber
        self.state = None

    def begin(self, arguments=None):
        metadata = dict(arguments or {})
        known = self.operation in self.known_operations
        if not known:
            metadata["operation"] = {"length": len(self.operation)}
        self.state = begin_use(self.surface, self.operation if known else "(unknown)", metadata,
                               version=self.version, error_scrubber=self.error_scrubber, serving_request=True)

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, exc, _traceback):
        if self.state is None:
            self.begin()
        if exc is not None:
            finish_use(self.state, "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed", error=exc)
            return False
        status = self.status()
        if status is None:
            finish_use(self.state, "failed", error=RuntimeError("response status unavailable"))
            return False
        outcome = ("ok" if status < 400 else "unauthorized" if status == 401 else
                   "not found" if status == 404 else "refused" if status in (402, 413) else "failed")
        finish_use(self.state, outcome, http_status=status,
                   error=RuntimeError("request failed") if status >= 400 else None)
        return False


def logged_web_request(known_operations, *, version, error_scrubber, deferred=False):
    """Wrap one web handler with a single use record and a response outcome."""
    def decorate(method):
        @wraps(method)
        def record_web_request_use(handler):
            route = urlsplit(handler.path).path
            with DeferredHttpUse("web", route, known_operations, lambda: getattr(handler, "_use_status", None),
                                 version, error_scrubber) as use:
                handler._begin_logged_web_use = use.begin
                if not deferred:
                    use.begin()
                return method(handler)
        return record_web_request_use
    return decorate


def begin_use(surface, operation, arguments=None, *, client_name=None, version=None, error_scrubber=None,
              serving_request=False):
    current = _USE_CURRENT.get()
    if current is not None and (not serving_request or current["serving_request"]):
        return None
    state = {"id": uuid.uuid4().hex, "started": time.monotonic(), "calls": [],
             "lock": threading.Lock(), "error_scrubber": error_scrubber,
             "serving_request": serving_request}
    state["token"] = _USE_CURRENT.set(state)
    try:
        record = {"event": "start", "use_id": state["id"],
                  "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                  "surface": surface, "operation": operation, "arguments": arguments or {},
                  "pid": os.getpid(), "user": getpass.getuser(),
                  "host": socket.gethostname(), "cwd": os.getcwd()}
        if version is not None:
            record["version"] = version
        session = next((os.environ[key] for key in USE_LOG_SESSION_KEYS if os.environ.get(key)), None)
        if session:
            record["session_id"] = session
        if client_name:
            record["client_name"] = client_name
        _write_use_record(record)
    except Exception as exc:
        _use_log_warn(exc)
    return state


def attach_use_call_id(call_id):
    state = _USE_CURRENT.get()
    if state is not None:
        with state["lock"]:
            state["calls"].append(call_id)


def finish_use(state, outcome, *, exit_code=None, http_status=None, error=None):
    if state is None:
        return
    try:
        record = {"event": "end", "use_id": state["id"],
                  "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                  "duration_ms": round((time.monotonic() - state["started"]) * 1000, 3),
                  "outcome": outcome, "ledger_call_ids": list(state["calls"])}
        if exit_code is not None:
            record["exit_code"] = exit_code
        if http_status is not None:
            record["http_status"] = int(http_status)
        if error is not None:
            record["error_type"] = type(error).__name__
            scrubber = state["error_scrubber"]
            if scrubber is not None:
                record["error"] = scrubber(str(error), engine="regex")
        _write_use_record(record)
    except Exception as exc:
        _use_log_warn(exc)
    finally:
        try:
            _USE_CURRENT.reset(state["token"])
        except Exception as exc:
            _use_log_warn(exc)


def _normalize_use_log_utc_bound(value):
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("use-log time filters require a UTC offset")
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def latest_use_log_timestamp():
    """Read the last event from the live file, or from the newest packed segment."""
    path = use_log_path()
    sources = [path]
    if path.parent.exists():
        segments = sorted(_use_segments(path), reverse=True)
        sources.extend(candidate for _, kind, candidate in segments if kind == "gzip")
    for source in sources:
        try:
            if source.suffix == ".gz":
                with gzip.open(source, "rb") as stream:
                    latest = None
                    for line in stream:
                        latest = line
            else:
                with source.open("rb") as stream:
                    position = stream.seek(0, os.SEEK_END)
                    chunks = []
                    while position:
                        size = min(position, USE_LOG_TAIL_CHUNK_BYTES)
                        position -= size
                        stream.seek(position)
                        chunks.insert(0, stream.read(size))
                        lines = b"".join(chunks).rstrip(b"\n").split(b"\n")
                        if len(lines) > 1 or position == 0:
                            break
                    latest = lines[-1] if position or chunks else None
            if latest:
                return json.loads(latest)["time"]
        except (OSError, UnicodeError, ValueError, KeyError):
            continue
    return "never"


def _matched_use_record(start, end, since, until, surface, operation, outcome):
    record = {**start, **(end or {"outcome": "unfinished"})}
    record["time"] = start["time"]
    if end:
        record["end_time"] = end["time"]
    if since is not None and record["time"] < since:
        return None
    if until is not None and record["time"] > until:
        return None
    for key, expected in (("surface", surface), ("operation", operation), ("outcome", outcome)):
        if expected is not None and record[key] != expected:
            return None
    return record


def _scan_use_log_source(source, starts, retain, filters):
    unreadable = 0
    try:
        opener = gzip.open if source.suffix == ".gz" else open
        with opener(source, "rt", encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                    if item["event"] == "start":
                        starts[item["use_id"]] = item
                    elif item["event"] == "end":
                        start = starts.pop(item["use_id"], None)
                        if start is not None:
                            retain(_matched_use_record(start, item, *filters))
                    else:
                        unreadable += 1
                except (ValueError, KeyError, TypeError):
                    unreadable += 1
    except (OSError, UnicodeError):
        unreadable += 1
    return unreadable


def _inventory_use_log_sources(path):
    # Segment names reveal pending-to-packed transitions; live identity also
    # catches a rename followed by creation of a new file at the same path.
    segments = sorted(_use_segments(path)) if path.parent.exists() else []
    packed_numbers = {number for number, kind, _ in segments if kind == "gzip"}
    sources = [candidate for number, kind, candidate in segments
               if kind == "gzip" or number not in packed_numbers]
    try:
        live = path.stat()
    except FileNotFoundError:
        live_identity = None
    else:
        live_identity = (live.st_dev, live.st_ino)
        sources.append(path)
    return sources, (tuple(segments), live_identity)


def _scan_use_log_inventory(sources, requested, since_epoch, filters):
    starts, unreadable = {}, 0
    recent = []
    matched = 0
    sequence = 0

    def retain(record):
        nonlocal matched, sequence
        if record is None:
            return
        matched += 1
        sequence += 1
        if requested is None:
            recent.append((record["time"], sequence, record))
        elif requested:
            entry = (record["time"], sequence, record)
            if len(recent) < requested:
                heapq.heappush(recent, entry)
            elif entry > recent[0]:
                heapq.heapreplace(recent, entry)

    for source in sources:
        try:
            if since_epoch is not None and source.stat().st_mtime + USE_LOG_FILE_TIME_LAG_SECONDS < since_epoch:
                continue
            unreadable += _scan_use_log_source(source, starts, retain, filters)
        except (OSError, UnicodeError):
            unreadable += 1
    for start in starts.values():
        retain(_matched_use_record(start, None, *filters))
    records = [row for _, _, row in sorted(recent)]
    return {"records": records, "matched": matched, "unreadable_lines": unreadable,
            "bound_applied": matched > len(records)}


def read_use_log(*, since: str | None = None, until: str | None = None,
                 surface: str | None = None, operation: str | None = None,
                 outcome: str | None = None, limit: int | None = USE_LOG_DEFAULT_READ_LIMIT) -> dict:
    """Read matched use records, newest last, including compressed history and unfinished starts.

    since and until are inclusive UTC timestamps. surface, operation and outcome match recorded values.
    limit returns only the newest requested records, while matched counts every matching use.
    None explicitly requests all records; the default bounds MCP answers.
    unreadable_lines counts damaged JSONL lines or segments that could not be read.
    """
    since = _normalize_use_log_utc_bound(since)
    until = _normalize_use_log_utc_bound(until)
    path = use_log_path()
    requested = None if limit is None else max(0, int(limit))
    since_epoch = datetime.fromisoformat(since).timestamp() if since else None
    filters = (since, until, surface, operation, outcome)
    # A pending segment can become gzip after listing but before open. Rebuild
    # the result from a fresh inventory whenever rotation changed the sources.
    for attempt in range(USE_LOG_READ_RELIST_LIMIT):
        sources, inventory = _inventory_use_log_sources(path)
        result = _scan_use_log_inventory(sources, requested, since_epoch, filters)
        if _inventory_use_log_sources(path)[1] != inventory:
            if attempt + 1 < USE_LOG_READ_RELIST_LIMIT:
                continue
            _use_log_warn(OSError("use log changed during every bounded read attempt"), action="read")
        return result
