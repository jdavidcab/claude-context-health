"""Adapter for Claude Code's transcript JSONL (an INTERNAL, undocumented format).

Everything that depends on that format lives here. If Anthropic changes it,
only this module degrades: callers get fewer facts, never wrong ones, and the
hooks + status line keep working on their own.

Privacy: lines are pre-filtered by byte substrings and only numeric metadata,
timestamps, trigger names and uuids are extracted. Message text is never
decoded into the result and nothing textual is persisted.
"""
import json
import os
import re
import time
from datetime import datetime

ADAPTER_VERSION = 1
_BOUNDARY = b'"compact_boundary"'
_DERIVED = b'"derived-from"'
_ASSISTANT = b'"type":"assistant"'
_USAGE_KEY = b'"usage":{'
_TS_KEY = b'"timestamp":"'
_DECODER = json.JSONDecoder()
_MODEL_RE = re.compile(rb'"model":"(claude-[A-Za-z0-9.\-]+)"')


def parse_ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _line_ts(line):
    i = line.rfind(_TS_KEY)  # top-level timestamp is the last one in real lines
    if i < 0:
        return None
    j = line.find(b'"', i + len(_TS_KEY))
    if j < 0:
        return None
    return parse_ts(line[i + len(_TS_KEY):j].decode("ascii", "ignore"))


def _usage_tokens(line):
    """Context size of an assistant API call: input + cache read + cache creation."""
    i = line.rfind(_USAGE_KEY)  # message.usage follows message.content
    if i < 0:
        return None
    try:
        usage, _ = _DECODER.raw_decode(line[i + len(b'"usage":'):].decode("utf-8", "ignore"))
    except ValueError:
        return None
    if not isinstance(usage, dict):
        return None
    total = 0
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        v = usage.get(key)
        if isinstance(v, int):
            total += v
    return total or None


def _boundary(line):
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if rec.get("type") != "system" or rec.get("subtype") != "compact_boundary":
        return None
    cm = rec.get("compactMetadata")
    if not isinstance(cm, dict):
        return None
    ints = lambda k: cm.get(k) if isinstance(cm.get(k), int) else None  # noqa: E731
    trigger = cm.get("trigger") if cm.get("trigger") in ("manual", "auto") else None
    return {
        "uuid": rec.get("uuid") if isinstance(rec.get("uuid"), str) else None,
        "ts": parse_ts(rec.get("timestamp")),
        "trigger": trigger,
        "pre_tokens": ints("preTokens"),
        "post_summary_tokens": ints("postTokens"),
        "duration_ms": ints("durationMs"),
        "precomputed": cm.get("precomputed") is True,
    }


def _derived_vias(line):
    try:
        rec = json.loads(line)
    except ValueError:
        return []
    out = []
    for s in rec.get("sessions") or []:
        if isinstance(s, dict) and isinstance(s.get("via"), str):
            out.append((s.get("id") if isinstance(s.get("id"), str) else None, s["via"]))
    return out


def scan(path, prev=None, max_bytes=256 * 1024 * 1024, budget_s=None):
    """Incrementally scan a transcript.

    Returns (result, scan_state). result = {"boundaries": [...], "derived_via": [...],
    "post_contexts": {uuid: tokens}, "last_assistant_ts": float|None, "reset": bool,
    "error": str|None}. Boundaries carry "gap_s": seconds since the previous
    assistant API call (for idle classification).
    """
    result = {"boundaries": [], "derived_via": [], "post_contexts": {}, "last_assistant_ts": None,
              "reset": False, "error": None}
    prev = dict(prev or {})
    try:
        st = os.stat(path)
    except OSError as exc:
        result["error"] = "transcript unavailable: %s" % exc.strerror
        return result, prev
    offset = prev.get("offset", 0)
    if prev.get("path") != path or prev.get("ino") != st.st_ino or st.st_size < offset \
            or prev.get("adapter") != ADAPTER_VERSION:
        prev = {"path": path, "ino": st.st_ino, "offset": 0, "last_assistant_ts": None,
                "awaiting": None, "adapter": ADAPTER_VERSION}
        offset = 0
        result["reset"] = True
    if st.st_size == offset:
        result["last_assistant_ts"] = prev.get("last_assistant_ts")
        return result, prev
    last_ts = prev.get("last_assistant_ts")
    awaiting = prev.get("awaiting")
    consumed = 0
    deadline = (time.monotonic() + budget_s) if budget_s else None
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break  # partial line still being written; pick it up next time
                consumed += len(line)
                if deadline and (consumed & 0xFFFF) < len(line) and time.monotonic() > deadline:
                    result["partial"] = True  # resume from this offset on the next call
                    break
                if consumed > max_bytes:
                    result["error"] = "transcript scan truncated at %d bytes" % max_bytes
                    break
                if _BOUNDARY in line:
                    b = _boundary(line)
                    if b:
                        b["gap_s"] = (b["ts"] - last_ts) if (b["ts"] and last_ts) else None
                        result["boundaries"].append(b)
                        awaiting = b["uuid"]
                    continue
                if _ASSISTANT in line and _USAGE_KEY in line and b'"isSidechain":true' not in line:
                    tokens = _usage_tokens(line)
                    if tokens:
                        ts = _line_ts(line)
                        if ts:
                            last_ts = ts
                        if awaiting:
                            result["post_contexts"][awaiting] = tokens
                            awaiting = None
                    continue
                if _DERIVED in line:
                    for pid, via in _derived_vias(line):
                        result["derived_via"].append(via)
                        if pid:
                            result.setdefault("derived_from", []).append(pid)
    except OSError as exc:
        result["error"] = "transcript read failed: %s" % exc.strerror
        return result, prev
    prev.update({"offset": offset + consumed, "ino": st.st_ino, "last_assistant_ts": last_ts,
                 "awaiting": awaiting})
    result["last_assistant_ts"] = last_ts
    return result, prev


def timeline(path):
    """Yield ("usage", ts, tokens, model_id) and ("boundary", boundary) in file order.

    Used only by the offline retrospective evaluation (`retro`)."""
    last_ts = None
    try:
        with open(path, "rb") as f:
            for line in f:
                if _BOUNDARY in line:
                    b = _boundary(line)
                    if b:
                        b["gap_s"] = (b["ts"] - last_ts) if (b["ts"] and last_ts) else None
                        yield ("boundary", b)
                elif _ASSISTANT in line and _USAGE_KEY in line and b'"isSidechain":true' not in line:
                    tokens = _usage_tokens(line)
                    ts = _line_ts(line)
                    if tokens and ts:
                        last_ts = ts
                        m = _MODEL_RE.search(line)
                        yield ("usage", ts, tokens, m.group(1).decode("ascii", "ignore") if m else None)
    except OSError:
        return


def boundary_keys(path, max_bytes=64 * 1024 * 1024):
    """Set of boundary uuids in a transcript (used to detect inherited compactions)."""
    keys = set()
    try:
        if os.path.getsize(path) > max_bytes:
            return keys
        with open(path, "rb") as f:
            for line in f:
                if _BOUNDARY in line:
                    b = _boundary(line)
                    if b and b["uuid"]:
                        keys.add(b["uuid"])
    except OSError:
        pass
    return keys


def first_timestamp(path, max_lines=2000):
    try:
        with open(path, "rb") as f:
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                ts = _line_ts(line)
                if ts:
                    return ts
    except OSError:
        pass
    return None


_WRITE_TOOLS = ("Write", "Edit", "MultiEdit")


def tool_use_persisted(path, tool_use_id, max_bytes=8 * 1024 * 1024):
    """Is the assistant line carrying this tool call already in the transcript? (Other records name the id earlier:
    2.1.352 writes a `call-started` line when the tool starts, before the assistant message itself.)"""
    if not path or not tool_use_id:
        return False
    needle = tool_use_id.encode("utf-8")
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            for line in f:
                if needle not in line or _ASSISTANT not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                content = (rec.get("message") or {}).get("content") if rec.get("type") == "assistant" else None
                if any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") == tool_use_id
                       for b in (content if isinstance(content, list) else [])):
                    return True
    except OSError:
        return False
    return False


def doc_evidence(path, doc_path, since_ts=None, max_bytes=32 * 1024 * 1024):
    """Proof that this session itself wrote a document: its last main-thread Write/Edit/MultiEdit call on that
    exact file at or after since_ts. Returns {"ts", "tokens"} or None. (A Bash command naming the file is not
    proof: reading or validating a document names it too.)

    Only the tail of the transcript is read, only lines containing the document's file name are decoded, and
    only the tool name, the target path, the timestamp and the call's usage numbers are kept."""
    doc_path = os.path.realpath(doc_path)
    name = os.path.basename(doc_path).encode("utf-8")
    found = None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            start = max(0, size - max_bytes)
            f.seek(start)
            if start:
                f.readline()  # skip a partial first line
            for line in f:
                if name not in line or _ASSISTANT not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("isSidechain") or rec.get("type") != "assistant":
                    continue
                ts = parse_ts(rec.get("timestamp"))
                if ts is None or (since_ts is not None and ts < since_ts):
                    continue
                content = (rec.get("message") or {}).get("content")
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                    if block.get("name") in _WRITE_TOOLS and isinstance(inp.get("file_path"), str) and \
                            os.path.realpath(inp["file_path"]) == doc_path:
                        found = {"ts": ts, "tokens": _usage_tokens(line)}
    except OSError:
        return None
    return found
