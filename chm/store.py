"""Per-session state persistence.

One JSON file per session id (no cross-session mixing), guarded by an fcntl lock
file and written atomically (temp file + fsync + os.replace) so a crash or a
concurrent reader never sees a half-written file. Corrupt files are quarantined
and the session restarts from an empty state that is marked as partial.
"""
import contextlib
import errno
import fcntl
import json
import os
import re
import time

from . import config

SCHEMA = 1
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def valid_session_id(sid):
    return isinstance(sid, str) and bool(_SID_RE.match(sid))


def sessions_dir():
    return os.path.join(config.state_dir(), "sessions")


def ensure_dirs():
    for d in (config.state_dir(), sessions_dir()):
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass


def _path(sid):
    if not valid_session_id(sid):
        raise ValueError("invalid session id")
    return os.path.join(sessions_dir(), sid + ".json")


def new_state(sid, now=None):
    now = now if now is not None else time.time()
    return {
        "schema": SCHEMA,
        "session_id": sid,
        "created_at": now,
        "updated_at": now,
        "origin": {"kind": "unknown", "fork_time": None, "observed_start": False},
        "history": "unknown",          # complete | reconstructed | partial | unknown
        "cwd": None,
        "transcript_path": None,
        "model": None,
        "models_seen": [],
        "last_sample": None,
        "last_activity_ts": None,
        "stale_since": None,
        "peak": None,
        "ac_window": None,               # {"lo": int, "hi": int, "model": str}
        "samples": [],                   # [[ts, tokens]] ring buffer
        "pending_compact": None,
        "compactions": [],
        "unconfirmed_attempts": 0,
        "transcript_scan": None,
        "engine": None,
        "hooks_seen": {},
        "notes": [],
    }


def load(sid):
    """Read-only load without locking. Returns None if absent or unreadable."""
    try:
        with open(_path(sid), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            return None
        return data
    except (OSError, ValueError):
        return None


def _quarantine(path):
    try:
        os.replace(path, "%s.corrupt-%d" % (path, int(time.time())))
    except OSError:
        pass


def _read_for_update(path, sid, now):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("schema") == SCHEMA and data.get("session_id") == sid:
            return data
        raise ValueError("schema mismatch")
    except FileNotFoundError:
        return new_state(sid, now)
    except (OSError, ValueError):
        _quarantine(path)
        st = new_state(sid, now)
        st["history"] = "partial"
        st["notes"].append("previous state was corrupt and was quarantined")
        return st


def write_atomic(path, data):
    tmp = "%s.tmp-%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def session(sid, blocking=True, timeout=3.0, now=None):
    """Lock, load, yield, and save a session's state.

    Yields None when the lock is not obtained in non-blocking mode (the caller
    then renders from a read-only snapshot instead of waiting).
    """
    ensure_dirs()
    path = _path(sid)
    lock_fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if not blocking or time.time() >= deadline:
                    yield None
                    return
                time.sleep(0.01)
        now = now if now is not None else time.time()
        st = _read_for_update(path, sid, now)
        before = json.dumps(st, sort_keys=True)
        yield st
        if json.dumps(st, sort_keys=True) != before:
            st["updated_at"] = now
            write_atomic(path, st)
    finally:
        os.close(lock_fd)


def list_sessions():
    try:
        names = os.listdir(sessions_dir())
    except OSError:
        return []
    return [n[:-5] for n in names if n.endswith(".json")]


def prune(retention_days, now=None):
    """Delete session files (and stale locks/quarantines) older than retention. Runs at most daily."""
    now = now if now is not None else time.time()
    marker = os.path.join(config.state_dir(), ".last-prune")
    try:
        if now - os.path.getmtime(marker) < 86400:
            return 0
    except OSError:
        pass
    removed = 0
    cutoff = now - retention_days * 86400
    try:
        names = os.listdir(sessions_dir())
    except OSError:
        names = []
    for name in names:
        if name.endswith(".lock"):
            continue  # removed together with its session file below
        p = os.path.join(sessions_dir(), name)
        try:
            if os.path.getmtime(p) < cutoff:
                os.unlink(p)
                removed += 1
                if name.endswith(".json"):
                    with contextlib.suppress(OSError):
                        os.unlink(p + ".lock")
        except OSError:
            pass
    try:
        with open(marker, "w") as f:
            f.write(str(int(now)))
    except OSError:
        pass
    return removed
