"""Idempotent installer / uninstaller.

Touches only what it owns, identified by MARKER in hook/status line commands:
  * user settings.json: 4 hook entries (SessionStart, SessionEnd, PreCompact, PostCompact), plus 2 Bash tool
    hooks (PostToolUse, PostToolUseFailure) that run only for session-handoff's validator (`if` filter),
    appended next to existing hooks, plus the statusLine (a previous one is kept as passthrough)
  * ~/.claude/skills/context-health (diagnostic skill)
  * ~/.claude/skills/session-handoff (vendored upstream + documented local patch)
  * ~/.local/bin/context-health (CLI wrapper, only if ~/.local/bin exists)
Every run backs up settings.json first and records what it did in install-manifest.json.
"""
import difflib
import json
import os
import re
import shutil
import sys
import time

from . import config

MARKER = "context-health/bin/chm.py"
SKILL_MARKER = "context-health-installer"
EVENTS = ("SessionStart", "SessionEnd", "PreCompact", "PostCompact")
TOOL_EVENTS = ("PostToolUse", "PostToolUseFailure")
TOOL_IF = "Bash(*validate_handoff.py*)"  # Claude Code spawns the hook only for these Bash commands
HOOK_TIMEOUT_S = 10
TOOL_HOOK_TIMEOUT_S = 15


def _paths(opts):
    cdir = config.claude_dir()
    root = config.root_dir()
    return {
        "root": root,
        "settings": opts.get("settings_file") or os.path.join(cdir, "settings.json"),
        "skills": opts.get("skills_dir") or os.path.join(cdir, "skills"),
        "bin_dir": opts.get("bin_dir") if "bin_dir" in opts else os.path.join(os.path.expanduser("~"), ".local", "bin"),
        "manifest": os.path.join(root, "install-manifest.json"),
        "backups": os.path.join(root, "backups"),
    }


def _python(explicit=None):
    """A stable interpreter path (not the versioned Homebrew Cellar path, which changes on upgrade)."""
    if sys.version_info < (3, 8):
        raise SystemExit("Python >= 3.8 required, found %s" % sys.version.split()[0])
    for cand in (explicit, shutil.which("python3"), sys.executable):
        if cand and os.path.isabs(cand) and os.access(cand, os.X_OK):
            return cand
    raise SystemExit("python3 not found")


def _cmd(py, root, *args):
    return '"%s" -I -S "%s" %s' % (py, os.path.join(root, "bin", "chm.py"), " ".join(args))


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _dump(obj):
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def _write(path, text, mode=0o600):
    tmp = path + ".chm-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _is_mine(handler):
    return MARKER in (handler.get("command") or "")


def strip_mine(settings):
    """Remove every hook handler and status line owned by the monitor. Returns removed count."""
    removed = 0
    hooks = settings.get("hooks")
    if isinstance(hooks, dict):
        for ev in list(hooks):
            groups = hooks[ev]
            if not isinstance(groups, list):
                continue
            new_groups = []
            for g in groups:
                hs = g.get("hooks") if isinstance(g, dict) else None
                if not isinstance(hs, list):
                    new_groups.append(g)
                    continue
                keep = [h for h in hs if not (isinstance(h, dict) and _is_mine(h))]
                removed += len(hs) - len(keep)
                if keep:
                    g = dict(g, hooks=keep)
                    new_groups.append(g)
                elif not hs:
                    new_groups.append(g)
            if new_groups:
                hooks[ev] = new_groups
            else:
                del hooks[ev]
        if not hooks:
            del settings["hooks"]
    sl = settings.get("statusLine")
    if isinstance(sl, dict) and _is_mine(sl):
        del settings["statusLine"]
        removed += 1
    return removed


def apply_mine(settings, py, root):
    if not isinstance(settings.get("hooks"), dict):
        settings["hooks"] = {}
    hooks = settings["hooks"]
    for ev in EVENTS:
        if not isinstance(hooks.get(ev), list):
            hooks[ev] = []
        hooks[ev].append(
            {"hooks": [{"type": "command", "command": _cmd(py, root, "hook", ev), "timeout": HOOK_TIMEOUT_S}]})
    for ev in TOOL_EVENTS:
        if not isinstance(hooks.get(ev), list):
            hooks[ev] = []
        hooks[ev].append({"matcher": "Bash", "hooks": [{"type": "command", "if": TOOL_IF,
                                                        "command": _cmd(py, root, "hook", ev),
                                                        "timeout": TOOL_HOOK_TIMEOUT_S}]})
    settings["statusLine"] = {"type": "command", "command": _cmd(py, root, "statusline"), "padding": 0}


def _forget_previous_statusline(manifest, dry):
    prev = manifest.pop("previous_statusline", None)
    if not prev or dry:
        return
    cfg_path = config.config_path()
    user_cfg = _load_json(cfg_path, {}) or {}
    if user_cfg.get("passthrough_command") == prev.get("command"):
        user_cfg.pop("passthrough_command")
        _write(cfg_path, _dump(user_cfg))


def _diff(a, b, name):
    return "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), name + " (before)", name + " (after)"))


def _backup(p, src, label):
    os.makedirs(p["backups"], mode=0o700, exist_ok=True)
    dst = os.path.join(p["backups"], "%s.%s" % (label, time.strftime("%Y%m%d-%H%M%S")))
    n = 0
    while os.path.exists(dst if n == 0 else "%s.%d" % (dst, n)):
        n += 1
    dst = dst if n == 0 else "%s.%d" % (dst, n)
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst)
        os.chmod(dst, 0o600)
    return dst


# ---------------------------------------------------------------- skills

def _skill_is_mine(path):
    return os.path.exists(os.path.join(path, ".installed-by")) and \
        SKILL_MARKER in open(os.path.join(path, ".installed-by"), encoding="utf-8").read()


def patch_session_handoff(text):
    """Local patch (documented in PROVENANCE.md): explicit-only invocation + absolute script paths."""
    if "disable-model-invocation:" not in text.split("---", 2)[1]:
        text = re.sub(r"^(description: .*)$", r"\1\ndisable-model-invocation: true", text, count=1, flags=re.M)
    return re.sub(r"\bpython scripts/(\w+\.py)", r'python3 "${CLAUDE_SKILL_DIR}/scripts/\1"', text)


def _install_skill(p, name, build, manifest, dry):
    dst = os.path.join(p["skills"], name)
    actions = []
    if os.path.lexists(dst) and not _skill_is_mine(dst):
        if dry:
            actions.append("would back up existing skill %s" % dst)
        else:
            b = _backup(p, dst, "skill-" + name)
            manifest.setdefault("skills_backed_up", {})[name] = b
            shutil.rmtree(dst) if os.path.isdir(dst) and not os.path.islink(dst) else os.unlink(dst)
            actions.append("backed up existing skill %s -> %s" % (dst, b))
    if dry:
        actions.append("would install skill %s" % dst)
        return actions
    tmp = dst + ".chm-new"
    if os.path.exists(tmp):
        shutil.rmtree(tmp)
    build(tmp)
    with open(os.path.join(tmp, ".installed-by"), "w", encoding="utf-8") as f:
        f.write("%s %s\n" % (SKILL_MARKER, time.strftime("%Y-%m-%dT%H:%M:%S")))
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(p["skills"], exist_ok=True)
    os.replace(tmp, dst)
    if name not in manifest.setdefault("skills_installed", []):
        manifest["skills_installed"].append(name)
    actions.append("installed skill %s" % dst)
    return actions


def _build_context_health(p, py):
    def build(tmp):
        os.makedirs(tmp)
        src = open(os.path.join(p["root"], "skill", "context-health", "SKILL.md"), encoding="utf-8").read()
        cmd = _cmd(py, p["root"], "report", "--session", "${CLAUDE_SESSION_ID}")
        with open(os.path.join(tmp, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(src.replace("@@REPORT_CMD@@", cmd)
                    .replace("@@ALLOWED@@", "Bash(%s *)" % _cmd(py, p["root"], "report").rstrip()))
    return build


def _build_session_checkpoint(p, py):
    def build(tmp):
        os.makedirs(tmp)
        src = open(os.path.join(p["root"], "skill", "session-checkpoint", "SKILL.md"), encoding="utf-8").read()
        scaffold = '"%s" "%s"' % (py, os.path.join(p["skills"], "session-handoff", "scripts", "create_handoff.py"))
        sid = "${CLAUDE_SESSION_ID}"
        allowed = "Bash(%s *), Bash(%s *)" % (scaffold, _cmd(py, p["root"], "checkpoint").rstrip())
        with open(os.path.join(tmp, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(src.replace("@@INFO_CMD@@", _cmd(py, p["root"], "checkpoint", "info", "--session", sid))
                    .replace("@@DONE_CMD@@", _cmd(py, p["root"], "checkpoint", "done", "--session", sid, "--file"))
                    .replace("@@SCAFFOLD@@", scaffold).replace("@@ALLOWED@@", allowed))
    return build


def _build_session_handoff(p):
    def build(tmp):
        shutil.copytree(os.path.join(p["root"], "vendor", "session-handoff"), tmp)
        for dirpath, _, files in os.walk(tmp):
            for fn in files:
                if fn.endswith(".md"):
                    fp = os.path.join(dirpath, fn)
                    with open(fp, encoding="utf-8") as f:
                        t = f.read()
                    nt = patch_session_handoff(t) if fn == "SKILL.md" and dirpath == tmp else \
                        re.sub(r"\bpython scripts/(\w+\.py)", r'python3 "${CLAUDE_SKILL_DIR}/scripts/\1"', t)
                    if nt != t:
                        with open(fp, "w", encoding="utf-8") as f:
                            f.write(nt)
        shutil.copy2(os.path.join(p["root"], "vendor", "session-handoff.LICENSE"), os.path.join(tmp, "LICENSE"))
        shutil.copy2(os.path.join(p["root"], "docs", "SESSION_HANDOFF_PROVENANCE.md"), os.path.join(tmp, "PROVENANCE.md"))
    return build


# ---------------------------------------------------------------- commands

def install(opts):
    p = _paths(opts)
    py = _python(opts.get("python"))
    dry = opts.get("dry_run")
    manifest = _load_json(p["manifest"], {}) or {}
    out = []
    original_text = open(p["settings"], encoding="utf-8").read() if os.path.exists(p["settings"]) else "{}\n"
    settings = json.loads(original_text)
    if not isinstance(settings, dict):
        raise SystemExit("settings.json is not a JSON object; refusing to modify it")
    prev_sl = settings.get("statusLine")
    if "statusLine" not in settings:
        _forget_previous_statusline(manifest, dry)  # user removed it meanwhile: don't resurrect it
    if isinstance(prev_sl, dict) and not _is_mine(prev_sl):
        manifest["previous_statusline"] = prev_sl
        cfg_path = config.config_path()
        user_cfg = _load_json(cfg_path, {}) or {}
        if prev_sl.get("command") and user_cfg.get("passthrough_command") != prev_sl["command"]:
            user_cfg["passthrough_command"] = prev_sl["command"]
            if not dry:
                _write(cfg_path, _dump(user_cfg))
            out.append("existing status line kept and chained via passthrough_command: %s" % prev_sl["command"])
    for ev, groups in list((settings.get("hooks") or {}).items()):
        if groups is None:
            del settings["hooks"][ev]  # tolerate "Event": null
    strip_mine(settings)
    apply_mine(settings, py, p["root"])
    new_text = _dump(settings)
    if dry:
        out.append(_diff(original_text, new_text, p["settings"]) or "settings.json: no changes")
    elif new_text != original_text:
        if os.path.exists(p["settings"]):
            b = _backup(p, p["settings"], "settings.json")
            manifest.setdefault("settings_backups", []).append(b)
            out.append("backup: %s" % b)
        _write(p["settings"], new_text, mode=0o644 if not os.path.exists(p["settings"]) else
               os.stat(p["settings"]).st_mode & 0o777)
        json.loads(open(p["settings"], encoding="utf-8").read())  # verify it parses
        out.append("settings.json updated (hooks: %s; statusLine)" % ", ".join(EVENTS + TOOL_EVENTS))
    else:
        out.append("settings.json already up to date")
    out += _install_skill(p, "context-health", _build_context_health(p, py), manifest, dry)
    if not opts.get("no_handoff"):
        out += _install_skill(p, "session-handoff", _build_session_handoff(p), manifest, dry)
    if os.path.isfile(os.path.join(p["skills"], "session-handoff", "scripts", "create_handoff.py")) or \
            (dry and not opts.get("no_handoff")):
        out += _install_skill(p, "session-checkpoint", _build_session_checkpoint(p, py), manifest, dry)
    else:
        out.append("skipped /session-checkpoint: it needs session-handoff's scripts in %s" % p["skills"])
    if p["bin_dir"] and os.path.isdir(p["bin_dir"]):
        w = os.path.join(p["bin_dir"], "context-health")
        if not dry:
            if os.path.lexists(w) and "context-health" not in manifest.get("wrapper", ""):
                if MARKER not in open(w, encoding="utf-8", errors="ignore").read():
                    out.append("skipped CLI wrapper: %s exists and is not ours" % w)
                    w = None
            if w:
                _write(w, '#!/bin/sh\n# installed by %s\nexec %s "$@"\n' % (SKILL_MARKER, _cmd(py, p["root"], "")),
                       mode=0o755)
                manifest["wrapper"] = w
                out.append("CLI: %s" % w)
    if not dry:
        os.makedirs(os.path.join(p["root"], "state"), mode=0o700, exist_ok=True)
        os.chmod(os.path.join(p["root"], "state"), 0o700)
        manifest.update({"installed_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "python": py,
                         "settings_path": p["settings"], "root": p["root"]})
        _write(p["manifest"], _dump(manifest))
    return "\n".join(out)


def uninstall(opts):
    p = _paths(opts)
    dry = opts.get("dry_run")
    manifest = _load_json(p["manifest"], {}) or {}
    out = []
    if os.path.exists(p["settings"]):
        original_text = open(p["settings"], encoding="utf-8").read()
        settings = json.loads(original_text)
        removed = strip_mine(settings)
        prev = manifest.get("previous_statusline")
        if prev and "statusLine" not in settings:
            settings["statusLine"] = prev
            out.append("restored previous statusLine")
        if not dry:
            _forget_previous_statusline(manifest, dry)
        new_text = _dump(settings)
        if dry:
            out.append(_diff(original_text, new_text, p["settings"]) or "settings.json: no changes")
        elif new_text != original_text:
            b = _backup(p, p["settings"], "settings.json.pre-uninstall")
            _write(p["settings"], new_text, mode=os.stat(p["settings"]).st_mode & 0o777)
            out.append("settings.json: removed %d monitor entries (backup %s)" % (removed, b))
        else:
            out.append("settings.json: nothing to remove")
    for name in list(manifest.get("skills_installed", [])):
        dst = os.path.join(p["skills"], name)
        if os.path.exists(dst) and _skill_is_mine(dst):
            if not dry:
                shutil.rmtree(dst)
            out.append("removed skill %s" % dst)
        prev = (manifest.get("skills_backed_up") or {}).get(name)
        if prev and os.path.exists(prev) and not os.path.exists(dst):
            if not dry:
                shutil.copytree(prev, dst, symlinks=True)
            out.append("restored previous skill %s from %s" % (dst, prev))
    w = manifest.get("wrapper")
    if w and os.path.exists(w) and SKILL_MARKER in open(w, encoding="utf-8", errors="ignore").read():
        if not dry:
            os.unlink(w)
        out.append("removed %s" % w)
    if opts.get("purge") and not dry:
        shutil.rmtree(os.path.join(p["root"], "state"), ignore_errors=True)
        out.append("purged state")
    if not dry:
        manifest.update({"uninstalled_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "skills_installed": [],
                         "wrapper": None})
        _write(p["manifest"], _dump(manifest))
    return "\n".join(out)


def restore_backup(opts, backup):
    p = _paths(opts)
    if not backup or not os.path.exists(backup):
        raise SystemExit("backup not found: %s" % backup)
    json.loads(open(backup, encoding="utf-8").read())
    safety = _backup(p, p["settings"], "settings.json.pre-restore") if os.path.exists(p["settings"]) else None
    shutil.copy2(backup, p["settings"])
    return "restored %s -> %s (previous saved as %s)" % (backup, p["settings"], safety)


def main(cmd, args):
    opts = {"dry_run": "--dry-run" in args, "purge": "--purge" in args, "no_handoff": "--no-handoff" in args}
    for flag, key in (("--settings-file", "settings_file"), ("--skills-dir", "skills_dir"), ("--bin-dir", "bin_dir"),
                      ("--python", "python")):
        if flag in args:
            opts[key] = args[args.index(flag) + 1]
    if cmd == "install":
        print(install(opts))
    elif cmd == "uninstall":
        print(uninstall(opts))
    elif cmd == "restore-backup":
        rest = [a for a in args if not a.startswith("--")]
        print(restore_backup(opts, rest[0] if rest else None))
    elif cmd == "status":
        from . import report
        cfg, warnings = config.load()
        print(json.dumps(_load_json(_paths(opts)["manifest"], {}), indent=2))
        print(report.doctor(cfg, warnings, opts.get("settings_file")))
    return 0
