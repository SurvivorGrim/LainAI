"""Offline library for Lain's docs tool: downloads kiwix-serve (pinned) and ZIM files (Arch Wiki, DevDocs,
Stack Exchange, Wikipedia) from the Kiwix catalog onto the drive. Each ZIM is verified with the SHA-256 from
Kiwix's metalink before it's used."""
import os
import re
import shutil
import tarfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from . import ui
from .updater import download

IS_WIN = os.name == "nt"
UA = {"User-Agent": "LainAI"}
CATALOG = "https://library.kiwix.org/catalog/v2/entries?name=%s&count=20"
REL = "https://download.kiwix.org/release/kiwix-tools/"

# Bump with the sha256 of the official download to ship a newer kiwix-serve.
KIWIX = {
    "linux": ("kiwix-tools_linux-x86_64-3.8.2.tar.gz",
              "b0ae98dd344aa0469a15ab42feff6d5aafb79541a82fb4e2647c74b073123815", 21661067),
    "win": ("kiwix-tools_win-x86_64-3.8.1.zip",
            "fcd01ed2b93e9a68632c7863c83b9f66bf64406a66357be1df7b8b75596f3e45", 18301924),
}

DEVDOCS = ["python", "bash", "javascript", "node", "git", "docker", "c", "cpp", "rust", "go", "typescript", "html",
           "css", "powershell", "nginx", "postgresql", "sqlite", "cmake", "react"]
PACKS = [   # key, title, [(book name, flavour)], what it's for
    ("archwiki", "Arch Wiki", [("archlinux_en_all", "maxi")], "the best Linux admin reference - useful on any distro"),
    ("devdocs", "Developer docs (%d)" % len(DEVDOCS), [("devdocs_en_" + n, None) for n in DEVDOCS],
     "Python, Bash, JS/Node, Git, Docker, C/C++, Rust, Go, PowerShell, nginx, SQL..."),
    ("unix", "Unix & Linux Stack Exchange", [("unix.stackexchange.com_en_all", None)], "Linux/shell questions and answers"),
    ("askubuntu", "Ask Ubuntu", [("askubuntu.com_en_all", None)], "Ubuntu / Pop!_OS questions and answers"),
    ("serverfault", "Server Fault", [("serverfault.com_en_all", None)], "system/network administration Q&A"),
    ("superuser", "Super User", [("superuser.com_en_all", None)], "Windows, hardware and general computer Q&A"),
    ("wiki-mini", "Wikipedia - intros only", [("wikipedia_en_all", "mini")], "first paragraph of every article"),
    ("wiki-nopic", "Wikipedia - full text", [("wikipedia_en_all", "nopic")], "every article, no pictures"),
]


def _get(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read(8_000_000).decode("utf-8", "replace")


def resolve(name, flavour):
    """Newest ZIM for a book: {"file", "url", "bytes", "sha"} from the catalog + metalink."""
    ns = {"a": "http://www.w3.org/2005/Atom"}
    feed = ET.fromstring(_get(CATALOG % name))
    best = None
    for e in feed.findall("a:entry", ns):
        if e.findtext("a:name", "", ns) != name:
            continue
        if flavour and e.findtext("a:flavour", "", ns) != flavour:
            continue
        for l in e.findall("a:link", ns):
            href = l.get("href", "")
            if href.endswith(".zim.meta4"):
                cand = {"meta": href, "url": href[:-6], "file": href.rsplit("/", 1)[-1][:-6],
                        "bytes": int(l.get("length") or 0)}
                if not best or cand["file"] > best["file"]:
                    best = cand
    if not best:
        return None
    meta = _get(best["meta"])
    m = re.search(r'<hash type="sha-256">([0-9a-f]{64})</hash>', meta)
    sz = re.search(r"<size>(\d+)</size>", meta)
    best["sha"] = m.group(1) if m else ""
    if sz:
        best["bytes"] = int(sz.group(1))
    return best


def _stem(fname):
    """devdocs_en_bash_2026-10.zim -> devdocs_en_bash (to find older copies of the same book)."""
    return re.sub(r"_\d{4}-\d{2}\.zim$", "", fname)


def _belongs(fname, books):
    st = _stem(fname)
    return any(st == n or (fl and st == "%s_%s" % (n, fl)) for n, fl in books)


def installed(root):
    lib = os.path.join(root, "library")
    try:
        return {f: os.path.getsize(os.path.join(lib, f)) for f in os.listdir(lib) if f.endswith(".zim")}
    except OSError:
        return {}


def install_kiwix(root):
    """kiwix-serve for both Linux and Windows (the drive is used on both)."""
    ok_all = True
    for plat, (fname, sha, size) in KIWIX.items():
        dest = os.path.join(root, "engine", "kiwix", plat)
        exe = os.path.join(dest, "kiwix-serve" + (".exe" if plat == "win" else ""))
        ver = os.path.join(dest, "VERSION")
        if os.path.isfile(exe) and os.path.isfile(ver) and open(ver).read().strip() == fname:
            continue
        os.makedirs(dest, exist_ok=True)
        arch = os.path.join(dest, fname)
        if not download(REL + fname, arch, sha, size, "kiwix-serve for %s" % ("Windows" if plat == "win" else "Linux")):
            ok_all = False
            continue
        try:
            if fname.endswith(".zip"):
                with zipfile.ZipFile(arch) as z:
                    for n in z.namelist():
                        b = os.path.basename(n)
                        if b and (b.startswith("kiwix-serve") or b.lower().endswith(".dll")):
                            with z.open(n) as src, open(os.path.join(dest, b), "wb") as out:
                                shutil.copyfileobj(src, out)
            else:
                with tarfile.open(arch) as t:
                    for m in t.getmembers():
                        if m.isfile() and os.path.basename(m.name) == "kiwix-serve":
                            with t.extractfile(m) as src, open(exe, "wb") as out:
                                shutil.copyfileobj(src, out)
                try:
                    os.chmod(exe, 0o755)
                except OSError:
                    pass
            with open(ver, "w") as f:
                f.write(fname)
        finally:
            try:
                os.remove(arch)
            except OSError:
                pass
    return ok_all


def menu(root):
    lib = os.path.join(root, "library")
    os.makedirs(lib, exist_ok=True)
    while True:
        have = installed(root)
        ui.out()
        ui.hi("Offline library - documentation Lain can search without internet (docs tool)")
        lines = []
        for i, (key, title, books, what) in enumerate(PACKS, 1):
            got = [f for f in have if _belongs(f, books)]
            tag = (ui.OK + "on the drive (%s)" % ui.human(sum(have[f] for f in got)) + ui.R) if got else ""
            lines.append("  %d) %-30s %s%-58s%s %s" % (i, title, ui.DIM, what[:58], ui.R, tag))
        ui.center_block(lines)
        free = shutil.disk_usage(root).free
        ui.out()
        ui.say("free on the drive: %s  ·  pick numbers to download/update (e.g. 1,2)  ·  r N = remove  ·  Enter = back" %
               ui.human(free))
        c = ui.ask("> ", 70, fresh=True).strip().lower()
        if not c:
            return
        if c.startswith("r"):
            for n in re.findall(r"\d+", c):
                if 1 <= int(n) <= len(PACKS):
                    for f in list(have):
                        if _belongs(f, PACKS[int(n) - 1][2]):
                            os.remove(os.path.join(lib, f))
                            ui.say("removed " + f)
            continue
        picks = [PACKS[int(n) - 1] for n in re.findall(r"\d+", c) if 1 <= int(n) <= len(PACKS)]
        if not picks:
            continue
        todo = []
        with ui.Spinner("looking up the newest versions in the Kiwix catalog") as sp:
            try:
                for _, title, books, _ in picks:
                    for name, fl in books:
                        sp.detail = name
                        r = resolve(name, fl)
                        if r and r["file"] not in have:
                            todo.append(r)
            except OSError:
                todo = None
        if todo is None:
            ui.red("Can't reach the Kiwix catalog. Connect to the internet and try again.")
            continue
        if not todo:
            ui.grn("Already up to date.")
            continue
        total = sum(t["bytes"] for t in todo)
        ui.say("to download: %d file%s, %s" % (len(todo), "s" if len(todo) > 1 else "", ui.human(total)))
        if total > free - 512 * 2**20:
            ui.red("Not enough free space on the drive.")
            continue
        if ui.ask("Download now? [Y/n] ", 70).strip().lower().startswith("n"):
            continue
        if not install_kiwix(root):
            ui.red("kiwix-serve didn't install - try again.")
            continue
        for t in todo:
            if not t["sha"]:
                ui.red("%s: the catalog has no checksum for it - skipped." % t["file"])
                continue
            if download(t["url"], os.path.join(lib, t["file"]), t["sha"], t["bytes"], t["file"]):
                for old in list(installed(root)):        # replace older editions of the same book
                    if old != t["file"] and _stem(old) == _stem(t["file"]):
                        os.remove(os.path.join(lib, old))
        ui.ask("Press Enter to continue ", 70)
