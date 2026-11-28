"""Offline documentation for Lain: man pages, --help, /usr/share/doc, PowerShell Get-Help, and offline
libraries (Kiwix ZIM files on the drive: Arch Wiki, DevDocs, Stack Exchange, Wikipedia) served by a private
kiwix-serve on 127.0.0.1. Read-only."""
import gzip
import html
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

IS_WIN = os.name == "nt"
_BS = re.compile(r".\x08")


def _run(argv, timeout=15, env=None):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
        return r.returncode, r.stdout, r.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return None, "", str(e)


def _strip_html(body):
    body = re.sub(r"(?is)<(script|style|noscript|svg|head|nav|footer)\b.*?</\1>", " ", body)
    body = re.sub(r"(?i)<br\s*/?>|</(p|div|h[1-6]|li|tr|pre|section|article|dt|dd)>", "\n", body)
    body = re.sub(r"(?i)<(h[1-6])[^>]*>", "\n## ", body)
    body = html.unescape(re.sub(r"<[^>]+>", "", body))
    body = re.sub(r"[ \t\r\f\v]+", " ", body)
    return re.sub(r"\n\s*\n+", "\n\n", body).strip()


def _find_blocks(text, find, limit):
    """Only the paragraphs mentioning `find` (case-insensitive), each with the section heading it's under."""
    rx = re.compile(re.escape(find), re.I)
    blocks, heading, out, size = re.split(r"\n\s*\n", text), "", [], 0
    for b in blocks:
        first = b.strip().split("\n", 1)[0]
        if re.match(r"^(## |[A-Z][A-Z0-9 _-]{2,}$)", first):
            heading = first.strip("# ").strip()
        if rx.search(b):
            piece = ("[%s]\n" % heading if heading else "") + b.strip()
            size += len(piece)
            if size > limit:
                out.append("... (more matches - narrow the search)")
                break
            out.append(piece)
    return "\n\n".join(out)


def _headings(text):
    hs = [l.strip() for l in text.splitlines() if re.match(r"^([A-Z][A-Z0-9 _-]{2,}|## .+)$", l.strip())]
    return ", ".join(dict.fromkeys(h.strip("# ") for h in hs))[:600]


class Docs:
    def __init__(self, root, scratch):
        self.root = root
        self.library = os.path.join(root, "library")
        self.scratch = scratch
        self.proc = None
        self.url = ""
        self.books = {}            # book id -> {"title", "uuid", "name"}

    # ------------------------------------------------------------------ local system docs
    def man(self, topic, find="", limit=12000):
        if IS_WIN:
            name = topic.split()[-1]
            ps = "Get-Help %s -Full | Out-String -Width 110" % name.replace(";", "").replace("|", "")
            code, out, err = _run(["powershell.exe", "-NoProfile", "-Command", ps], 40)
            text = out.strip()
            if not text or "Get-Help cannot find" in text:
                return ""
            return self._shape("Get-Help %s" % name, text, find, limit)
        if not shutil.which("man"):
            return ""
        parts = topic.split()
        argv = ["man", "-P", "cat"] + (parts if len(parts) == 2 and parts[0].isdigit() else [topic])
        env = dict(os.environ, MANWIDTH="100", MAN_KEEP_FORMATTING="", LANG="C.UTF-8", MANPAGER="cat", PAGER="cat")
        code, out, _ = _run(argv, 20, env)
        text = _BS.sub("", out).strip()
        if code != 0 or not text:
            return ""
        return self._shape("man %s" % topic, text, find, limit)

    def help(self, cmd, find="", limit=10000):
        """`cmd --help` - only for real programs (ELF / .exe) in system folders, never scripts."""
        if not re.match(r"^[\w.+-]+$", cmd):
            return ""
        exe = shutil.which(cmd)
        if not exe:
            return ""
        exe = os.path.realpath(exe)
        if IS_WIN:
            if not exe.lower().endswith(".exe"):
                return ""
            argv = [exe, "/?"] if "\\windows\\" in exe.lower() else [exe, "--help"]
        else:
            if not exe.startswith(("/usr/", "/bin/", "/sbin/", "/opt/")):
                return ""
            try:
                with open(exe, "rb") as f:
                    if f.read(4) != b"\x7fELF":
                        return ""
            except OSError:
                return ""
            argv = [exe, "--help"]
        code, out, err = _run(argv, 8, dict(os.environ, LANG="C.UTF-8"))
        text = (out or err).strip()
        return self._shape("%s --help" % cmd, text, find, limit) if text else ""

    def apropos(self, query, limit=25):
        if IS_WIN:
            ps = "Get-Help *%s* | Select-Object -First %d Name, Synopsis | Format-Table -AutoSize | Out-String -Width 140" % (
                re.sub(r"[^\w -]", "", query).replace(" ", "*"), limit)
            return _run(["powershell.exe", "-NoProfile", "-Command", ps], 40)[1].strip()
        if not shutil.which("apropos"):
            return ""
        words = [w for w in re.findall(r"[\w.+-]+", query) if len(w) > 2][:4]
        if not words:
            return ""
        code, out, _ = _run(["apropos", "-a"] + words, 15)
        lines = out.strip().splitlines()
        if len(lines) < 3:              # no page matches every word: rank pages by how many words they match
            scored = {}
            for w in words:
                for l in _run(["apropos", w], 15)[1].splitlines():
                    scored[l] = scored.get(l, 0) + 1 + (2 if re.match(r"^\S*%s" % re.escape(w), l, re.I) else 0)
            best = sorted(scored, key=lambda l: -scored[l])
            lines += [l for l in best if l not in lines and scored[l] > 1] or best[:5]
        return "\n".join(lines[:limit])

    def share_doc(self, pkg, find="", limit=10000):
        d = os.path.join("/usr/share/doc", pkg)
        if IS_WIN or not os.path.isdir(d):
            return ""
        files = sorted(os.listdir(d))
        pick = next((f for f in files if re.match(r"(?i)readme(\.(md|txt|rst|debian))?(\.gz)?$", f)), None)
        text = ""
        if pick:
            p = os.path.join(d, pick)
            try:
                raw = gzip.open(p, "rt", errors="replace").read() if p.endswith(".gz") else open(p, errors="replace").read()
                text = raw
            except OSError:
                pass
        head = "/usr/share/doc/%s: %s" % (pkg, ", ".join(files[:40]))
        return head + ("\n\n" + self._shape(pick, text, find, limit) if text else "")

    @staticmethod
    def _shape(label, text, find, limit):
        if find:
            hit = _find_blocks(text, find, limit)
            return "%s - parts mentioning %r:\n\n%s" % (label, find, hit) if hit else \
                "%s: nothing mentions %r. Sections: %s" % (label, find, _headings(text) or "(none)")
        if len(text) > limit:
            return ("%s (first part; %d chars total - use find=WORD to get the parts you need):\n\n%s\n\n"
                    "[sections: %s]" % (label, len(text), text[:limit], _headings(text)))
        return "%s:\n\n%s" % (label, text)

    # ------------------------------------------------------------------ offline libraries (Kiwix)
    def zims(self):
        try:
            return sorted(os.path.join(self.library, f) for f in os.listdir(self.library) if f.endswith(".zim"))
        except OSError:
            return []

    def kiwix_exe(self):
        d = os.path.join(self.root, "engine", "kiwix", "win" if IS_WIN else "linux")
        exe = os.path.join(d, "kiwix-serve" + (".exe" if IS_WIN else ""))
        if not os.path.isfile(exe):
            return ""
        if IS_WIN or os.access(exe, os.X_OK):
            return exe
        cp = os.path.join(self.scratch, "kiwix-bin")            # drive mounted noexec: run a copy from RAM
        if not os.path.isfile(os.path.join(cp, "kiwix-serve")):
            shutil.copytree(d, cp, dirs_exist_ok=True)
            for f in os.listdir(cp):
                os.chmod(os.path.join(cp, f), 0o700)
        return os.path.join(cp, "kiwix-serve")

    def _start(self):
        if self.proc and self.proc.poll() is None:
            return True
        exe, zims = self.kiwix_exe(), self.zims()
        if not exe or not zims:
            return False
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        from .engine import detached
        log = open(os.path.join(self.scratch, "kiwix.log"), "wb")
        self.proc = subprocess.Popen([exe, "--address=127.0.0.1", "--port=%d" % port] + zims,
                                     stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **detached())
        self.url = "http://127.0.0.1:%d" % port
        for _ in range(100):
            if self.proc.poll() is not None:
                return False
            try:
                self._load_books()
                return True
            except OSError:
                time.sleep(0.2)
        return False

    def _get(self, path, timeout=20):
        with urllib.request.urlopen(self.url + path, timeout=timeout) as r:
            return r.read(4_000_000).decode("utf-8", "replace")

    def _load_books(self):
        feed = self._get("/catalog/v2/entries?count=500", 3)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        root = ET.fromstring(feed)
        self.books = {}
        for e in root.findall("a:entry", ns):
            uuid = (e.findtext("a:id", "", ns) or "").replace("urn:uuid:", "")
            title = e.findtext("a:title", "", ns)
            name = e.findtext("a:name", "", ns)
            link = next((l.get("href") for l in e.findall("a:link", ns) if l.get("type") == "text/html"), "")
            bid = link.rstrip("/").rsplit("/", 1)[-1] if link else name
            self.books[bid] = {"title": title, "uuid": uuid, "name": name}

    def library_status(self):
        z = self.zims()
        if not z:
            return "no offline libraries on the drive (the user can add them from Lain's menu: l)"
        names = ", ".join(os.path.basename(p)[:-4] for p in z)
        return "offline libraries: %s%s" % (names, "" if self.kiwix_exe() else " (kiwix-serve missing - menu l installs it)")

    def kiwix_search(self, query, book="", limit=10):
        if not self._start():
            return ""
        targets = [b for b in self.books if not book or book.lower() in b.lower() or book.lower() in self.books[b]["title"].lower()]
        if not targets:
            return "No offline library matches %r. Available: %s" % (book, ", ".join(self.books))
        out = []
        for bid in targets:
            q = urllib.parse.urlencode({"books.id": self.books[bid]["uuid"], "pattern": query, "format": "xml",
                                        "pageLength": limit})
            try:
                feed = ET.fromstring(self._get("/search?" + q))
            except (OSError, ET.ParseError):
                continue
            items = feed.findall(".//item")
            for it in items[:limit]:
                link = it.findtext("link") or ""
                path = link.split("/content/", 1)[-1] if "/content/" in link else link.lstrip("/")
                desc = _strip_html(it.findtext("description") or "")[:220]
                out.append("- %s  [open: kiwix:%s]\n  %s" % (it.findtext("title"), path, desc))
        return ("Offline library results for %r:\n" % query + "\n".join(out)) if out else \
            "No offline library results for %r (searched: %s)." % (query, ", ".join(targets))

    def kiwix_open(self, path, find="", limit=14000):
        if not self._start():
            return "Error: no offline libraries available."
        path = path.split("kiwix:", 1)[-1].lstrip("/")
        try:
            body = self._get("/content/" + urllib.parse.quote(path, safe="/%#?=&.-_~"))
        except OSError as e:
            return "Error: couldn't open %s: %s" % (path, e)
        return self._shape("kiwix:" + path, _strip_html(body), find, limit)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    # ------------------------------------------------------------------ the tool
    def lookup(self, query="", source="auto", find="", open_ref="", book=""):
        query, find = (query or "").strip(), (find or "").strip()
        if open_ref:
            r = open_ref.strip()
            if r.startswith("kiwix:"):
                return self.kiwix_open(r, find)
            if r.startswith("man:"):
                return self.man(r[4:], find) or "No man page for %s." % r[4:]
            if r.startswith("help:"):
                return self.help(r[5:], find) or "No --help output for %s." % r[5:]
            if r.startswith("doc:"):
                return self.share_doc(r[4:], find) or "No /usr/share/doc/%s." % r[4:]
            return "Error: open takes a reference from a search result (kiwix:..., man:..., help:..., doc:...)."
        if not query:
            return "Error: give a query (a command name like 'ufw', or words like 'sysctl hardening')."
        out = []
        single = re.match(r"^(\d\s+)?[\w.+-]+$", query) is not None
        if source in ("auto", "man", "system") and single:
            m = self.man(query, find)
            if m:
                out.append(m)
            elif source != "man":
                h = self.help(query.split()[-1], find)
                if h:
                    out.append(h)
            if not m and source != "man":
                d = self.share_doc(query, find)
                if d:
                    out.append(d)
        if source in ("auto", "man", "system") and not out:
            a = self.apropos(query)
            if a:
                out.append("Matching manual pages (open one with open='man:NAME' or 'man:SECTION NAME'):\n" + a)
        if source in ("auto", "library") and self.zims():
            k = self.kiwix_search(query, book)
            if k:
                out.append(k)
        if not out:
            return ("Nothing found for %r in the local docs. %s" % (query, self.library_status()) +
                    (" Try a single command name, or other words." if not single else ""))
        return "\n\n".join(out)
