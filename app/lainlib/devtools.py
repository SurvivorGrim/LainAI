"""Navigation and project tools for Lain: find files by name, outline a file, read-only git, detect the test
command. Cheap ways to get around a project without reading whole files into a 64K context."""
import ast
import fnmatch
import json
import os
import re
import subprocess
import time

SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache", ".mypy_cache", "target", "dist", "build",
        ".tox", ".idea", ".gradle", ".next", "site-packages", ".Trash-1000", "$RECYCLE.BIN", "System Volume Information"}


def find_files(root, pattern="*", max_depth=6, kind="file", limit=200, newer_than_days=None):
    """Files (or folders) whose NAME matches a glob (*.ps1) or, if it has no glob characters, contains the text."""
    root = os.path.abspath(os.path.expanduser(root))
    if not os.path.isdir(root):
        return "Error: no such folder: %s" % root
    glob_like = any(c in pattern for c in "*?[")
    pat = pattern.lower()
    cutoff = time.time() - float(newer_than_days) * 86400 if newer_than_days else None
    base_depth = root.rstrip(os.sep).count(os.sep)
    hits, scanned, truncated = [], 0, False
    for dp, dns, fns in os.walk(root):
        depth = dp.count(os.sep) - base_depth
        dns[:] = sorted(d for d in dns if d not in SKIP) if depth < max_depth else []
        names = (dns if kind == "dir" else fns) if kind in ("dir", "file") else dns + fns
        for n in sorted(names):
            scanned += 1
            ok = fnmatch.fnmatch(n.lower(), pat) if glob_like else pat in n.lower()
            if not ok:
                continue
            p = os.path.join(dp, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if cutoff and st.st_mtime < cutoff:
                continue
            hits.append((p, st))
            if len(hits) >= limit:
                truncated = True
                break
        if truncated:
            break
    if not hits:
        return "No %s named like %r under %s (depth %d). Try a wider folder, a shorter name, or *partial*." % (
            "folders" if kind == "dir" else "files", pattern, root, max_depth)
    lines = []
    for p, st in hits:
        size = "dir" if os.path.isdir(p) else _human(st.st_size)
        lines.append("%s  (%s, %s)" % (os.path.relpath(p, root), size, time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))))
    return "%s\n%s%s" % (root, "\n".join(lines), "\n... (stopped at %d matches)" % limit if truncated else "")


def _human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%d %s" if u == "B" else "%.1f %s") % (n, u)
        n /= 1024


_PATTERNS = {   # extension -> regex for definitions (group 1 = the line to show)
    ".js": r"^\s*((?:export\s+)?(?:async\s+)?function\s*\*?\s*\w+.*|(?:export\s+)?class\s+\w+.*|(?:export\s+)?(?:const|let)\s+\w+\s*=\s*(?:async\s*)?\(.*=>.*)",
    ".ts": r"^\s*((?:export\s+)?(?:async\s+)?function\s+\w+.*|(?:export\s+)?(?:abstract\s+)?class\s+\w+.*|(?:export\s+)?interface\s+\w+.*|(?:export\s+)?type\s+\w+\s*=.*|(?:export\s+)?const\s+\w+\s*=\s*(?:async\s*)?\(.*=>.*)",
    ".sh": r"^\s*((?:function\s+)?[\w:.-]+\s*\(\)\s*\{?.*|function\s+[\w:.-]+.*)",
    ".ps1": r"^\s*(function\s+[\w-]+.*|class\s+\w+.*|param\s*\(.*)",
    ".go": r"^(func\s+.*|type\s+\w+\s+(?:struct|interface).*)",
    ".rs": r"^\s*((?:pub(?:\(\w+\))?\s+)?(?:async\s+)?fn\s+\w+.*|(?:pub\s+)?(?:struct|enum|trait|impl|mod)\b.*)",
    ".c": r"^(\w[\w\s\*]+\s+\**\w+\s*\([^;]*\)\s*\{?\s*$|(?:typedef\s+)?struct\s+\w+.*)",
    ".java": r"^\s*((?:public|private|protected|static|final|abstract|\s)*(?:class|interface|enum)\s+\w+.*|(?:public|private|protected)[\w\s<>\[\],]*\s+\w+\s*\(.*)",
    ".md": r"^(#{1,4}\s+.*)",
    ".service": r"^(\[\w+\]|Exec\w*=.*|Description=.*|After=.*|Wants=.*|Requires=.*|WantedBy=.*)",
    ".ini": r"^(\[[^\]]+\])",
    ".conf": r"^(\[[^\]]+\]|\s*<\w+[^>]*>|\s*\w[\w.-]*\s*\{)",
}
_ALIAS = {".jsx": ".js", ".mjs": ".js", ".cjs": ".js", ".tsx": ".ts", ".bash": ".sh", ".psm1": ".ps1", ".h": ".c",
          ".cpp": ".c", ".cc": ".c", ".hpp": ".c", ".kt": ".java", ".cs": ".java", ".markdown": ".md", ".timer": ".service",
          ".socket": ".service", ".desktop": ".ini", ".toml": ".ini", ".cfg": ".ini"}


def outline(path):
    """The structure of a file with line numbers: classes/functions (Python via ast, others by pattern),
    markdown headings, config sections."""
    path = os.path.abspath(os.path.expanduser(path))
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(3_000_000)
    except OSError as e:
        return "Error: %s" % e
    n_lines = text.count("\n") + 1
    ext = os.path.splitext(path)[1].lower()
    if ext in (".py", ".pyw") or text.startswith("#!") and "python" in text.split("\n", 1)[0]:
        try:
            tree = ast.parse(text)
        except SyntaxError as e:
            return "%s: Python syntax error at line %s (%s) - can't outline it." % (path, e.lineno, e.msg)
        out = []

        def walk(nodes, ind):
            for n in nodes:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = [a.arg for a in n.args.args]
                    end = getattr(n, "end_lineno", n.lineno)
                    out.append("%5d-%-5d %s%sdef %s(%s)" % (n.lineno, end, ind, "async " if isinstance(n, ast.AsyncFunctionDef) else "",
                                                          n.name, ", ".join(args)))
                    if ind == "":
                        walk([c for c in n.body if isinstance(c, (ast.FunctionDef, ast.ClassDef))], ind + "    ")
                elif isinstance(n, ast.ClassDef):
                    out.append("%5d-%-5d %sclass %s" % (n.lineno, getattr(n, "end_lineno", n.lineno), ind, n.name))
                    walk(n.body, ind + "    ")
                elif isinstance(n, ast.Assign) and ind == "" and all(isinstance(t, ast.Name) and t.id.isupper() for t in n.targets):
                    out.append("%5d       %s%s = ..." % (n.lineno, ind, ", ".join(t.id for t in n.targets)))
        walk(tree.body, "")
        return "%s (%d lines) - line ranges, definitions:\n%s" % (path, n_lines, "\n".join(out) or "(no definitions)")
    key = _ALIAS.get(ext, ext)
    rx = _PATTERNS.get(key)
    if not rx:
        rx = r"^\s*((?:def|class|function|func|fn|sub|procedure)\s+\w+.*|#{1,3}\s+.*|\[[^\]]+\])"
    rx = re.compile(rx)
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        m = rx.match(line)
        if m:
            out.append("%5d  %s" % (i, m.group(1).strip()[:140]))
            if len(out) >= 400:
                out.append("... (more)")
                break
    return "%s (%d lines):\n%s" % (path, n_lines, "\n".join(out) or "(nothing recognisable to outline - use read_file)")


# ---------------------------------------------------------------------- git (read-only)
def _git(cwd, args, timeout=30):
    try:
        r = subprocess.run(["git", "-c", "color.ui=never", "-c", "core.pager=cat"] + args, cwd=cwd, capture_output=True,
                           text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)


def git_info(cwd, action="status", target="", limit=20):
    code, top = _git(cwd, ["rev-parse", "--show-toplevel"])
    if code != 0:
        return "Not a git repository: %s" % cwd
    action = (action or "status").lower()
    target = (target or "").strip()
    if target.startswith("-"):
        return "Error: target must be a file path or a commit, not an option."
    if action == "status":
        _, st = _git(top, ["status", "--short", "--branch"])
        _, stash = _git(top, ["stash", "list"])
        _, last = _git(top, ["log", "-3", "--format=%h %ad %s", "--date=short"])
        return "repo %s\n%s\nlast commits:\n%s%s" % (top, st, last, "\nstashes:\n" + stash if stash else "")
    if action == "diff":
        args = ["diff", "HEAD", "--stat"] + (["--", target] if target else [])
        _, stat = _git(top, args)
        _, patch = _git(top, ["diff", "HEAD", "-U3"] + (["--", target] if target else []))
        _, untracked = _git(top, ["ls-files", "--others", "--exclude-standard"])
        return "changes vs last commit (staged + unstaged):\n%s\n\n%s%s" % (
            stat or "(none)", patch[:30000], "\n\nnew untracked files:\n" + untracked if untracked else "")
    if action == "log":
        _, out = _git(top, ["log", "-%d" % max(1, min(int(limit or 20), 200)), "--format=%h %ad %an: %s", "--date=short"] +
                      (["--", target] if target else []))
        return out or "(no commits)"
    if action == "show":
        _, out = _git(top, ["show", "--stat", "-U3", target or "HEAD"])
        return out[:30000]
    if action == "blame":
        if not target:
            return "Error: blame needs a file path."
        _, out = _git(top, ["blame", "--date=short", "-w", target])
        return out[:30000]
    return "Unknown action %r. Use status, diff, log, show, blame." % action


# ---------------------------------------------------------------------- tests
def detect_tests(cwd):
    """(command, why) for the project's test suite, or (None, reason)."""
    d = os.path.abspath(cwd)
    for _ in range(6):                      # walk up to the project root
        if any(os.path.exists(os.path.join(d, m)) for m in (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "Makefile")):
            break
        parent = os.path.dirname(d)
        if parent == d:
            d = os.path.abspath(cwd)
            break
        d = parent
    j = lambda *p: os.path.join(d, *p)
    if os.path.isfile(j("package.json")):
        try:
            scripts = json.load(open(j("package.json"), encoding="utf-8")).get("scripts", {})
        except (OSError, ValueError):
            scripts = {}
        if "test" in scripts and "no test specified" not in scripts["test"]:
            return ("npm test --silent", "package.json scripts.test", d)
    if os.path.isfile(j("Cargo.toml")):
        return ("cargo test", "Cargo.toml", d)
    if os.path.isfile(j("go.mod")):
        return ("go test ./...", "go.mod", d)
    py_tests = os.path.isdir(j("tests")) or os.path.isdir(j("test")) or any(
        f.startswith("test_") and f.endswith(".py") for f in os.listdir(d))
    pyproject = open(j("pyproject.toml"), encoding="utf-8", errors="replace").read() if os.path.isfile(j("pyproject.toml")) else ""
    if os.path.isfile(j("pytest.ini")) or "[tool.pytest" in pyproject or (py_tests and os.path.isfile(j("conftest.py"))):
        return ("python3 -m pytest -q -x --maxfail=5", "pytest config", d)
    if py_tests:
        return ("python3 -m pytest -q -x --maxfail=5 || python3 -m unittest discover -v", "Python test files", d)
    if os.path.isfile(j("Makefile")) and re.search(r"^test:", open(j("Makefile"), errors="replace").read(), re.M):
        return ("make test", "Makefile test target", d)
    return (None, "no test suite found in %s (no package.json test script, Cargo.toml, go.mod, pytest config, tests/ "
                  "folder or Makefile test target)" % d, d)
