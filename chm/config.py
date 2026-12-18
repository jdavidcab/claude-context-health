"""Configuration: built-in defaults merged with an optional user JSON file.

Invalid user values never crash the monitor: each bad key is dropped, the default
is kept, and a warning is recorded so `doctor` and `report` can show it.
"""
import json
import os

DEFAULTS = {
    # Context thresholds, as % of the auto-compact window (Claude Code's used_percentage).
    "monitor_pct": 40,
    "checkpoint_pct": 55,
    "evaluate_compact_pct": 65,
    "critical_pct": 85,
    # Band hysteresis: a context band is left only when usage drops this many points below it.
    "hysteresis_pp": 5,
    # Compaction-history rules.
    "compactions_checkpoint": 2,
    "compactions_handoff": 3,
    "compactions_new_session": 5,
    "residual_checkpoint_pct": 30,
    "residual_handoff_pct": 45,
    "min_reduction_pct": 50,
    # The low-reduction rule only applies to compactions that started at or above this % of the
    # auto-compact window: in small sessions the fixed system/tool overhead makes any compaction
    # look ineffective (observed: 33k -> 35k in a fresh session).
    "reduction_rule_min_pre_pct": 40,
    "residual_rise_pp": 5,
    # A registered checkpoint / handoff stops counting after the context grew this many points of the
    # auto-compact window since it was written (or after any later compaction, or if its file changed).
    "checkpoint_refresh_growth_pp": 20,
    # Stricter for handoffs: a ready handoff turns the next step into /clear, so unrecorded work costs more.
    "handoff_refresh_growth_pp": 10,
    "rapid_recompact_minutes": 30,
    # An auto compaction preceded by this much inactivity is classified as idle (estimated).
    "idle_gap_minutes": 20,
    # Documented default of CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS (overridden by that env var when set).
    "idle_compact_min_tokens": 200000,
    # Rendering.
    "color": True,
    "bar_width": 10,
    "show_reason": True,
    # Optional pre-existing status line command whose output is printed above ours.
    "passthrough_command": None,
    "passthrough_timeout_ms": 500,
    # Housekeeping.
    "retention_days": 90,
    "max_compactions_per_session": 200,
}

_INT_KEYS = {k for k, v in DEFAULTS.items() if isinstance(v, int) and not isinstance(v, bool)}
_BOOL_KEYS = {k for k, v in DEFAULTS.items() if isinstance(v, bool)}
_PCT_KEYS = {k for k in DEFAULTS if k.endswith("_pct") or k.endswith("_pp")}


def root_dir():
    return os.environ.get("CHM_ROOT") or os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def claude_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def state_dir():
    return os.environ.get("CHM_STATE_DIR") or os.path.join(root_dir(), "state")


def config_path():
    return os.environ.get("CHM_CONFIG") or os.path.join(root_dir(), "config.json")


def _validate(key, value):
    if key not in DEFAULTS:
        return False, "unknown key"
    if key in _BOOL_KEYS:
        return isinstance(value, bool), "expected boolean"
    if key in _INT_KEYS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, "expected number"
        if key not in _PCT_KEYS and not float(value).is_integer():
            return False, "expected integer"
        if value < (1 if key in ("max_compactions_per_session", "retention_days", "bar_width") else 0):
            return False, "out of range"
        if key in _PCT_KEYS and value > 100:
            return False, "must be <= 100"
        return True, ""
    if key == "passthrough_command":
        return value is None or (isinstance(value, str) and value.strip() != ""), "expected string or null"
    return True, ""


def load(path=None):
    """Return (config dict, list of warnings)."""
    cfg = dict(DEFAULTS)
    warnings = []
    path = path or config_path()
    if not os.path.exists(path):
        return cfg, warnings
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        if not isinstance(user, dict):
            raise ValueError("top level must be an object")
    except (OSError, ValueError) as exc:
        return cfg, ["config.json ignored: %s" % exc]
    for key, value in user.items():
        if key.startswith("_"):  # comments
            continue
        ok, why = _validate(key, value)
        if ok:
            cfg[key] = value
        else:
            warnings.append("config key %r ignored: %s" % (key, why))
    order = ["monitor_pct", "checkpoint_pct", "evaluate_compact_pct", "critical_pct"]
    vals = [cfg[k] for k in order]
    if vals != sorted(vals):
        warnings.append("context thresholds not ascending; defaults used for them")
        for k in order:
            cfg[k] = DEFAULTS[k]
    return cfg, warnings
