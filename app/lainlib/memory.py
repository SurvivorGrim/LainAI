"""Lain's long-term memory, kept in the encrypted vault: facts about each machine (by hostname) and about the
user in general. Relevant notes are put into the system prompt at the start of every session, so Lain doesn't
start from zero. Also holds checks to run after the next reboot."""
import datetime
import json
import os
import re
import socket

MAX_PROMPT = 5000          # characters of memory put into the system prompt


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


# Standard folders in a home directory: notes about them are about the machine, not about one project.
_STD_HOME = {"documents", "downloads", "desktop", "pictures", "music", "videos", "public", "templates", "bin",
             "snap", "appdata", ".config", ".local", ".cache", ".ssh", ".var", "onedrive"}
_HOME_SUB = re.compile(r"(?:~|\$HOME|/home/[^/\s]+|/Users/[^/\s]+|[A-Za-z]:\\Users\\[^\\\s]+)[/\\]([\w.-]+)")


def project_dirs(line):
    """Project folder names a note is about: folders straight under a home directory that aren't standard ones."""
    return sorted({m for m in _HOME_SUB.findall(line) if m.lower() not in _STD_HOME and not m.startswith(".")})


class Memory:
    def __init__(self, store_dir, host=None):
        self.dir = store_dir
        self.host = re.sub(r"[^\w.-]+", "_", host or socket.gethostname()) or "this-pc"
        os.makedirs(self.dir, exist_ok=True)
        self.files = {"machine": os.path.join(self.dir, "machine-%s.md" % self.host),
                      "general": os.path.join(self.dir, "general.md")}
        self.pending_file = os.path.join(self.dir, "after-reboot-%s.json" % self.host)

    # ------------------------------------------------------------------ facts
    def _read(self, scope):
        try:
            with open(self.files[scope], encoding="utf-8") as f:
                return [l.rstrip("\n") for l in f if l.startswith("- ")]
        except OSError:
            return []

    def _write(self, scope, lines):
        tmp = self.files[scope] + ".tmp"
        title = "# Lain's notes about %s\n" % ("this computer (%s)" % self.host if scope == "machine" else "the user")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(title + "".join(l + "\n" for l in lines))
        os.replace(tmp, self.files[scope])

    def all(self):
        """[(scope, index, line)] - machine notes first."""
        return [(s, i, l) for s in ("machine", "general") for i, l in enumerate(self._read(s))]

    def add(self, fact, scope="machine"):
        scope = scope if scope in self.files else "machine"
        fact = " ".join(str(fact or "").split())[:1500]
        if len(fact) < 5:
            return "Error: the fact is empty or too short."
        lines = self._read(scope)
        nf = _norm(fact)
        for i, l in enumerate(lines):
            body = l.split("] ", 1)[-1]
            if _norm(body) == nf:
                return "Already remembered."
            # same subject updated ("X is in A" -> "X is in B"): replace instead of piling up contradictions
            a, b = set(_norm(body).split()), set(nf.split())
            if len(a) > 3 and len(a & b) / max(len(a | b), 1) > 0.75:
                lines[i] = "- [%s] %s" % (datetime.date.today().isoformat(), fact)
                self._write(scope, lines)
                return "Updated an existing note: %s" % fact
        lines.append("- [%s] %s" % (datetime.date.today().isoformat(), fact))
        self._write(scope, lines)
        return "Remembered (%s): %s" % ("this computer" if scope == "machine" else "about the user", fact)

    def forget(self, text):
        q = _norm(text)
        if not q:
            return 0
        n = 0
        for s in self.files:
            lines = self._read(s)
            keep = [l for l in lines if q not in _norm(l)]
            if len(keep) != len(lines):
                n += len(lines) - len(keep)
                self._write(s, keep)
        return n

    def delete(self, scope, index):
        lines = self._read(scope)
        if 0 <= index < len(lines):
            gone = lines.pop(index)
            self._write(scope, lines)
            return gone
        return None

    def search(self, query, limit=30):
        words = [w for w in _norm(query).split() if len(w) > 2]
        hits = []
        for s, _, l in self.all():
            nl = _norm(l)
            score = sum(1 for w in words if w in nl)
            if score or not words:
                hits.append((score, s, l))
        hits.sort(key=lambda x: -x[0])
        return [(s, l) for _, s, l in hits[:limit]]

    def prompt_block(self, focus=None):
        """Notes for the system prompt. Notes about a project folder (~/somegame) only come in when the current
        request names that folder (focus) - otherwise a past project pulls the model into unrelated work."""
        mach, gen = self._read("machine"), self._read("general")
        hidden = 0
        if focus is not None:
            f = focus.lower()
            keep = []
            for l in mach:
                projs = project_dirs(l)
                if projs and not any(n.lower() in f for n in projs):
                    hidden += 1
                    continue
                keep.append(l)
            mach = keep
        if not mach and not gen:
            return "(%d notes about other projects not shown - recall finds them)" % hidden if hidden else ""
        out = []
        if gen:
            out += ["About the user:"] + gen
        if mach:
            out += ["About this computer (%s):" % self.host] + mach
        text = "\n".join(out)
        if len(text) > MAX_PROMPT:                  # newest notes are the most likely to matter
            keep, size = [], 0
            for l in reversed(gen + mach):
                size += len(l) + 1
                if size > MAX_PROMPT:
                    break
                keep.append(l)
            text = "\n".join(reversed(keep)) + "\n(older notes not shown - use recall to search them)"
        if hidden:
            text += "\n(%d notes about other projects not shown - recall finds them if the user asks)" % hidden
        return text

    # ------------------------------------------------------------------ after-reboot checks
    @staticmethod
    def boot_id():
        try:
            return open("/proc/sys/kernel/random/boot_id").read().strip()
        except OSError:
            pass
        try:
            import ctypes
            ms = ctypes.windll.kernel32.GetTickCount64()
            boot = datetime.datetime.now() - datetime.timedelta(milliseconds=ms)
            return boot.strftime("%Y%m%d%H%M")[:-1]      # 10-minute resolution is plenty
        except Exception:
            return ""

    def set_pending(self, checks):
        data = {"boot": self.boot_id(), "set": datetime.datetime.now().isoformat(timespec="minutes"), "checks": checks}
        with open(self.pending_file, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def pending(self):
        try:
            with open(self.pending_file, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def clear_pending(self):
        try:
            os.remove(self.pending_file)
        except OSError:
            pass
