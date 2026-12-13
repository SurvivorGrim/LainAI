"""Code tools on the drive (pinned, checksum-verified official releases), used by Lain's tools and edit checks:

  ast-grep    structural code search: find code by its shape, not its text (code_search tool)
  ruff        Python checks that catch real bugs after an edit: undefined names, bad syntax (edit checks)
  shellcheck  shell script checks after an edit: unquoted variables, broken tests, misused commands

Each is optional: without it the feature falls back (search_files, syntax-only checks). A copy already
installed on the computer is used when the drive has none."""
import os
import shutil
import tempfile

from . import ui

IS_WIN = os.name == "nt"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GH = "https://github.com"

# Bump the version, file names and sha256 (from the release page / GitHub API "digest") to ship newer ones.
VERSION = "ast-grep 0.51.4, ruff 0.17.7, shellcheck 0.12.0"
TOOLS = {
    "ast-grep": {
        "linux": ("/ast-grep/ast-grep/releases/download/0.51.4/app-x86_64-unknown-linux-gnu.zip",
                  "d45e3e09868fe7feda84a8d3ea507529c651b5a251e4a39b628a4030180b02e1", 9141194),
        "win": ("/ast-grep/ast-grep/releases/download/0.51.4/app-x86_64-pc-windows-msvc.zip",
                "815abb95d923b4468dc5cae419b8e5af337de2622711cff51545539294114295", 16909217),
    },
    "ruff": {
        "linux": ("/astral-sh/ruff/releases/download/0.17.7/ruff-x86_64-unknown-linux-musl.tar.gz",
                  "f1be1196d663ca7cb4809fdb9fa1739987e6b4bde5a34b3b699d489199cdc212", 10486462),
        "win": ("/astral-sh/ruff/releases/download/0.17.7/ruff-x86_64-pc-windows-msvc.zip",
                "e19951c2aaa3df1a94259d2f56e02e3e7eeffa4d275c094b559d1adf9dd0d7a1", 10442091),
    },
    "shellcheck": {
        "linux": ("/koalaman/shellcheck/releases/download/v0.12.0/shellcheck-v0.12.0.linux.x86_64.tar.xz",
                  "28827970d4166f58329182a0593f506ea54b40e34f18414ff43392baff9dc754", 1446328),
        "win": ("/koalaman/shellcheck/releases/download/v0.12.0/shellcheck-v0.12.0.zip",
                "42c9b96f4fe8a066c2895af28eb6ddfc95cc90ec17d0b7ddb8ced40237418507", 2061605),
    },
}
PLATS = ("linux", "win")


def tools_dir(root=ROOT, plat=None):
    return os.path.join(root, "bin", "tools", plat or ("win" if IS_WIN else "linux"))


def _exe(name):
    return name + (".exe" if IS_WIN else "")


def installed_version(root=ROOT):
    try:
        return open(os.path.join(root, "bin", "tools", "VERSION"), encoding="utf-8").read().strip()
    except OSError:
        return ""


def needs_install(root=ROOT):
    return installed_version(root) != VERSION


def download_size():
    return sum(v[2] for t in TOOLS.values() for v in t.values())


_found = {}


def find(name):
    """Path of a runnable tool (drive copy first, then the computer's), or None."""
    if name in _found:
        return _found[name]
    path = os.path.join(tools_dir(), _exe(name))
    if os.path.isfile(path):
        if not IS_WIN and not os.access(path, os.X_OK):       # exFAT drives can't mark files executable
            run_dir = os.path.join(tempfile.gettempdir(), "lainai-tools-%d" % os.getuid())
            os.makedirs(run_dir, mode=0o700, exist_ok=True)
            cp = os.path.join(run_dir, name)
            try:
                if not os.path.exists(cp) or os.path.getsize(cp) != os.path.getsize(path):
                    shutil.copy2(path, cp + ".tmp")
                    os.chmod(cp + ".tmp", 0o700)
                    os.replace(cp + ".tmp", cp)
                path = cp
            except OSError:
                path = None
    else:
        path = shutil.which(name)
    _found[name] = path
    return path


def install(root, tmp):
    """Download and verify every tool for Linux and Windows (the drive works on both), then put them in place."""
    from .updater import download, extract_flat
    staged = {}
    for name, plats in TOOLS.items():
        for plat in PLATS:
            url, sha, size = plats[plat]
            fn = os.path.join(tmp, "%s-%s-%s" % (name, plat, url.rsplit("/", 1)[-1]))
            if not download(GH + url, fn, sha, size, "%s (%s)" % (name, "Windows" if plat == "win" else "Linux")):
                return False
            out = os.path.join(tmp, "x-%s-%s" % (name, plat))
            extract_flat(fn, out)
            want = name + (".exe" if plat == "win" else "")
            hit = None
            for dp, _, fs in os.walk(out):
                if want in fs:
                    hit = os.path.join(dp, want)
            if not hit:
                ui.red("%s: %s not found in the download - nothing was changed." % (name, want))
                return False
            staged[(name, plat)] = hit
    me = "win" if IS_WIN else "linux"
    for name in TOOLS:                      # self-test on this computer before anything is replaced
        exe = staged[(name, me)]
        if not IS_WIN:
            os.chmod(exe, 0o755)
        from .checks import _run
        code, out = _run([exe, "--version"], timeout=20)
        if code != 0:
            ui.red("%s failed its self-test (%s) - nothing was changed." % (name, (out or "")[:120]))
            return False
    for (name, plat), src in staged.items():
        d = tools_dir(root, plat)
        os.makedirs(d, exist_ok=True)
        shutil.copy2(src, os.path.join(d, os.path.basename(src)))
    with open(os.path.join(root, "bin", "tools", "VERSION"), "w", encoding="utf-8", newline="\n") as f:
        f.write(VERSION + "\n")
    _found.clear()
    ui.grn("\\(^o^)/  code tools installed: " + VERSION)
    return True
