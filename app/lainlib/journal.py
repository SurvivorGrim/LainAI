"""Change journal: the app itself records every change Lain makes - files written (with a backup of the old
version) and commands that change things (with an undo command worked out BEFORE they run, from the real
current state). /undo rolls changes back; the final "what changed" report comes from here, not from the
model's memory. Stored inside the vault, so backups are encrypted with everything else."""
import datetime
import json
import os
import re
import shlex
import shutil
import stat
import subprocess

IS_WIN = os.name == "nt"
MAX_FILE = 25 * 2**20          # back up files up to this size
MAX_TREE = 60 * 2**20          # and folders (rm -r) up to this size
MAX_TOTAL = 150 * 2**20        # per session (backups live in the vault, so keep it modest)
KEEP_SESSIONS = 3              # older journals (and their backups) are deleted


def _q(p):
    return shlex.quote(p) if not IS_WIN else "'" + p.replace("'", "''") + "'"


def _cap(argv, timeout=10):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, ""


def _tree_size(p, limit):
    total = 0
    for dp, _, fs in os.walk(p):
        for f in fs:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
            if total > limit:
                return total
    return total


_REDIR = re.compile(r"(?<![<>&\d])(?:\d?)>>?\s*(?!&)([^\s;&|<>]+)")


def _split_shell(command):
    """Split a shell line at ; && || | and newlines - but not inside quotes. (sed 's|a|b|' file uses | as its
    delimiter, and python -c "..." spans lines: splitting those lost the file being changed.)"""
    parts, cur, q, i, s = [], [], None, 0, command or ""
    while i < len(s):
        c = s[i]
        if q:
            cur.append(c)
            if c == "\\" and q == '"' and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 1
            elif c == q:
                q = None
        elif c in "'\"":
            q = c
            cur.append(c)
        elif c == "\\" and i + 1 < len(s):
            cur.append(s[i:i + 2])
            i += 1
        elif c in ";\n|" or s.startswith("&&", i):
            parts.append("".join(cur))
            cur = []
            if s.startswith(("&&", "||"), i):
                i += 1
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur))
    return parts


def segments(command):
    """Split a shell line into simple commands: (tokens without sudo/env, used_sudo, raw text)."""
    out = []
    for part in _split_shell(command):
        part = part.strip()
        if not part:
            continue
        try:
            toks = shlex.split(_REDIR.sub(" ", part), comments=True)
        except ValueError:
            toks = part.split()
        sudo = False
        while toks and (toks[0] in ("sudo", "doas", "env", "nice", "command", "time", "stdbuf") or
                        re.match(r"^\w+=", toks[0]) or (sudo and toks[0].startswith("-"))):
            if toks[0] in ("sudo", "doas"):
                sudo = True
            toks = toks[1:]
        out.append((toks, sudo, part))
    return out


class Journal:
    def __init__(self, base_dir, session_name):
        self.base = base_dir
        self.dir = os.path.join(base_dir, session_name)
        self.file = os.path.join(self.dir, "journal.json")
        self.entries = []
        self.request = 0
        self.used = 0
        self.undoing = False
        os.makedirs(self.dir, exist_ok=True)
        try:
            with open(self.file, encoding="utf-8") as f:
                data = json.load(f)
            self.entries, self.request = data.get("entries", []), data.get("request", 0)
            self.used = sum(e.get("bytes", 0) for e in self.entries)
        except (OSError, ValueError):
            pass
        self._prune()

    def _prune(self):
        try:
            ds = sorted(d for d in os.listdir(self.base) if os.path.isdir(os.path.join(self.base, d)))
            for d in ds[:-KEEP_SESSIONS]:
                if os.path.join(self.base, d) != self.dir:
                    shutil.rmtree(os.path.join(self.base, d), ignore_errors=True)
        except OSError:
            pass

    def _save(self):
        tmp = self.file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"entries": self.entries, "request": self.request}, f)
        os.replace(tmp, self.file)

    def next_request(self):
        self.request += 1
        self._save()

    # ------------------------------------------------------------------ backups
    def _backup(self, path, sudo=False):
        """Copy a file (or a small folder) before it changes. Returns (backup path or None, bytes, note)."""
        n = len(self.entries) + 1
        dest = os.path.join(self.dir, "%04d-%s" % (n, os.path.basename(path.rstrip("/\\")) or "root"))
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                size = _tree_size(path, MAX_TREE)
                if size > MAX_TREE or self.used + size > MAX_TOTAL:
                    return None, 0, "folder too big to back up (%d MB)" % (size >> 20)
                shutil.copytree(path, dest, symlinks=True)
                return dest, size, ""
            size = os.path.getsize(path)
            if size > MAX_FILE or self.used + size > MAX_TOTAL:
                return None, 0, "file too big to back up (%d MB)" % (size >> 20)
            shutil.copy2(path, dest, follow_symlinks=True)
            return dest, size, ""
        except PermissionError:
            if not IS_WIN and os.path.isfile(path):
                # root-only file (e.g. /etc/sudoers): readable through sudo if its password is cached - never prompts
                code, _ = _cap(["sudo", "-n", "true"])
                if code == 0:
                    try:
                        with open(dest, "wb") as f:
                            r = subprocess.run(["sudo", "-n", "cat", "--", path], stdout=f, stderr=subprocess.DEVNULL,
                                               stdin=subprocess.DEVNULL, timeout=20)
                        if r.returncode == 0:
                            return dest, os.path.getsize(dest), ""
                    except (OSError, subprocess.SubprocessError):
                        pass
            return None, 0, "no backup: the file needs root to read"
        except OSError as e:
            return None, 0, "no backup: %s" % e

    def _file_state(self, path):
        st = None
        try:
            st = os.lstat(path)
        except OSError:
            pass
        return st

    def file_entry(self, path, how="write", sudo=False):
        """Call BEFORE a file changes. Returns an entry to pass to add() once the change is done."""
        st = self._file_state(path)
        e = {"kind": "file", "path": path, "how": how, "existed": bool(st)}
        if st:
            e.update(mode=stat.S_IMODE(st.st_mode), uid=getattr(st, "st_uid", None), gid=getattr(st, "st_gid", None),
                     isdir=stat.S_ISDIR(st.st_mode))
            b, size, note = self._backup(path, sudo)
            e.update(backup=b, bytes=size)
            if note:
                e["note"] = note
            self.used += size
        return e

    # ------------------------------------------------------------------ commands
    def command_plan(self, command):
        """Look at a command BEFORE it runs: back up the files it will change and work out how to undo it from the
        current state. Returns (file entries, undo commands, notes)."""
        files, undo, notes = [], [], []
        seen = set()
        if IS_WIN:      # undo commands are worked out for Linux shells; on Windows write_file/edit_file are journaled
            return files, undo, notes

        def fbackup(p, how, sudo):
            p = os.path.abspath(os.path.expanduser(p))
            if p in seen or p.startswith(("/dev/", "/proc/", "/sys/")) or p == os.devnull:
                return
            seen.add(p)
            files.append(self.file_entry(p, how, sudo))

        unq = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", command or "")   # '>' inside quotes isn't a redirect
        for m in _REDIR.finditer(unq):
            if m.group(1) not in ("/dev/null", "&1", "&2"):
                fbackup(m.group(1), "redirect", "sudo" in command)
        for toks, sudo, raw in segments(command):
            if not toks:
                continue
            cmd = os.path.basename(toks[0])
            args = [a for a in toks[1:] if not a.startswith("-")]
            pre = "sudo " if sudo else ""
            try:
                if cmd == "sed" and any(a.startswith("-i") or a.startswith("--in-place") or
                                        (a.startswith("-") and not a.startswith("--") and "i" in a[1:]) for a in toks[1:]):
                    for a in toks[1:]:
                        if not a.startswith("-") and os.path.isfile(os.path.expanduser(a)):
                            fbackup(a, "sed -i", sudo)
                elif cmd in ("tee", "truncate", "touch", "perl") and (cmd != "perl" or "-i" in "".join(toks[1:3])):
                    for a in args:
                        if cmd == "perl" and not os.path.isfile(os.path.expanduser(a)):
                            continue
                        if cmd == "truncate" and re.match(r"^\d", a):
                            continue
                        fbackup(a, cmd, sudo)
                elif cmd in ("cp", "install") and len(args) >= 2:
                    dst = os.path.expanduser(args[-1])
                    if os.path.isdir(dst):
                        for s in args[:-1]:
                            fbackup(os.path.join(dst, os.path.basename(s.rstrip("/"))), cmd, sudo)
                    else:
                        fbackup(dst, cmd, sudo)
                elif cmd == "mv" and len(args) == 2:
                    src, dst = os.path.expanduser(args[0]), os.path.expanduser(args[1])
                    real = os.path.join(dst, os.path.basename(src.rstrip("/"))) if os.path.isdir(dst) else dst
                    if os.path.exists(real):
                        fbackup(real, "overwritten by mv", sudo)
                    if os.path.exists(src):
                        undo.append(pre + "mv -- %s %s" % (_q(os.path.abspath(real)), _q(os.path.abspath(src))))
                elif cmd == "rm":
                    for a in args:
                        if os.path.lexists(os.path.expanduser(a)):
                            fbackup(a, "deleted", sudo)
                elif cmd == "ln" and args:
                    link = os.path.expanduser(args[-1])
                    if os.path.lexists(link) and not os.path.isdir(link):
                        fbackup(link, "replaced by ln", sudo)
                    elif not os.path.lexists(link):
                        undo.append(pre + "rm -f -- %s" % _q(os.path.abspath(link)))
                elif cmd == "mkdir":
                    for a in args:
                        if not os.path.exists(os.path.expanduser(a)):
                            undo.append(pre + "rmdir -- %s" % _q(os.path.abspath(os.path.expanduser(a))))
                elif cmd in ("chmod", "chown", "chgrp") and len(args) >= 2:
                    for a in args[1:]:
                        p = os.path.expanduser(a)
                        st = self._file_state(p)
                        if not st:
                            continue
                        if cmd == "chmod":
                            undo.append(pre + "chmod %o -- %s" % (stat.S_IMODE(st.st_mode), _q(os.path.abspath(p))))
                        else:
                            undo.append(pre + "chown %d:%d -- %s" % (st.st_uid, st.st_gid, _q(os.path.abspath(p))))
                elif cmd == "systemctl":
                    user = "--user" in toks
                    flag = " --user" if user else ""
                    if not args:
                        continue
                    verb, units = args[0], args[1:]
                    now = "--now" in toks
                    for u in units:
                        _, active = _cap(["systemctl"] + (["--user"] if user else []) + ["is-active", u])
                        _, enabled = _cap(["systemctl"] + (["--user"] if user else []) + ["is-enabled", u])
                        if verb in ("enable", "disable", "mask", "unmask") and enabled:
                            back = {"enabled": "enable", "disabled": "disable", "masked": "mask"}.get(enabled)
                            if back and back != verb:
                                undo.append(pre + "systemctl%s %s %s" % (flag, "unmask" if verb == "mask" else back, _q(u)))
                                if verb == "mask" and enabled == "enabled":
                                    undo.append(pre + "systemctl%s enable %s" % (flag, _q(u)))
                        if verb in ("start", "stop") or now:
                            if verb in ("start", "enable") and active != "active":
                                undo.append(pre + "systemctl%s stop %s" % (flag, _q(u)))
                            elif verb in ("stop", "disable", "mask") and active == "active":
                                undo.append(pre + "systemctl%s start %s" % (flag, _q(u)))
                elif cmd == "sysctl":
                    for a in args:
                        m = re.match(r"^([\w.]+)\s*=", a)
                        if m:
                            try:
                                old = open("/proc/sys/" + m.group(1).replace(".", "/")).read().strip()
                                undo.append(pre + "sysctl -w %s=%s" % (m.group(1), _q(old.replace("\t", " "))))
                            except OSError:
                                pass
                elif cmd == "ufw" and args:
                    if args[0] in ("enable", "disable"):
                        undo.append(pre + "ufw %s" % ("disable" if args[0] == "enable" else "enable"))
                    elif args[0] in ("allow", "deny", "reject", "limit"):
                        undo.append(pre + "ufw delete " + " ".join(_q(a) for a in toks[toks.index(args[0]):]))
                elif cmd in ("apt", "apt-get") and args and args[0] in ("install", "remove", "purge"):
                    pk = [a for a in args[1:] if re.match(r"^[a-z0-9][a-z0-9.+:~-]*$", a)]
                    if args[0] == "install":
                        new = [p for p in pk if _cap(["dpkg-query", "-W", "-f=${Status}", p])[1].find("install ok installed") < 0]
                        if new:
                            undo.append(pre + "apt-get remove -y " + " ".join(new))
                    else:
                        have = [p for p in pk if "install ok installed" in _cap(["dpkg-query", "-W", "-f=${Status}", p])[1]]
                        if have:
                            undo.append(pre + "apt-get install -y " + " ".join(have))
                            notes.append("removed packages come back from the repository; their settings stay if not purged")
                elif cmd in ("pip", "pip3") and args and args[0] == "install":
                    pk = [a for a in args[1:] if not os.path.exists(a)]
                    if pk:
                        undo.append("%s uninstall -y %s" % (cmd, " ".join(_q(p) for p in pk)))
                elif cmd == "crontab" and "-l" not in toks:
                    code, cur = _cap(["crontab", "-l"])
                    if code == 0:
                        n = len(self.entries) + 1
                        bk = os.path.join(self.dir, "%04d-crontab" % n)
                        with open(bk, "w", encoding="utf-8") as f:
                            f.write(cur + "\n")
                        undo.append("crontab %s" % _q(bk))
            except Exception as e:              # never let journaling stop a command
                notes.append("couldn't prepare undo for %s: %s" % (cmd, e))
        return files, undo, notes

    def add(self, entry):
        entry.update(id=len(self.entries) + 1, req=self.request,
                     time=datetime.datetime.now().strftime("%H:%M:%S"), undone=False)
        self.entries.append(entry)
        self._save()
        return entry

    def add_command(self, command, files, undo, notes, code):
        for f in files:
            f["via"] = command
            self.add(f)
        self.add({"kind": "cmd", "command": command, "undo": undo, "notes": notes, "exit": code})

    # ------------------------------------------------------------------ reading
    def of_request(self, req=None):
        req = self.request if req is None else req
        return [e for e in self.entries if e["req"] == req and not e["undone"]]

    def last_request_with_changes(self):
        for e in reversed(self.entries):
            if not e["undone"]:
                return e["req"]
        return None

    @staticmethod
    def describe(e):
        if e["kind"] == "file":
            how = e.get("how", "write")
            if not e.get("existed"):
                return "created %s" % e["path"]
            extra = "" if e.get("backup") else " (%s)" % e.get("note", "no backup")
            return "%s %s%s" % ({"write": "rewrote", "edit": "edited", "deleted": "deleted"}.get(how, "changed (%s)" % how),
                                e["path"], extra)
        tail = "" if e.get("exit") in (0, None) else " (exit %s)" % e.get("exit")
        return "ran: %s%s" % (e["command"][:160], tail)

    def summary(self, req=None):
        es = self.of_request(req)
        if not es:
            return ""
        lines = []
        for e in es:
            lines.append("- " + self.describe(e))
            for u in e.get("undo") or []:
                lines.append("    undo: " + u)
        return "\n".join(lines)

    # ------------------------------------------------------------------ undo
    def undo(self, entries, run):
        """Roll back entries (newest first). `run(command)` runs a command with the user's approval and returns
        (ok, output). Returns a list of result lines."""
        out = []
        self.undoing = True
        try:
            for e in sorted(entries, key=lambda x: -x["id"]):
                if e["undone"]:
                    continue
                if e["kind"] == "cmd":
                    if not e.get("undo"):
                        out.append("  ? %s - no automatic undo for this command" % e["command"][:100])
                        continue
                    ok_all = True
                    for u in e["undo"]:
                        ok, _ = run(u)
                        ok_all &= ok
                    out.append(("  ✓ " if ok_all else "  ✗ ") + "undid: " + e["command"][:100])
                    e["undone"] = ok_all
                    continue
                p = e["path"]
                try:
                    if not e.get("existed"):
                        if os.path.isdir(p) and not os.path.islink(p):
                            shutil.rmtree(p)
                        elif os.path.lexists(p):
                            os.remove(p)
                        out.append("  ✓ removed %s (Lain created it)" % p)
                        e["undone"] = True
                        continue
                    b = e.get("backup")
                    if not b or not os.path.lexists(b):
                        out.append("  ✗ %s - %s" % (p, e.get("note", "no backup")))
                        continue
                    if e.get("isdir"):
                        if os.path.exists(p):
                            shutil.rmtree(p)
                        shutil.copytree(b, p, symlinks=True)
                    else:
                        shutil.copyfile(b, p)
                        if e.get("mode") is not None:
                            os.chmod(p, e["mode"])
                    out.append("  ✓ restored %s" % p)
                    e["undone"] = True
                except PermissionError:
                    if IS_WIN:
                        out.append("  ✗ %s - permission denied (run Lain as administrator to restore it)" % p)
                        continue
                    if not e.get("existed"):
                        ok, _ = run("sudo rm -rf -- %s" % _q(p))
                    elif e.get("isdir"):
                        ok, _ = run("sudo rm -rf -- %s && sudo cp -a -- %s %s" % (_q(p), _q(e["backup"]), _q(p)))
                    else:
                        ok, _ = run("sudo install -m %o -o %s -g %s -- %s %s" % (
                            e.get("mode") or 0o644, e.get("uid", 0), e.get("gid", 0), _q(e["backup"]), _q(p)))
                    out.append(("  ✓ restored %s (with sudo)" if ok else "  ✗ couldn't restore %s") % p)
                    e["undone"] = ok
                except OSError as ex:
                    out.append("  ✗ %s - %s" % (p, ex))
        finally:
            self.undoing = False
            self._save()
        return out
