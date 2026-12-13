"""Automatic checks after Lain changes a file: syntax/config validation by the app itself, so a broken edit is
caught at the step that caused it - not three steps later. Each check is read-only and quick; a check whose
tool isn't installed is simply skipped."""
import json
import os
import re
import shutil
import subprocess

IS_WIN = os.name == "nt"


def _run(argv, timeout=20, stdin=None):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL if stdin is None else None, input=stdin)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)


def _first_lines(text, n=8):
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return "\n".join(lines[:n]) + ("\n..." if len(lines) > n else "")


def _shebang(text):
    first = text.split("\n", 1)[0] if text.startswith("#!") else ""
    return first


def check(path, text=None, hint=None):
    """Validate a file Lain just wrote. Returns (ok, message) or (None, "") when there's nothing to check.
    hint: the real path when `path` is a temporary copy (decides which check applies)."""
    try:
        if text is None:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
    except OSError as e:
        return False, "couldn't read it back: %s" % e
    low = (hint or path).lower().replace("\\", "/")
    base = os.path.basename(low)
    ext = os.path.splitext(base)[1]
    bang = _shebang(text)
    try:
        if ext in (".py", ".pyw") or re.search(r"python", bang):
            compile(text, hint or path, "exec")
            return True, "Python syntax OK"
        if ext == ".json" or base in (".eslintrc", "composer.lock"):
            json.loads(text)
            return True, "valid JSON"
        if ext == ".toml":
            import tomllib
            tomllib.loads(text)
            return True, "valid TOML"
        if ext in (".xml", ".svg", ".plist", ".xaml", ".csproj"):
            import xml.etree.ElementTree as ET
            ET.fromstring(text)
            return True, "well-formed XML"
    except SyntaxError as e:
        return False, "Python syntax error line %s: %s" % (e.lineno, e.msg)
    except ValueError as e:                     # JSONDecodeError and TOMLDecodeError are ValueErrors
        return False, "%s: %s" % ("invalid JSON" if ext == ".json" else "invalid TOML" if ext == ".toml" else "invalid", e)
    except Exception as e:                      # xml ParseError
        return False, "not well-formed: %s" % e

    if ext in (".sh", ".bash") or re.search(r"\b(ba)?sh\b", bang):
        sh = shutil.which("bash")
        if sh:
            code, out = _run([sh, "-n", path])
            return (True, "bash syntax OK") if code == 0 else (False, "bash syntax error:\n" + _first_lines(out))
    if ext == ".ps1" and IS_WIN:
        ps = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e); "
              "$e | ForEach-Object { 'line {0}: {1}' -f $_.Extent.StartLineNumber, $_.Message }" % path.replace("'", "''"))
        code, out = _run(["powershell.exe", "-NoProfile", "-Command", ps], timeout=30)
        if code is not None:
            return (True, "PowerShell syntax OK") if not out else (False, "PowerShell syntax errors:\n" + _first_lines(out))
    if ext in (".js", ".mjs", ".cjs") and shutil.which("node"):
        code, out = _run(["node", "--check", path])
        return (True, "JavaScript syntax OK") if code == 0 else (False, "JavaScript syntax error:\n" + _first_lines(out))
    if ext in (".yml", ".yaml"):
        py = shutil.which("python3")
        if py:
            code, out = _run([py, "-c", "import sys,yaml; list(yaml.safe_load_all(open(sys.argv[1])))", path])
            if code == 0:
                return True, "valid YAML"
            if "No module named" not in out:
                return False, "invalid YAML:\n" + _first_lines(out)
    if ext in (".service", ".timer", ".socket", ".path", ".target", ".mount", ".automount") and shutil.which("systemd-analyze"):
        user = "/.config/systemd/user" in low or "/systemd/user/" in low
        code, out = _run(["systemd-analyze"] + (["--user"] if user else []) + ["verify", path], timeout=30)
        # verify also complains about unrelated units on the system; keep only lines about this file
        mine = [l for l in out.splitlines() if base in l.lower() or os.path.basename(path).lower() in l.lower()]
        if code == 0 and not mine:
            return True, "systemd unit OK (systemd-analyze verify)"
        return (False, "systemd-analyze verify:\n" + _first_lines("\n".join(mine) or out)) if mine or code else (True, "systemd unit OK")
    if ext == ".desktop" and shutil.which("desktop-file-validate"):
        code, out = _run(["desktop-file-validate", path])
        errs = [l for l in out.splitlines() if "error" in l.lower()]
        return (True, "desktop entry OK") if not errs else (False, "desktop-file-validate:\n" + _first_lines("\n".join(errs)))
    if "/sudoers" in low and shutil.which("visudo"):
        code, out = _run(["visudo", "-c", "-f", path])
        if code is not None and "permission denied" not in out.lower():
            return (True, "sudoers syntax OK (visudo -c)") if code == 0 else (False, "visudo -c:\n" + _first_lines(out))
    if base == "sshd_config" or "/sshd_config.d/" in low:
        sshd = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "")
        if sshd:
            code, out = _run([sshd, "-t", "-f", path])
            if code == 0:
                return True, "sshd config OK (sshd -t)"
            if "host key" not in out.lower() and "permission" not in out.lower():
                return False, "sshd -t:\n" + _first_lines(out)
    if base == "fstab" and shutil.which("findmnt"):
        code, out = _run(["findmnt", "--verify", "--tab-file", path])
        return (True, "fstab OK (findmnt --verify)") if code == 0 else (False, "findmnt --verify:\n" + _first_lines(out))
    if "/nginx/" in low and shutil.which("nginx"):
        code, out = _run(["nginx", "-t"])
        if code is not None and "permission denied" not in out.lower():
            return (True, "nginx config OK") if code == 0 else (False, "nginx -t:\n" + _first_lines(out))
    if "/sysctl" in low and ext in (".conf", ""):
        bad = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith(("#", ";"))
               and not re.match(r"^\s*-?[\w.*/-]+\s*=\s*\S", l)]
        missing = []
        for l in text.splitlines():
            m = re.match(r"^\s*-?([\w.]+)\s*=", l)
            if m and not os.path.exists("/proc/sys/" + m.group(1).replace(".", "/")):
                missing.append(m.group(1))
        if bad or missing:
            return False, "sysctl file problems: %s%s" % ("lines not in key = value form: %s" % bad[:3] if bad else "",
                                                          " unknown keys on this kernel: %s" % missing[:5] if missing else "")
        return True, "sysctl syntax OK, all keys exist on this kernel"
    return None, ""


RUFF_BUGS = "E9,F63,F7,F82,F811"     # syntax errors, bad comparisons, misplaced statements, undefined names, redefinitions


def lint(path):
    """Likely bugs a syntax check can't see (drive code tools, see codetools.py): undefined names in Python,
    shell mistakes. Advice for the model, never a reason to reject an edit. "" when clean or not checkable."""
    from . import codetools
    low = path.lower()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            bang = _shebang(f.read(200))
    except OSError:
        return ""
    if low.endswith((".py", ".pyw")) or re.search(r"python", bang):
        exe = codetools.find("ruff")
        if exe:
            code, out = _run([exe, "check", "--isolated", "--no-cache", "--select", RUFF_BUGS,
                              "--output-format", "concise", path], timeout=30)
            if code == 1:
                hits = [l for l in out.splitlines() if re.match(r".+:\d+:\d+: [A-Z]+\d+", l)]
                return "\n".join(hits[:8]) + ("\n... %d more" % (len(hits) - 8) if len(hits) > 8 else "")
    elif low.endswith((".sh", ".bash")) or re.search(r"\b(ba)?sh\b", bang):
        exe = codetools.find("shellcheck")
        if exe:
            code, out = _run([exe, "-f", "gcc", "-S", "warning", "-e", "SC1091,SC2154", path], timeout=30)
            if code == 1:
                hits = [l for l in out.splitlines() if l.strip()]
                return "\n".join(hits[:8]) + ("\n... %d more" % (len(hits) - 8) if len(hits) > 8 else "")
    return ""


def check_note(path, text=None):
    """One line (or a few) for the tool result, or "" when there's nothing to check."""
    ok, msg = check(path, text)
    found = lint(path) if ok is not False else ""
    if found:
        found = ("\n[auto-lint - likely bugs (each line: file:line:col rule message). Fix the real ones now; say why "
                 "if one is intended]\n" + found)
    if ok is None:
        return found
    if ok:
        return "\n[auto-check: %s]" % msg + found
    return ("\n[auto-check FAILED: %s]\nThe file is now broken. Fix this before doing anything else (or undo the "
            "change)." % msg)


_EXTERNAL = (".sh", ".bash", ".ps1", ".js", ".mjs", ".cjs", ".yml", ".yaml", ".service", ".timer", ".socket", ".path",
             ".target", ".mount", ".automount", ".desktop")


def check_text(path, text):
    """Check content BEFORE it's written (guardrail: a broken edit is rejected, the file stays as it was).
    Checks that need a file on disk run on a temporary copy with the same name."""
    low = path.lower().replace("\\", "/")
    base = os.path.basename(low)
    needs_file = base.endswith(_EXTERNAL) or "/sudoers" in low or base == "sshd_config" or base == "fstab" \
        or (text.startswith("#!") and re.search(r"\b(ba)?sh\b", text.split("\n", 1)[0]))
    if not needs_file:
        return check(path, text)
    import tempfile
    d = tempfile.mkdtemp(prefix="lain-check-")
    tmp = os.path.join(d, os.path.basename(path))
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        return check(tmp, text, hint=path)
    finally:
        try:
            os.remove(tmp)
            os.rmdir(d)
        except OSError:
            pass
