"""Status line rendering (formatting; I/O limited to stat() of skills/checkpoint and the optional passthrough)."""
import os
import re
import subprocess
import time

from . import actions

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
CODES = {"green": "32", "yellow": "33", "orange": "38;5;208", "red": "1;31", "grey": "90", "dim": "2"}


def human(n):
    if n is None:
        return "?"
    n = float(n)
    if n >= 1_000_000:
        v = n / 1_000_000
        return ("%.1fM" % v).replace(".0M", "M")
    if n >= 1000:
        v = n / 1000
        return ("%.1fk" % v) if v < 100 else ("%dk" % round(v))
    return "%d" % n


def visible_len(s):
    return len(_ANSI.sub("", s))


def truncate(s, width):
    if width <= 0 or visible_len(s) <= width:
        return s
    out, count, i = [], 0, 0
    while i < len(s) and count < width - 1:
        m = _ANSI.match(s, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(s[i])
        count += 1
        i += 1
    return "".join(out) + "…\x1b[0m"


class Painter:
    def __init__(self, enabled):
        self.enabled = enabled

    def __call__(self, text, color):
        if not self.enabled or not color:
            return text
        return "\x1b[%sm%s\x1b[0m" % (CODES[color], text)


def color_enabled(cfg):
    return bool(cfg.get("color")) and not os.environ.get("NO_COLOR") and os.environ.get("CHM_COLOR") != "0"


def bar(pct, width, thresholds):
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    return "█" * filled + "░" * (width - filled)


def ctx_color(pct, cfg):
    if pct >= cfg["critical_pct"]:
        return "red"
    if pct >= cfg["checkpoint_pct"]:
        return "orange"
    if pct >= cfg["monitor_pct"]:
        return "yellow"
    return "green"


def render(st, result, cfg, columns=None, now=None):
    """Return the status line text: two lines, plus an action line only when there is something to do."""
    p = Painter(color_enabled(cfg))
    columns = columns or 120
    d = actions.decide(st, result, cfg, now if now is not None else time.time())
    sample = st.get("last_sample")
    model = (st.get("model") or {}).get("display") or (sample or {}).get("model") or "Claude"
    h = result["history"]
    state, color = d["state"], d["color"]

    # ---- line 1: context
    if sample and result.get("invalidated"):
        was = "was %d%%" % round(sample["pct"])
        full1 = mid1 = "%s │ CTX %s" % (model, p("— measuring after compaction (%s)" % was, "grey"))
        min1 = "%s CTX %s" % (model, p("—", "grey"))
    elif sample:
        pct = sample["pct"]
        ac = result.get("ac_window")
        stale = result["stale"]
        provisional = sample.get("pct_source") == "provisional"
        mark = "~" if (stale or provisional or sample.get("pct_source") == "rebased") else ""
        pct_txt = p("%s%d%%" % (mark, round(pct)), "grey" if stale else ctx_color(pct, cfg))
        b = p(bar(pct, cfg["bar_width"], None), "grey" if stale else ctx_color(pct, cfg))
        frac = "%s/%s" % (human(sample["tokens"]), ("~" + human(ac)) if ac else "?")
        model_pct = 100.0 * sample["tokens"] / sample["window"] if sample.get("window") else None
        tail = " · %d%% of %s model" % (round(model_pct), human(sample["window"])) if model_pct is not None else ""
        upd = p(" updating", "grey") if stale else ""
        full1 = "%s │ CTX %s %s (%s)%s%s" % (model, b, pct_txt, frac, p(tail, "dim"), upd)
        mid1 = "%s │ CTX %s %s (%s)%s" % (model, b, pct_txt, frac, upd)
        min1 = "%s CTX %s" % (model, pct_txt)
    else:
        full1 = mid1 = "%s │ CTX %s" % (model, p("— (no measurement yet)", "grey"))
        min1 = "%s CTX —" % model

    # ---- line 2: history + recommendation
    if h["total"]:
        parts = []
        if h["auto"]:
            parts.append("A%d" % h["auto"])
        if h["manual"]:
            parts.append("M%d" % h["manual"])
        if h["idle"]:
            parts.append("I%d" % h["idle"])
        comp = "Compacts %d (%s)" % (h["total"], " ".join(parts))
        if h["inherited"]:
            comp ="Compacts %d (%s; %d inherited)" % (h["total"], " ".join(parts), h["inherited"])
        red = h["last_reduction"]
        res = h["residuals"][-1] if h["residuals"] else None
        last_bits = []
        if red is not None:
            last_bits.append(("last −%d%%" % round(red)) if red >= 0 else ("last +%d%%" % round(-red)))
        if res is not None:
            last_bits.append("→ %d%%" % round(res))
        last_txt = " ".join(last_bits)
    else:
        comp, last_txt = "Compacts 0", ""
    st_txt = p(state, color)
    reason = result["reasons"][0][0] if result["reasons"] and result["state"] not in ("CONTINUE",) else ""
    segs = [comp] + ([last_txt] if last_txt else []) + [st_txt]
    full2 = " │ ".join(segs)
    if cfg.get("show_reason") and reason:
        full2 += p(" · " + reason, "dim")
    if d["note"]:
        full2 += p(" · " + d["note"], "green" if d["state"] not in (actions.SAVED, actions.HANDOFF_READY) else "dim")
    mid2 = " │ ".join(segs)
    min2 = "C%d %s" % (h["total"], st_txt)

    cmd = d["command"]
    if columns >= 100:
        l1, l2 = full1, full2
        if cmd and d["state"] in (actions.SAVED, actions.HANDOFF_READY):
            l3 = "Action: %s" % p(cmd, color) + (p(" · " + d["extra"], "dim") if d["extra"] else "")
        elif cmd:
            l3 = "Action: %s" % p(cmd, color)
            for bit in (d["extra"], d["when"]):  # the background-agents caution goes first: it must stay visible
                if bit:
                    l3 += p(" · " + bit, "dim")
        else:
            l3 = None
    elif columns >= 60:
        l1, l2 = mid1, mid2
        l3 = ("→ " + p(cmd, color) + (p(" · " + d["extra"], "dim") if d["extra"] else "")) if cmd else None
    else:
        if not cmd or d["state"] in (actions.SAVED, actions.HANDOFF_READY):
            return truncate("%s │ %s" % (min1, min2), columns)
        first = cmd if cmd == actions.RESTORE else re.sub(r" <.*?>", "", cmd.split(" → ")[0])  # first step only,
        # e.g. /session-handoff, /compact; a ready handoff keeps its whole restore route (never a bare /clear)
        ctx = "CTX " + min1.split(" CTX ", 1)[-1]
        for cand in ("%s │ %s → %s" % (min1, min2, p(first, color)),  # everything
                     "%s │ %s → %s" % (ctx, min2, p(first, color)),   # without the model name
                     "%s │ C%d → %s" % (ctx, h["total"], p(first, color))):  # without the state name
            if visible_len(cand) <= columns:
                return cand
        return truncate("C%d → %s" % (h["total"], p(first, color)), columns)
    out = truncate(l1, columns) + "\n" + truncate(l2, columns)
    return out + ("\n" + truncate(l3, columns) if l3 else "")


def passthrough(command, raw_stdin, timeout_ms):
    """Run a pre-existing status line command with the same stdin; return its output or ''."""
    if not command:
        return ""
    try:
        out = subprocess.run(command, shell=True, input=raw_stdin, capture_output=True,
                             timeout=timeout_ms / 1000.0)
        if out.returncode != 0:
            return ""
        return out.stdout.decode("utf-8", "replace").rstrip("\n")
    except (subprocess.TimeoutExpired, OSError):
        return ""
