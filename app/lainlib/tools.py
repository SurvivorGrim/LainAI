"""What Lain can do on the host machine. Anything that changes the machine asks first
(unless you switch on /auto). Command output streams live so you see what's happening."""
import difflib
import fnmatch
import getpass
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import textwrap
import threading
import time

from . import ui, web, checks, systools, devtools, documents, deepread, codetools

IS_WIN = os.name == "nt"
MAX_RESULT = 16000
DEFAULT_TIMEOUT = 120      # seconds; Lain passes a bigger timeout for installs/builds
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache", ".mypy_cache", "target", "dist", "build"}


def clip(text, limit=MAX_RESULT):
    if len(text) <= limit:
        return text
    head, tail = text[: int(limit * 0.7)], text[-int(limit * 0.25):]
    return head + "\n\n[... %d characters omitted ...]\n\n" % (len(text) - len(head) - len(tail)) + tail


_SEARCHERS = {"grep", "egrep", "fgrep", "zgrep", "rg", "pgrep", "findstr", "findstr.exe"}


def _search_last(command):
    """Is the command's last step a search tool (grep, pgrep, rg, findstr) whose exit code 1 just means "no match"?
    Not when && / || decide what ran: then a 1 could come from any step."""
    if "&&" in command or "||" in command:
        return False
    last = re.split(r"[|;\n]", command.strip())[-1].split()
    while last and ("=" in last[0] or last[0] in ("sudo", "command", "env", "nice")):
        last = last[1:]
    return bool(last) and os.path.basename(last[0].strip("'\"")).lower() in _SEARCHERS


def _capture(argv, timeout=20):
    """Run a short read-only helper command and return its output ("" if it isn't available)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r.stdout + (r.stderr if not r.stdout else "")
    except (OSError, subprocess.SubprocessError):
        return ""


def _count_lines(lines, limit):
    """Duplicate lines collapsed into 'Nx line', first-seen order kept (order matters for e.g. dependency cycles)."""
    seen = {}
    for l in lines:
        l = l.strip()
        if l:
            seen[l] = seen.get(l, 0) + 1
    out = [("%dx " % n if n > 1 else "") + l[:300] for l, n in seen.items()]
    return out[:limit] + (["... %d more different lines" % (len(out) - limit)] if len(out) > limit else [])


# commands that (probably) change the system: used for the journal, the finishing check and the post-report block
_CHANGE_WORDS = re.compile(r"(^|[;&|\n(]\s*|\bsudo\s+|\bxargs\s+|\bexec\s+|\btime\s+)(systemctl\b.*\b(enable|disable|start|stop|restart|mask|daemon-reload)"
                     r"|apt(-get)?\s+(install|remove|purge)|dnf\s|pacman\s+-[SR]|pip3?\s+install|npm\s+i|snap\s|flatpak\s+(install|uninstall)"
                     r"|rm\s|mv\s|cp\s|touch\s|truncate\s|dd\s|chmod\s|chown\s|ln\s|mkdir\s|tee\s|sed\s+-i|kill|pkill|crontab|git\s+(commit|push|reset|checkout)"
                     r"|sysctl\s+(-w|-p|--system)|ufw\s+(enable|disable|allow|deny|reject|limit|default|reset|delete)"
                     r"|modprobe\s|usermod\s|chage\s|passwd\s|update-grub|install\s+-"
                     r"|Set-|New-|Remove-|Stop-|Start-|Restart-|Copy-Item|Move-Item|reg\s+(add|delete|import))", re.I)
_REDIRECT = re.compile(r"[^2&<>-]>>?\s*(?!/dev/null|&)[^&\s]")
# code that writes to devices/services/files from inside a script (python -c, node -e...): SDK setters, profile
# loads, saves, direct writes. A shell regex can't see these, so they're matched in the code text itself.
_CODE_WRITES = re.compile(r"\.(set_\w+|load_profile|save_profile|save_mode|delete_profile|apply\w*|commit|write(_\w+)?|"
                          r"send(_\w+)?|clear|unlink|rmtree|remove|rename|replace|chmod|chown|mkdir|makedirs|"
                          r"write_text|write_bytes|truncate|kill|terminate)\s*\(|\bopen\([^)]*['\"][wax+]+['\"]|"
                          r"subprocess\.(run|call|Popen|check_\w+)\s*\(|os\.system\s*\(", re.I)


def _unquoted(command):
    """The command with quoted strings blanked out (so '->' or '>' inside a string isn't a redirect)."""
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", command or "")


class _Changes:
    """Does this command (probably) change something? Shell verbs anywhere, redirects outside quotes, and
    writes made from inside inline code (python -c, node -e, heredocs)."""
    @staticmethod
    def search(command):
        c = command or ""
        if _CHANGE_WORDS.search(c) or _REDIRECT.search(_unquoted(c)):
            return True
        inline = re.search(r"\b(python3?|node|perl|ruby)\b[^|;]*\s(-c|-e)\s|<<-?\s*['\"]?\w+", c)
        return bool(inline and _CODE_WRITES.search(c))


CHANGES = _Changes()


def privilege():
    """Who Lain really runs as: {"root": bool, "user": real user, "home": real user's home, "sudo": started via sudo}.
    Under `sudo linux.sh` the effective user is root but the person at the keyboard is SUDO_USER."""
    if IS_WIN:
        try:
            import ctypes
            admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            admin = False
        return {"root": admin, "user": getpass.getuser(), "home": os.path.expanduser("~"), "sudo": False}
    root = os.geteuid() == 0
    su = os.environ.get("SUDO_USER", "")
    if root and su and su != "root":
        try:
            import pwd
            return {"root": True, "user": su, "home": pwd.getpwnam(su).pw_dir, "sudo": True}
        except (KeyError, ImportError):
            pass
    return {"root": root, "user": getpass.getuser(), "home": os.path.expanduser("~"), "sudo": False}


_BOOT_TARGETS = {"default.target", "multi-user.target", "graphical.target"}


def kill_tree(p):
    """Stop a command and everything it started (bash -c children would otherwise keep running)."""
    if IS_WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        return
    kids, todo = [], [p.pid]
    try:
        procs = {}
        for d in os.listdir("/proc"):
            if d.isdigit():
                try:
                    procs[int(d)] = int(open("/proc/%s/stat" % d).read().rsplit(")", 1)[1].split()[1])
                except (OSError, ValueError, IndexError):
                    pass
        while todo:
            pid = todo.pop()
            for c, pp in procs.items():
                if pp == pid:
                    kids.append(c)
                    todo.append(c)
    except OSError:
        pass
    for pid in [p.pid] + kids:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".gif": "image/gif", ".bmp": "image/bmp"}
MAX_IMAGE = 20 * 2**20


def load_image(path):
    """Read an image file for the model. Raises ValueError with a readable reason."""
    import base64
    path = os.path.normpath(os.path.expanduser(path))
    mime = IMAGE_TYPES.get(os.path.splitext(path)[1].lower())
    if not mime:
        raise ValueError("not a supported image type (use %s): %s" % (", ".join(sorted(IMAGE_TYPES)), path))
    if not os.path.isfile(path):
        raise ValueError("no such file: %s" % path)
    n = os.path.getsize(path)
    if n > MAX_IMAGE:
        raise ValueError("image is too big (%s, max %s)" % (ui.human(n), ui.human(MAX_IMAGE)))
    with open(path, "rb") as f:
        data = base64.b64encode(f.read()).decode("ascii")
    return {"path": path, "bytes": n, "url": "data:%s;base64,%s" % (mime, data)}


def image_message(text, imgs):
    """A user message carrying text plus images (OpenAI format; llama-server shows them to the model)."""
    parts = [{"type": "text", "text": text}]
    for im in imgs:
        parts.append({"type": "image_url", "image_url": {"url": im["url"]}})
    return {"role": "user", "content": parts}


# Changes that look like routine "hardening" but can break a desktop, lock the user out, cut the network or run
# code from the internet. Lain always asks for these - even in /auto - and shows WHY, whatever the model thinks.
# ACTIONS match commands that change something by themselves; FILES match sensitive config paths/settings and only
# count when they're being written (write_file/edit_file, or a command that writes) - reading them is fine.
_RISKY_ACTIONS = [
    (r"kernel\.modules_disabled\s*=\s*1|>\s*/proc/sys/kernel/modules_disabled",
     "kernel.modules_disabled=1 stops the kernel loading ANY driver until reboot: new USB devices (this drive too), "
     "the GPU driver after updates. Saved to sysctl.d it can break graphics or boot."),
    (r"\bkernel\.(sysrq|yama\.\w+|unprivileged_\w+|kexec_\w+|perf_\w+|kptr_restrict|dmesg_restrict)\s*=",
     "kernel security setting - some values break debuggers, Flatpak/Steam/browser sandboxes or emergency keys. "
     "One at a time; note the old value first (sysctl NAME)."),
    (r"\bsysctl\s+(-p|--system)\b",
     "loads kernel settings from files, the same way every boot will. Check each value in them first."),
    (r"\bchmod\b[^|;&]*(/usr/bin/|/usr/lib/gcc|/usr/libexec/gcc)\S*\b(gcc|g\+\+|cc|c\+\+|as|ld|make|clang|cpp)\b",
     "restricting compilers breaks pip/npm builds, DKMS (the NVIDIA driver rebuild after kernel updates) and your own dev work."),
    (r"\bchage\s+(?!-l\b)\S|\b(passwd\s+-[lde]|usermod\s+(-L|--lock|-e|-s\s*/\S*nologin)|deluser|userdel)\b",
     "password expiry or account lock - on a personal computer this mostly risks locking YOU out."),
    (r"\bpip3?\b[^|;&]*\binstall\b[^|;&]*--break-system-packages|--break-system-packages[^|;&]*\binstall\b",
     "installs Python packages around the system package manager - can break system tools that use Python. "
     "Prefer what's already installed, a venv (python3 -m venv), or the distro package; ask the user first."),
    (r"\b(curl|wget)\b[^|;]*\|\s*(sudo\s+)?(ba|z|da)?sh\b",
     "downloads a script from the internet and runs it unseen. Prefer the distro package (apt/dnf), or download, read, then run."),
    (r"(\bcurl\b[^|;]*(\s-[a-zA-Z]*[oO]\b|--output|>)|\bwget\b|Invoke-WebRequest|\biwr\b)[^|;]*"
     r"\.(sh|run|bin|exe|msi|ps1|AppImage|deb|rpm|tar\.gz|tgz|tar\.xz|zip)\b",
     "downloads a program from the internet. Prefer the distro package; otherwise check the official checksum or "
     "signature before running it."),
    (r"\bufw\s+(enable|reset|default\s+deny)|\biptables\s+(-P|-F|--policy|--flush)|\bnft\s+(flush|delete)|"
     r"Set-NetFirewallProfile|netsh\s+advfirewall\s+(reset|set)",
     "firewall policy change - can cut network access (remote sessions, LAN devices, games, printers)."),
    (r"\bsystemctl\s+(stop|disable|mask)\s+[^|;&]*\b(NetworkManager|systemd-networkd|systemd-resolved|wpa_supplicant|"
     r"gdm3?|sddm|lightdm|cosmic-greeter|display-manager|ssh|sshd|polkit|dbus)\b",
     "stops a core service - can cut the network, the desktop login, or remote access."),
    (r"\b(update-grub|grub-install|grub-mkconfig|efibootmgr|kernelstub|bootctl\s+(install|update|remove))\b",
     "bootloader / kernel command line - a mistake here can stop the computer from booting."),
    (r"\b(mkfs\S*|wipefs|fdisk|sfdisk|parted|sgdisk|cryptsetup)\b(?![^|;&]*\s(-l|--list|print|status|luksDump)\b)|\bdd\b[^|;&]*\bof=/dev/",
     "disks or partitions - can destroy data or stop the system from booting."),
    (r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*\s+(/|/etc|/usr|/boot|/var|/home|~)/?(\s|$)", "recursive delete of a system folder."),
    (r"\bapt(-get)?\s+(-y\s+)?(purge|remove|autoremove)\b|\bdnf\s+remove\b|\bpacman\s+-R",
     "removes packages - check what else goes with them first (apt -s remove ...)."),
    (r"\b(Remove-MpPreference|Set-MpPreference\s+[^|;]*-Disable\w*\s+\$?true|Uninstall-WindowsFeature|bcdedit\s+/set|manage-bde\s+-off)\b",
     "turns off a Windows security feature or changes boot settings."),
]
_RISKY_FILES = [
    (r"/etc/default/grub|/boot/(efi|grub|loader)|/etc/kernelstub",
     "bootloader / kernel command line - a mistake here can stop the computer from booting."),
    (r"/etc/(fstab|crypttab)\b", "mounts - a mistake can stop the system from booting."),
    (r"/etc/sudoers|/etc/pam\.d/|/etc/security/|/etc/login\.defs|/etc/ssh/sshd_config|PASS_(MAX|MIN)_DAYS|pam_(pwquality|faillock|tally)",
     "login/sudo/PAM configuration - a mistake can lock you out of sudo or logging in. Keep a root shell open while testing."),
    (r"/etc/sysctl\.(d/|conf)", "permanent kernel settings (applied at every boot) - a bad value survives reboots."),
    (r"/etc/modprobe\.d/", "driver loading rules - blacklisting the wrong module can kill the GPU, Wi-Fi or USB."),
]
_RISKY_ACTIONS = [(re.compile(rx, re.I), why) for rx, why in _RISKY_ACTIONS]
_RISKY_FILES = [(re.compile(rx, re.I), why) for rx, why in _RISKY_FILES]
_WRITES = re.compile(r"\bsed\s+(-[a-zA-Z]*\s+)*-i|\btee\b|(^|[^0-9&<])>>?\s*(?!/dev/null|&)[^\s&]|\b(cp|mv|rm|ln|install|"
                     r"truncate|chmod|chown|nano|vi|vim|perl\s+-[a-z]*i)\b|Set-Content|Add-Content|Out-File|Remove-Item", re.I)


def risk_of(text, writes=True):
    """Why this command (or file write) is a risky change, or "". `writes`: the text writes files (sensitive
    config paths only count then)."""
    text = text or ""
    for rx, why in _RISKY_ACTIONS:
        if rx.search(text):
            return why
    if writes or _WRITES.search(text):
        for rx, why in _RISKY_FILES:
            if rx.search(text):
                return why
    return ""


def _file_risk(path, content):
    """write_file/edit_file: risky config path? (The content only counts for system config - a script or project
    file that merely mentions these settings is fine.)"""
    sysconf = path.replace("\\", "/").startswith(("/etc/", "/boot/", "/proc/", "/sys/"))
    return risk_of(path + ("\n" + content if sysconf else ""))


def kills_engine(text, pid=None):
    """Would this command (or plan step) stop Lain's own chat engine? That always ends the session mid-task."""
    if not re.search(r"\b(kill|pkill|killall|taskkill|Stop-Process)\b", text or "", re.I):
        return False
    return bool(re.search(r"llama[-_]server", text, re.I) or (pid and re.search(r"(?<![\d.])%d(?![\d.])" % pid, text)))


ENGINE_KILL_REFUSAL = (
    "Refused: that stops your own engine (llama-server pid %s) - you'd die mid-task and the session ends. To free the "
    "graphics card for pictures use generate_images (the app pauses you and brings you back). For the user's own GPU "
    "program, don't run it yourself: give them the exact command to run after they close Lain (/quit), and stop.")


def _locate(text, old):
    """Find old_text in a file. Exact first; then line by line ignoring trailing spaces and CRLF/LF differences
    (indentation still has to match). Returns (the exact text in the file, count) or (None, 0)."""
    n = text.count(old)
    if n or not old.strip():
        return (old, n) if n else (None, 0)
    want = [l.rstrip() for l in old.replace("\r\n", "\n").split("\n")]
    while want and not want[0]:
        want.pop(0)
    while want and not want[-1]:
        want.pop()
    if not want:
        return None, 0
    lines = text.split("\n")
    flat = [l.rstrip() for l in lines]
    hits = [i for i in range(len(lines) - len(want) + 1) if flat[i:i + len(want)] == want]
    if not hits:
        return None, 0
    i = hits[0]
    return "\n".join(lines[i:i + len(want)]), len(hits)


def _closest(text, old, path):
    """For a failed edit: show the lines of the file that look most like old_text, so the next try copies them."""
    lines, want = text.split("\n"), [l for l in old.strip("\n").split("\n")]
    if not want or not lines:
        return ""
    k = len(want)
    first = want[0].strip()
    best, at = 0.0, -1
    for i in range(max(1, len(lines) - k + 1)):
        if first and difflib.SequenceMatcher(None, first, lines[i].strip()).quick_ratio() < 0.5:
            continue
        r = difflib.SequenceMatcher(None, "\n".join(want), "\n".join(lines[i:i + k])).ratio()
        if r > best:
            best, at = r, i
    if at < 0 or best < 0.5:
        return " Read the file (read_file with offset) and copy the text exactly - don't retype it from memory."
    shown = "\n".join("%5d  %s" % (at + j + 1, l) for j, l in enumerate(lines[at:at + k]))
    return (" The closest text in %s is at lines %d-%d (%.0f%% alike) - if that's the spot, copy it exactly as "
            "old_text (without the line numbers):\n%s" % (path, at + 1, at + k, best * 100, shown))


def _stray_background(command):
    """A process started with a trailing '&' that isn't bounded by timeout: it outlives the command. Returns the
    command that would be left running, or ''. ('2>&1', '&&' and '&>' are not background.)"""
    command = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda q: "_" * len(q.group(0)), command)   # & in quotes/URLs
    for m in re.finditer(r"(?<![&>|])&(?![&>])", command):
        start = max(command.rfind(sep, 0, m.start()) for sep in ("\n", ";", "&&", "||", "(", "{"))
        seg = command[start + 1:m.start()].lstrip("&|").strip()
        if not seg or seg.startswith(("timeout ", "nohup timeout ")) or re.match(r"^\(?\s*sleep\b", seg):
            continue
        return seg
    return ""


def _self_matching_kill(command):
    """pkill -f PATTERN run through a shell kills that shell too: its own command line contains PATTERN.
    (The usual trick '[p]attern' doesn't match itself.) Returns the pattern, or ''."""
    for m in re.finditer(r"\bpkill\b[^\n;|&]*?\s-\w*f\w*\s+(?:(['\"])(.+?)\1|(\S+))", command):
        pat = m.group(2) or m.group(3) or ""
        if pat and "[" not in pat:
            return pat
    return ""


_HEREDOC_FILE = re.compile(r"\b(cat|tee)\b[^\n|;&]*(>\s*[^\s<>&|;]+[^\n|;&]*<<|<<-?\s*['\"]?\w+['\"]?[^\n]*?(>\s*[^\s&]|\btee\s+\S))")


def _schema(name, desc, props, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": list(required)}}}



_PATHLIKE = re.compile(r"(?:~|\$HOME|(?<![\w.:/-])/)[^\s'\"`;|&<>()]*")


def missing_path(root):
    """A path that doesn't exist is an error, not an empty result - and the nearest existing folder plus similar
    names show where a typo went wrong."""
    parent = root
    while not os.path.isdir(parent):
        up = os.path.dirname(parent)
        if up == parent:
            break
        parent = up
    want = os.path.relpath(root, parent).split(os.sep)[0]
    try:
        names = os.listdir(parent)
    except OSError:
        names = []
    close = difflib.get_close_matches(want, names, n=3, cutoff=0.6)
    t = ("Error: %s doesn't exist - it is NOT an empty folder, nothing is there. The nearest existing folder is %s."
         % (root, parent))
    if close:
        t += (" Similar names in it: %s (only use one if it is what the user named - a different project folder is "
              "not a substitute)." % ", ".join(close))
    return t


class Tools:
    def __init__(self, cwd, files_dir, online, hw):
        self.cwd = cwd
        self.files_dir = files_dir
        self.online = online
        self.hw = hw
        self.auto = False
        self.engine_pid = None     # set by lain.py: Lain's own engine
        self.protected = []        # set by lain.py: Lain's own app/engine/model folders
        self.selfedit = False      # /selfedit: may write_file/edit_file change Lain's own running code?
        self.halt = False          # Ctrl+C pressed: the agent stops the whole request (emergency brake)
        self.shell = "PowerShell" if IS_WIN else "bash"
        self.vision = False        # set by lain.py when the model has its vision add-on loaded
        self.pending_images = []   # images view_image loaded; the agent shows them to the model next
        self.plan = []             # update_plan checklist: [{"step", "status"}], shown with /plan
        self.plan_note = ""
        self.report = []           # last report_findings items [{"n", "finding", "verdict"}]: what the user's numbers mean
        self.priv = privilege()
        # set by lain.py / the agent (None = feature unavailable)
        self.journal = None        # journal.Journal: every change recorded, /undo
        self.memory = None         # memory.Memory: notes about this machine and the user (vault)
        self.docs = None           # docs.Docs: offline documentation
        self.jobs = None           # jobs.Jobs: background commands
        self.scratch = None        # private scratch folder (RAM on Linux) for screenshots etc.
        self.notes_file = None     # scratchpad notes for this conversation (vault)
        self.second_opinion = None # agent callback: fresh-context review
        self.flow = None           # flow.Flow: the phased engineering process (set by the agent)
        self.flow_tool = None      # agent callback for phase_done / hypothesis / change_plan / research
        self.knowledge = None      # knowledge.Knowledge: playbooks, topic facts, approved lessons (vault)
        self.escalate = None       # agent callback: a plain request tried to change something -> start a change task
        self.task_paths = []       # absolute paths the user named in the current request (the task's folder)
        self.near_miss_warned = set()
        self.image_gen = None      # agent callback: draw pictures with Lain's own image models (pauses the chat model)
        self.deep_reader = None    # agent callback: read a text bigger than the context in fresh-context parts

    # ------------------------------------------------------------------ schemas
    def schemas(self):
        s = [
            _schema("run_command",
                    "Run a %s command on the user's computer and return its output and exit code. Each call is a "
                    "fresh shell started in the working directory (use the cwd argument to run elsewhere). "
                    "Commands that need sudo/admin will prompt the user for their password in the terminal. "
                    "Every command must finish on its own: no interactive programs (editors, pagers, top/watch), "
                    "and put limits on anything that can wait (curl --max-time 10, ping -c 3, nc -w 3, head)." % self.shell,
                    {"command": {"type": "string", "description": "the command line to run"},
                     "cwd": {"type": "string", "description": "directory to run in (default: working directory)"},
                     "timeout": {"type": "integer", "description": "seconds before it is stopped (default %d; raise it, up to 3600, for installs, builds or big downloads)" % DEFAULT_TIMEOUT},
                     "background": {"type": "boolean", "description": "run it as a background job and return at once "
                                    "(for long installs/builds/downloads); check it with job_status. Can't ask for a "
                                    "password: run `sudo -v` first if it needs sudo"}},
                    ["command"]),
            _schema("read_file", "Read a text file. Returns numbered lines. Use offset/limit for big files.",
                    {"path": {"type": "string"}, "offset": {"type": "integer", "description": "first line, 1-based"},
                     "limit": {"type": "integer", "description": "max lines (default 400)"}}, ["path"]),
            _schema("write_file", "Create or overwrite a file with the given content (parent folders are created).",
                    {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
        ] + ([
            _schema("generate_images",
                    "Draw pictures with Lain's own image models (on the drive). The app pauses your chat model while "
                    "it draws, so the graphics card is free, then brings you back - this conversation continues. Put "
                    "ALL the pictures you need in one call (each pause costs a minute). Use this instead of installing "
                    "other image generators. The models draw best at 768-1024 px: for small things (game sprites, "
                    "icons, pixel art, textures) draw big, describe ONE subject, centred, the exact view (front view "
                    "for sprites), on a plain flat solid background - then shrink, cut out the background and reduce "
                    "colours with a Pillow script. Describe the content yourself; don't name other games or artists.",
                    {"images": {"type": "array", "items": {"type": "object", "properties": {
                        "path": {"type": "string", "description": "output .png file"},
                        "prompt": {"type": "string", "description": "what to draw, in plain words: subject, view, style, background"},
                        "width": {"type": "integer"}, "height": {"type": "integer"},
                        "seed": {"type": "integer", "description": "same seed + prompt = same picture"},
                        "negative": {"type": "string"}}, "required": ["path", "prompt"]}},
                     "model": {"type": "string", "description": "image model tier from images.conf (Best, Mid, Laptop); "
                                                                "default: the best one that fits the graphics card"}},
                    ["images"]),
        ] if self.image_gen else []) + [
            _schema("edit_file", "Replace an exact piece of text in a file. old_text must match exactly (including "
                    "indentation) and be unique unless replace_all is true. Read the file first.",
                    {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"},
                     "replace_all": {"type": "boolean"}}, ["path", "old_text", "new_text"]),
            _schema("list_dir", "List a directory (names, types, sizes). depth 1-3.",
                    {"path": {"type": "string"}, "depth": {"type": "integer"}}),
            _schema("search_files", "Search file contents with a regular expression (like grep -rn). "
                    "Optionally limit to file names matching a glob such as *.py.",
                    {"pattern": {"type": "string"}, "path": {"type": "string"}, "glob": {"type": "string"},
                     "max_results": {"type": "integer"}}, ["pattern"]),
            _schema("deep_read", "Answer a question about text far too big to read yourself: a huge log, a whole "
                    "folder or project, a long document, or a long command output. The app cuts it into parts, reads "
                    "each part with a fresh context, keeps only what bears on the question (with file:line labels and "
                    "exact quotes) and combines it into one answer. Slow (about one model call per part) but nothing "
                    "is skipped - use it instead of reading big things page by page or guessing from a grep. Ask a "
                    "specific question.",
                    {"question": {"type": "string", "description": "what to find out, e.g. 'when do the USB resets start "
                                  "and what happens right before each one?'"},
                     "path": {"type": "string", "description": "a file or folder to read"},
                     "command": {"type": "string", "description": "or: a read-only command whose whole output is read "
                                 "(e.g. journalctl -b -1 --no-pager)"},
                     "glob": {"type": "string", "description": "only files whose name matches, e.g. *.py (folders)"},
                     "max_parts": {"type": "integer", "description": "most parts to read (default 24)"}},
                    ["question"]),
        ] + ([
            _schema("code_search", "Find code by its SHAPE, not its text (ast-grep): every call, definition or "
                    "statement of a form, whatever the spacing, line breaks or argument names. Write the pattern as "
                    "code in the file's language with wildcards: $X matches one expression/name, $$$ matches any "
                    "number of arguments/statements. Examples: 'requests.get($URL, $$$)' (calls without timeout "
                    "are easy to spot), 'def $F($$$): $$$' (Python functions), 'console.log($$$)', "
                    "'if err != nil { return $E }', 'open($P, \"w\")'. Better than search_files for code: no false "
                    "hits in comments/strings, and multi-line calls are found.",
                    {"pattern": {"type": "string"}, "lang": {"type": "string", "description": "python, javascript, "
                     "typescript, tsx, rust, go, c, cpp, java, csharp, bash, ruby, php, lua, kotlin, swift, html, css, json, yaml"},
                     "path": {"type": "string", "description": "file or folder (default: working directory)"},
                     "max_results": {"type": "integer"}}, ["pattern", "lang"]),
        ] if codetools.find("ast-grep") else []) + [
            _schema("system_info", "Details about this computer: OS, CPU, RAM, GPU, disks, user, working directory.", {}),
            _schema("service_health", "What's supposed to run but isn't: failed services, services set to start at "
                    "boot/login that are NOT running (and whether they started at all), and this boot's warnings from "
                    "the service manager (dependency/ordering cycles, crashes, failed starts). With name, also the full "
                    "status, unit file and recent log lines of every service/task matching it. Use it early whenever "
                    "something stopped working, isn't there after a reboot, or 'used to work'. Read-only.",
                    {"name": {"type": "string", "description": "optional word to focus on, e.g. rgb, docker, nginx"}}),
            _schema("security_overview", "What THIS machine is and what is actually exposed - the context every "
                    "security finding must be judged against: who Lain runs as, desktop or server, how many people "
                    "log in, every service listening on the network (with the program behind it, and whether it is "
                    "reachable from other devices or only this PC), SSH/remote-desktop, firewall, disk encryption, "
                    "Secure Boot, updates, admin accounts, antivirus. Read-only. Call it FIRST in any security "
                    "review, audit, hardening or 'is my PC safe' task - before and next to any scanner.", {}),
            _schema("report_findings", "Present the results of a review, audit or scan to the user as ONE numbered "
                    "list the app renders as a table. For EACH finding judge it against this machine (from "
                    "security_overview): does it matter here, what exactly the fix changes, what the fix could break, "
                    "and your verdict. Include things the scanners missed. The user answers with these numbers. "
                    "Change nothing until they do.",
                    {"title": {"type": "string"},
                     "context": {"type": "string", "description": "1-2 lines: what kind of machine this is and what is exposed"},
                     "ran": {"type": "string", "description": "which scans/checks actually ran (and which were installed but NOT run)"},
                     "items": {"type": "array", "items": {"type": "object", "properties": {
                         "finding": {"type": "string", "description": "short name, with the scanner's ID if any"},
                         "here": {"type": "string", "description": "does it matter on THIS machine, and why"},
                         "fix": {"type": "string", "description": "exactly what would be changed"},
                         "fix_risk": {"type": "string", "enum": ["none", "low", "medium", "high"]},
                         "risk_why": {"type": "string", "description": "what the fix could break"},
                         "verdict": {"type": "string", "enum": ["do", "optional", "skip"]}},
                         "required": ["finding", "here", "fix", "fix_risk", "verdict"]}},
                     "summary": {"type": "string", "description": "one or two lines: the bottom line and your recommendation"}},
                    ["title", "items"]),
            _schema("update_plan", "Keep a short checklist for any task that needs more than a couple of steps. "
                    "Call it before you start and whenever a step changes status; always send the whole list. "
                    "Exactly one step should be in_progress while you work. The user sees it (and can view it any "
                    "time with /plan). Use note for the key finding so far (e.g. the root cause).",
                    {"steps": {"type": "array", "items": {"type": "object", "properties": {
                        "step": {"type": "string"},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "done"]}},
                        "required": ["step", "status"]}},
                     "note": {"type": "string", "description": "optional: key finding or current understanding"}},
                    ["steps"]),
        ]
        s += [
            _schema("multi_edit", "Several exact replacements in ONE file, applied in order, shown as one diff with one "
                    "approval. Use instead of many edit_file calls on the same file.",
                    {"path": {"type": "string"}, "edits": {"type": "array", "items": {"type": "object", "properties": {
                        "old_text": {"type": "string"}, "new_text": {"type": "string"}, "replace_all": {"type": "boolean"}},
                        "required": ["old_text", "new_text"]}}}, ["path", "edits"]),
            _schema("find_files", "Find files or folders by NAME (glob like *.ps1 or part of the name) under a folder. "
                    "Use it before guessing paths.",
                    {"pattern": {"type": "string"}, "path": {"type": "string", "description": "folder to search (default: working directory)"},
                     "kind": {"type": "string", "enum": ["file", "dir", "any"]}, "max_depth": {"type": "integer"},
                     "newer_than_days": {"type": "number", "description": "only things changed in the last N days"}}, ["pattern"]),
            _schema("document_info", "Measure a PDF or DOCX: page size, page count, fonts with sizes and colours, bold "
                    "share, margins, text preview. Give compare=ORIGINAL to list the differences - use it before you "
                    "say a document has the same format as another. In Vision mode, preview=true also shows you the "
                    "rendered pages.",
                    {"path": {"type": "string"}, "compare": {"type": "string", "description": "optional: a second document to compare with"},
                     "preview": {"type": "boolean"}}, ["path"]),
            _schema("outline", "The structure of a source/config file with line numbers (classes, functions, headings, "
                    "sections) - then read only the lines you need with read_file offset/limit.",
                    {"path": {"type": "string"}}, ["path"]),
            _schema("git", "Read-only git for the working directory's repo: status, diff (vs last commit, incl. new "
                    "files), log, show COMMIT, blame FILE. Changes (commit, push...) go through run_command.",
                    {"action": {"type": "string", "enum": ["status", "diff", "log", "show", "blame"]},
                     "target": {"type": "string", "description": "file path or commit"},
                     "path": {"type": "string", "description": "repo folder (default: working directory)"}}, ["action"]),
            _schema("run_tests", "Find and run the project's test suite (pytest, npm test, cargo test, go test, make test). "
                    "Run it after code changes.",
                    {"path": {"type": "string", "description": "project folder (default: working directory)"},
                     "command": {"type": "string", "description": "optional: a specific test command instead of the detected one"}}),
            _schema("docs", "Offline documentation: man pages, --help, /usr/share/doc, PowerShell Get-Help, and the "
                    "offline libraries on the drive (Arch Wiki, DevDocs, Stack Exchange, Wikipedia - if installed). "
                    "Use it instead of guessing options or syntax. A single command name gives its manual; words "
                    "search everything. Use find=WORD to get only the parts of a long page that mention it.",
                    {"query": {"type": "string"}, "find": {"type": "string"},
                     "source": {"type": "string", "enum": ["auto", "man", "system", "library"]},
                     "open": {"type": "string", "description": "a reference from a search result (kiwix:..., man:..., doc:...)"},
                     "book": {"type": "string", "description": "limit library search to one book (e.g. archlinux, python)"}}),
            _schema("package_info", "What a package/command/file is and where it came from: owning package, version, "
                    "installed on purpose or as a dependency, repository, what depends on it, what removing or "
                    "installing it would pull in (dry run), snap/flatpak/pip/AppImage. Read-only.",
                    {"name": {"type": "string", "description": "package name, command name or file path"}}, ["name"]),
            _schema("hardware_info", "Hardware details: board/BIOS, USB devices with their link speed (spots USB2 "
                    "fallbacks), PCI devices + drivers in use, disks + SMART health, temperatures, GPU, memory, kernel "
                    "hardware errors this boot. Read-only.",
                    {"area": {"type": "string", "enum": ["all", "board", "usb", "pci", "disks", "sensors", "gpu", "memory", "errors"]}}),
            _schema("net_diag", "Network diagnosis: interfaces, routes, VPN, DNS servers, and tests (router ping, DNS "
                    "lookup, internet TCP, optional host:port). Tests ask first when Lain is offline.",
                    {"target": {"type": "string", "description": "optional host or host:port to test"}}),
            _schema("measure", "Measure over time instead of guessing: cpu, mem, gpu, process:NAME_OR_PID (CPU %, "
                    "memory), dir:PATH (files/size growth per minute) - or a command run repeatedly with a number "
                    "parsed from its output. Returns min/avg/max/stdev.",
                    {"what": {"type": "string", "description": "cpu | mem | gpu | process:NAME | dir:PATH | command"},
                     "command": {"type": "string", "description": "for what=command: a quick read-only command"},
                     "pattern": {"type": "string", "description": "regex with one group for the number (default: first number)"},
                     "seconds": {"type": "number"}, "interval": {"type": "number"}}, ["what"]),
            _schema("job_status", "Background jobs: without id, list them; with id, its state and last output lines. "
                    "To wait for a job, pass wait=SECONDS: it returns as soon as the job finishes (or when the time "
                    "is up) - never use sleep commands to wait.",
                    {"id": {"type": "integer"}, "lines": {"type": "integer"},
                     "wait": {"type": "integer", "description": "wait up to this many seconds (max 900) for the job to finish"}}),
            _schema("job_stop", "Stop a background job.", {"id": {"type": "integer"}}, ["id"]),
            _schema("remember", "Save a lasting fact to your memory (encrypted in the vault, shown to you in future "
                    "sessions): how this computer is set up (paths, services, what the user built and why), the user's "
                    "preferences, decisions. Only stable, useful facts - not task progress. ONE fact per call (call it "
                    "several times for several facts) so each can be updated or forgotten on its own. scope: machine "
                    "(this computer) or general (the user).",
                    {"fact": {"type": "string"}, "scope": {"type": "string", "enum": ["machine", "general"]}}, ["fact"]),
            _schema("recall", "Search your memory for notes (all of them are not always shown).",
                    {"query": {"type": "string"}}, ["query"]),
            _schema("forget", "Delete memory notes containing this text (when something is no longer true).",
                    {"text": {"type": "string"}}, ["text"]),
            _schema("notes", "Your scratchpad for this conversation (kept out of the context until you read it; "
                    "survives context trimming): research findings, long outputs you'll need later, sources.",
                    {"action": {"type": "string", "enum": ["add", "read", "clear"]}, "text": {"type": "string"}}, ["action"]),
            _schema("expect_after_reboot", "Register read-only checks to run automatically the next time Lain starts "
                    "after a reboot (e.g. a service you set up should be active). Results are shown to the user and "
                    "you.",
                    {"checks": {"type": "array", "items": {"type": "object", "properties": {
                        "what": {"type": "string"}, "command": {"type": "string", "description": "read-only command"},
                        "expect": {"type": "string", "description": "exit0 (default) or contains:TEXT"}},
                        "required": ["what", "command"]}}}, ["checks"]),
            _schema("undo", "Roll back recorded changes (files restored from the app's backups, undo commands that "
                    "were worked out before the change ran). scope: last (the last request that changed things) or "
                    "all (this session). The user approves.",
                    {"scope": {"type": "string", "enum": ["last", "all"]}}),
            _schema("second_opinion", "Ask a fresh reviewer (same model, clean context, sees only the goal, your plan "
                    "and the steps so far) for the real cause and a different approach. Use when stuck or before a "
                    "big, risky change.",
                    {"question": {"type": "string"}}, ["question"]),
        ]
        if self.vision:
            s += [_schema("screenshot", "Take a screenshot of the whole screen and look at it.", {}),
                  _schema("zoom", "Look closer at part of an image: crop a region (fractions 0-1 of width/height) and "
                          "enlarge it - for small text or details.",
                          {"path": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"},
                           "w": {"type": "number"}, "h": {"type": "number"}, "scale": {"type": "number"}},
                          ["path", "x", "y", "w", "h"])]
        if self.vision:
            s.append(_schema("view_image", "Look at an image file (PNG, JPEG, WebP, GIF, BMP): screenshots, photos, "
                             "charts, scanned documents. The image is shown to you right after this call. To see the "
                             "screen, first save a screenshot with run_command, then view it.",
                             {"path": {"type": "string"}}, ["path"]))
        s += [
            _schema("learn", "Save a lasting DOMAIN fact you verified (how a program/protocol/device behaves, a "
                    "known issue and its fix) to your topic knowledge in the vault, with its source. Facts about "
                    "this particular computer go to remember instead.",
                    {"topic": {"type": "string", "description": "short topic, e.g. openrgb, systemd-user-units, nginx"},
                     "fact": {"type": "string"}, "source": {"type": "string", "description": "URL, man page or 'tested here'"}},
                    ["topic", "fact"]),
            _schema("propose_lesson", "Propose a rule for YOURSELF after you made a mistake (e.g. 'SDK objects are "
                    "snapshots - refresh before each reading'). The user decides whether you keep it.",
                    {"rule": {"type": "string"}, "why": {"type": "string"}}, ["rule", "why"]),
        ]
        if self.flow and self.flow.active():
            s += [
                _schema("phase_done", "Finish the current phase of the task. The app checks the phase's requirements "
                        "and moves on (or tells you what's missing).",
                        {"summary": {"type": "string", "description": "what this phase found or did (cite E/U IDs)"}}, ["summary"]),
                _schema("hypothesis", "Add or update a hypothesis about the cause. Keep 2-4 competing ones; mark them "
                        "supported/refuted with evidence IDs from tool results (E7) or the user's words (U2).",
                        {"id": {"type": "string", "description": "H1, H2... (omit to add a new one)"},
                         "statement": {"type": "string"}, "predicts": {"type": "string", "description": "what we'd observe if true"},
                         "test": {"type": "string", "description": "a read-only test that tells it apart from the others"},
                         "status": {"type": "string", "enum": ["open", "supported", "refuted", "untested"],
                                    "description": "supported: it causes (part of) the problem - several can be "
                                                   "supported when several things contribute; untested: can't be "
                                                   "tested read-only or doesn't matter now (say why in predicts/test)"},
                         "evidence": {"type": "array", "items": {"type": "string"}},
                         "confidence": {"type": "number"}}, ["statement"]),
                _schema("change_plan", "The fix as a reviewable plan: steps (action, expect, check, rollback) and "
                        "success criteria - read-only commands with the result that proves it worked, decided now.",
                        {"steps": {"type": "array", "items": {"type": "object", "properties": {
                            "action": {"type": "string"}, "expect": {"type": "string"}, "check": {"type": "string"},
                            "rollback": {"type": "string"}}, "required": ["action", "check", "rollback"]}},
                         "criteria": {"type": "array", "items": {"type": "object", "properties": {
                             "what": {"type": "string"}, "command": {"type": "string"},
                             "expect": {"type": "string", "description": "exit0 | contains:TEXT | not:TEXT | regex:RE | <N | >=N (first number in "
                                       "the output) | ask:QUESTION (the app shows the command's output and asks the user - for "
                                       "what only a person can judge: how pictures look, sound, feel of a UI)"}},
                             "required": ["what", "command"]}},
                         "scope": {"type": "string", "description": "exactly what will be touched"},
                         "safe_test": {"type": "string", "description": "how to test it safely first (dry run, copy, one device)"}},
                        ["steps", "criteria"]),
                _schema("research", "Check a hypothesis or symptom against outside knowledge in one call: builds "
                        "search queries (personal details removed), searches the offline libraries%s, reads the "
                        "best sources and returns matching known issues with their fixes and sources." % (
                            " and the web" if self.online else ""),
                        {"question": {"type": "string", "description": "symptom + product + version, or the hypothesis to check"}},
                        ["question"]),
                _schema("save_playbook", "Save a solved problem for next time: symptom, root cause, fix, how it was "
                        "verified, and what was misleading.",
                        {"title": {"type": "string"}, "symptom": {"type": "string"}, "cause": {"type": "string"},
                         "fix": {"type": "string"}, "verify": {"type": "string"}, "misleading": {"type": "string"},
                         "tags": {"type": "array", "items": {"type": "string"}}}, ["symptom", "cause", "fix"]),
            ]
            s = [x for x in s if self.flow.allowed(x["function"]["name"]) or x["function"]["name"] in ("learn", "propose_lesson")]
        if self.online:
            s += [
                _schema("web_search", "Search the web (DuckDuckGo). Returns titles, URLs and snippets.",
                        {"query": {"type": "string"}, "max_results": {"type": "integer"}}, ["query"]),
                _schema("fetch_url", "Download a web page (or PDF) and return its readable text. Long pages: use "
                        "start to read further.",
                        {"url": {"type": "string"}, "max_chars": {"type": "integer"},
                         "start": {"type": "integer", "description": "character offset to continue from"}}, ["url"]),
            ]
            if self.flow and self.flow.active():
                s = [x for x in s if self.flow.allowed(x["function"]["name"])]
        if self.flow and self.flow.active():
            s = [x for x in s if x["function"]["name"] != "update_plan"]      # the flow has its own plan
        return s

    # ------------------------------------------------------------------ helpers
    def path(self, p):
        p = os.path.expandvars(os.path.expanduser(p or "."))
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(self.cwd, p))

    def _touches_self(self, command=None, path=None):
        """Would this kill Lain's engine or change Lain's own files? Then always ask, even in /auto."""
        norm = lambda x: os.path.normcase(os.path.realpath(x))
        if path:
            rp = norm(path)
            return any(rp == norm(d) or rp.startswith(norm(d) + os.sep) for d in self.protected)
        c = command or ""
        if re.search(r"llama-server|\b(pkill|killall|taskkill|Stop-Process)\b", c, re.I):
            return True
        if self.engine_pid and re.search(r"\bkill\b.*\b%d\b" % self.engine_pid, c):
            return True
        return any(os.path.normcase(d) in os.path.normcase(c) for d in self.protected)

    def _self_locked(self, p):
        """write_file/edit_file on Lain's own running install while self-editing is locked -> refusal text."""
        if self.selfedit or not self._touches_self(path=p):
            return ""
        ui.out("    " + ui.WARN + "refused: that's Lain's own running code - self-edit is locked (/selfedit unlocks it)" + ui.R)
        return ("Refused: %s is part of your own LIVE install on the drive, and self-editing is locked. Don't modify "
                "yourself. If the user wants the Lain AI project changed, work in their development copy (the git repo) "
                "instead. Only if they really mean this running copy, tell them to type /selfedit first." % p)

    def _approve(self, what, force=False, risk=""):
        if risk:
            ui.out("    " + ui.RED + "⚠ risky: " + risk + ui.R)
            ui.out("    " + ui.DIM + "(always asks, even in auto mode)" + ui.R)
            force = True
        elif force:
            ui.out("    " + ui.WARN + "this touches Lain's own engine or files - asking even in auto mode" + ui.R)
            if not self.selfedit:
                ui.out("    " + ui.WARN + "(self-edit is locked: say no unless you want Lain to change her running copy)" + ui.R)
        if self.auto and not force:
            ui.out("    " + ui.DIM + "(auto-approved)" + ui.R)
            return True, ""
        ui.flush_input()             # keys typed or pasted earlier must never answer this prompt
        while True:
            try:
                a = input("    " + ui.WARN + "allow?" + ui.R + " [y]es / [n]o / [a]lways this session > ").strip().lower()
            except EOFError:
                ui.out()
                a = "n"
            except KeyboardInterrupt:
                ui.out()
                self.halt = True
                return False, "The user hit the emergency brake (Ctrl+C). Stop and wait for their next message."
            if force and a == "":
                a = "n"              # protected actions need an explicit yes
            if a in ("y", "yes", ""):
                return True, ""
            if a in ("a", "always"):
                if force:
                    return True, ""  # yes once; protected actions never switch on auto mode
                self.auto = True
                ui.out("    " + ui.WARN + "auto-approve is ON for this session (/auto to turn it off)" + ui.R)
                return True, ""
            if a in ("n", "no"):
                try:
                    why = input("    " + ui.DIM + "tell Lain why / what to do instead (optional) > " + ui.R).strip()
                except (EOFError, KeyboardInterrupt):
                    why = ""
                return False, why

    @staticmethod
    def _show_diff(old, new, path):
        d = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "a/" + os.path.basename(path),
                                      "b/" + os.path.basename(path), lineterm="", n=2))
        shown = 0
        for line in d[2:]:
            if shown >= 40:
                ui.out("    " + ui.DIM + "... (%d more diff lines)" % (len(d) - 2 - shown) + ui.R)
                break
            color = ui.OK if line.startswith("+") else ui.RED if line.startswith("-") else ui.DIM
            ui.out("    " + color + line[:ui.cols() - 6] + ui.R)
            shown += 1
        added = sum(1 for l in d if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in d if l.startswith("-") and not l.startswith("---"))
        return added, removed

    # ------------------------------------------------------------------ dispatch
    def run(self, name, args):
        if self.flow and self.flow.active() and name in ("phase_done", "hypothesis", "change_plan", "research"):
            if not self.flow_tool:
                return "Error: not available."
            try:
                return clip(self.flow_tool(name, args))
            except TypeError as e:
                return "Error: bad arguments for %s: %s" % (name, e)
        if self.flow and self.flow.active() and not self.flow.allowed(name) and name not in ("learn", "propose_lesson"):
            return ("Not run: %s isn't available in the %s phase. %s" % (
                name, self.flow.phase, "This phase is read-only - put changes in the plan." if self.flow.readonly()
                else "Finish this phase with phase_done first."))
        fn = getattr(self, "t_" + name, None)
        if not fn or (name in ("web_search", "fetch_url") and not self.online):
            return "Error: unknown tool %r" % name
        miss = self.near_misses(args) if isinstance(args, dict) else []
        if miss:
            used, want = miss[0]
            changes = name in ("write_file", "edit_file", "multi_edit") or (
                name == "run_command" and bool(CHANGES.search(str(args.get("command", "")))))
            if changes and (used, want) not in self.near_miss_warned:
                self.near_miss_warned.add((used, want))
                ui.out("    " + ui.WARN + "└ wrong folder? %s vs the task's %s - not done" % (used, want) + ui.R)
                return ("Not done: this uses %s, but the folder the user named for this task is %s. The names are "
                        "close, so this is probably a misspelling. Use the user's path exactly. (If you really mean "
                        "%s, run the same call again.)" % (used, want, used))
        try:
            res = fn(**args)
            if miss and isinstance(res, str):
                res = ("[note: you used %s - the user's task folder is %s. Check the spelling.]\n" % miss[0]) + res
            return clip(res) if isinstance(res, str) else res
        except TypeError as e:
            return "Error: bad arguments for %s: %s" % (name, e)
        except Exception as e:
            return "Error: %s: %s" % (type(e).__name__, e)

    def near_misses(self, args):
        """[(path used, task path)] for paths in a call that look like a misspelling of the folder the user named
        (/home/u/my-gmae for /home/u/my-game, a similarly named sibling folder for the one asked about)."""
        if not self.task_paths:
            return []
        found = []
        for key, v in args.items():
            if not isinstance(v, str):
                continue
            cands = _PATHLIKE.findall(v)[:40]
            if key in ("path", "cwd", "compare") and v and not os.path.isabs(os.path.expanduser(v)):
                cands.append(v)
            for raw in cands:
                p = self.path(raw.rstrip(".,:;!?)]}"))
                pp = p.split(os.sep)
                for t in self.task_paths:
                    tp = t.split(os.sep)
                    if len(pp) < len(tp) or pp[:len(tp) - 1] != tp[:-1]:
                        continue
                    used = os.sep.join(pp[:len(tp)])
                    a, b = tp[-1].lower(), pp[len(tp) - 1].lower()
                    if not b or a == b or used in self.task_paths:
                        continue
                    if difflib.SequenceMatcher(None, a, b).ratio() >= 0.6 and (used, t) not in found:
                        found.append((used, t))
        return found

    def plan_lines(self):
        marks = {"done": (ui.OK, "✓"), "in_progress": (ui.WARN, "▸"), "pending": (ui.DIM, "○")}
        out = []
        for st in self.plan:
            c, m = marks.get(st["status"], marks["pending"])
            out.append("    " + c + m + " " + st["step"] + ui.R)
        if self.plan_note:
            out.append("    " + ui.DIM + "note: " + self.plan_note + ui.R)
        return out

    def plan_text(self):
        marks = {"done": "[x]", "in_progress": "[>]", "pending": "[ ]"}
        t = "\n".join("%s %s" % (marks.get(st["status"], "[ ]"), st["step"]) for st in self.plan)
        return t + ("\nnote: " + self.plan_note if self.plan_note else "")

    def unfinished(self):
        return [st["step"] for st in self.plan if st["status"] != "done"]

    def t_update_plan(self, steps, note=""):
        if not isinstance(steps, list) or not steps:
            return "Error: steps must be a non-empty list of {step, status}."
        plan = []
        for st in steps[:30]:
            if not isinstance(st, dict) or not str(st.get("step", "")).strip():
                return "Error: each step needs a 'step' text and a 'status' (pending, in_progress, done)."
            status = st.get("status") if st.get("status") in ("pending", "in_progress", "done") else "pending"
            plan.append({"step": str(st["step"]).strip()[:160], "status": status})
        self.plan, self.plan_note = plan, str(note or "").strip()[:300]
        for l in self.plan_lines():
            ui.out(l)
        return "[plan] Plan updated:\n" + self.plan_text()

    def t_view_image(self, path):
        if not self.vision:
            return "Error: this model has no vision add-on loaded. Ask the user to start Lain in a Vision mode."
        img = load_image(self.path(path))
        self.pending_images.append(img)
        return "Loaded %s (%s). It is attached in the next message." % (img["path"], ui.human(img["bytes"]))

    def headline(self, name, args):
        if name == "run_command":
            return args.get("command", "")
        if name in ("read_file", "write_file", "edit_file", "list_dir"):
            return args.get("path", ".")
        if name == "generate_images":
            ims = args.get("images") if isinstance(args.get("images"), list) else []
            return "%d picture%s%s" % (len(ims), "" if len(ims) == 1 else "s",
                                      " -> " + os.path.dirname(str(ims[0].get("path", ""))) if ims and isinstance(ims[0], dict) else "")
        if name == "search_files":
            return "%r in %s" % (args.get("pattern", ""), args.get("path", "."))
        if name == "web_search":
            return args.get("query", "")
        if name == "fetch_url":
            return args.get("url", "")
        if name == "view_image":
            return args.get("path", "")
        if name in ("find_files",):
            return "%s in %s" % (args.get("pattern", ""), args.get("path", "."))
        if name in ("outline", "multi_edit", "zoom"):
            return args.get("path", "")
        if name == "document_info":
            return args.get("path", "") + ("  vs " + args["compare"] if args.get("compare") else "")
        if name == "docs":
            return (args.get("open") or args.get("query", "")) + ("  (find: %s)" % args["find"] if args.get("find") else "")
        if name in ("package_info",):
            return args.get("name", "")
        if name in ("hardware_info",):
            return args.get("area", "all")
        if name == "measure":
            return "%s %s for %ss" % (args.get("what", ""), args.get("command", ""), args.get("seconds", 10))
        if name in ("remember", "forget", "recall"):
            return args.get("fact") or args.get("text") or args.get("query", "")
        if name == "git":
            return "%s %s" % (args.get("action", ""), args.get("target", ""))
        if name in ("job_status", "job_stop"):
            return str(args.get("id", "all"))
        if name == "second_opinion":
            return args.get("question", "")[:100]
        if name == "notes":
            return args.get("action", "")
        if name in ("phase_done",):
            return args.get("summary", "")[:100]
        if name == "hypothesis":
            return "%s %s %s" % (args.get("id", "new"), args.get("status", ""), args.get("statement", "")[:80])
        if name == "change_plan":
            return "%d steps, %d criteria" % (len(args.get("steps") or []), len(args.get("criteria") or []))
        if name in ("research",):
            return args.get("question", "")[:100]
        if name in ("learn", "save_playbook", "propose_lesson"):
            return (args.get("topic") or args.get("title") or args.get("symptom") or args.get("rule") or "")[:80]
        if name == "report_findings":
            return "%s (%d items)" % (args.get("title", ""), len(args.get("items") or []))
        if name == "update_plan":
            st = args.get("steps") if isinstance(args.get("steps"), list) else []
            return "%d steps, %d done" % (len(st), sum(1 for x in st if isinstance(x, dict) and x.get("status") == "done"))
        return ""

    # ------------------------------------------------------------------ tools
    def t_run_command(self, command, cwd=None, timeout=DEFAULT_TIMEOUT, background=False):
        try:
            timeout = max(1, min(int(timeout or DEFAULT_TIMEOUT), 3600))
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        where = self.path(cwd) if cwd else self.cwd
        if where != self.cwd:
            ui.out("    " + ui.DIM + "in " + where + ui.R)
        if not re.sub(r"(?m)^\s*(#.*|echo\b.*|true|:)?\s*$", "", command).strip():
            return ("Not run: that command does nothing (only comments/echo). Don't use run_command to think out loud - "
                    "decide, then run a real command, call a tool, or answer.")
        if not IS_WIN and re.fullmatch(r"\s*sleep\s+[\d.]+[smh]?\s*(([;&]+|&&)\s*echo\b[^;&|]*)?\s*", command):
            return ("Not run: don't sleep to pass time. To wait for a background job use job_status with id and "
                    "wait=SECONDS - it returns as soon as the job is done.")
        if _HEREDOC_FILE.search(command):
            return ("Not run: write files with write_file (or edit_file), not with a heredoc in the shell - those show "
                    "the user a diff, keep a backup for undo and check the syntax.")
        if not IS_WIN:
            stray = _stray_background(command)
            if stray:
                return ("Not run: '%s &' starts a process that keeps running after this command ends - nobody tracks "
                        "or stops it (test copies pile up). To look at a program for a few seconds, bound it: "
                        "'timeout 10 PROGRAM & sleep 4; <your check>' - it ends by itself. For long-running work use "
                        "run_command with background=true, then job_status / job_stop." % stray[:80])
            self_kill = _self_matching_kill(command)
            if self_kill:
                return ("Not run: pkill -f '%s' also matches the shell running this command (its command line "
                        "contains that text), so it kills its own command. Kill by PID instead (list them with "
                        "pgrep -af '[%s]%s'), or stop a background job with job_stop." % (
                            self_kill, self_kill[0], self_kill[1:]))
        if self.escalate and not (self.flow and self.flow.active()) and CHANGES.search(command):
            stop = self.escalate("run: " + command.strip().splitlines()[-1][:120])
            if stop:
                return stop
        if self.flow and self.flow.readonly() and CHANGES.search(command):
            ui.out("    " + ui.WARN + "refused: the %s phase is read-only (look, don't touch) - /allow lets Lain change "
                   "things anyway" % self.flow.phase + ui.R)
            return ("Not run: you're in the %s phase, which is read-only, and this command would change something "
                    "(even a test that sets, loads, saves, restarts or writes counts). Find out with read-only "
                    "commands; put any change in the plan." % self.flow.phase)
        if kills_engine(command, self.engine_pid):
            ui.out("    " + ui.WARN + "refused: that would kill Lain's own engine" + ui.R)
            return "Not run. " + ENGINE_KILL_REFUSAL % self.engine_pid
        if background and self.jobs is None:
            background = False
        ok, why = self._approve("run in the background" if background else "run",
                                self._touches_self(command=command + " " + where), risk_of(command, writes=False))
        if not ok:
            return "The user declined to run this command." + (" They said: " + why if why else "")
        jr = self.journal if self.journal and not self.journal.undoing and CHANGES.search(command) else None
        plan = jr.command_plan(command) if jr else ([], [], [])
        if background:
            if not IS_WIN and re.search(r"\bsudo\b", command) and subprocess.run(
                    ["sudo", "-n", "true"], capture_output=True).returncode != 0:
                return ("Not started: a background job can't ask for the sudo password. Run `sudo -v` with run_command "
                        "first (the user types the password once), then start the job again.")
            jid = self.jobs.start(command, where)
            if jr:
                jr.add_command(command + "  (background job %d)" % jid, *plan, None)
            ui.out("    " + ui.OK + "└ started background job %d - Lain can keep working (job_status %d)" % (jid, jid) + ui.R)
            return "Started background job %d. Check it with job_status (id %d); it keeps running while you work." % (jid, jid)
        if IS_WIN:
            argv = ["powershell.exe", "-NoProfile", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
        else:
            argv = ["bash", "-c", command]
        t0 = time.time()
        p = subprocess.Popen(argv, cwd=where, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        chunks, shown, hidden = [], [0], [0]
        size = [0]
        last = [time.time()]            # when the command last printed something
        lock = threading.Lock()
        status_on = [False]

        def show(text):
            with lock:
                if status_on[0]:
                    ui.clear_line()
                    status_on[0] = False
                ui.out(text)

        def pump():
            for raw in iter(p.stdout.readline, b""):
                last[0] = time.time()
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if size[0] < 2_000_000:
                    chunks.append(line)
                    size[0] += len(line) + 1
                if shown[0] < 80:
                    show("    " + ui.DIM + "│ " + line[: ui.cols() - 8] + ui.R)
                    shown[0] += 1
                else:
                    hidden[0] += 1
                    if hidden[0] % 200 == 1:
                        show("    " + ui.DIM + "│ ... (output continues, %d more lines so far)" % hidden[0] + ui.R)
        th = threading.Thread(target=pump, daemon=True)
        th.start()
        status, stopped_by_user = "", False
        try:
            while True:                 # wait, and keep a live "still running" line so the user can check in
                try:
                    p.wait(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                now = time.time()
                if now - t0 >= timeout:
                    kill_tree(p)
                    status = "stopped after %ds time limit" % timeout
                    break
                quiet = now - last[0]
                if quiet >= 5:
                    with lock:
                        ui.clear_line()
                        ui.out("    %s%s running %s · no output for %s · limit %s · Ctrl+C stops it%s" % (
                            ui.DIM, ui.SPIN[int(now) % len(ui.SPIN)], ui.fmt_time(now - t0), ui.fmt_time(quiet),
                            ui.fmt_time(timeout), ui.R), end="")
                        status_on[0] = True
        except KeyboardInterrupt:
            kill_tree(p)
            stopped_by_user = True
            status = "stopped by the user"
        with lock:
            if status_on[0]:
                ui.clear_line()
                status_on[0] = False
        th.join(2)
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            kill_tree(p)
            p.wait()
        ui.restore_tty()                # e.g. sudo stopped at its password prompt leaves echo off
        el = time.time() - t0
        code = p.returncode
        nomatch = code == 1 and not status and _search_last(command)
        if nomatch:
            status = "no match - the search found nothing; that's an answer, not an error"
        color = ui.OK if (code == 0 and not status) or nomatch else ui.RED
        ui.out("    " + color + "└ %s · %s · %d lines" % (status or "exit %s" % code, ui.fmt_time(el) if el >= 1 else "%.1fs" % el,
                                                         len(chunks)) + ui.R)
        note = ""
        if stopped_by_user:
            # Ctrl+C on a command stops just that command; the user decides whether Lain carries on
            ui.flush_input()
            try:
                a = input("    " + ui.WARN + "command stopped." + ui.R +
                          " [Enter] let Lain carry on  ·  b = emergency brake  ·  or type a hint > ").strip()
            except (EOFError, KeyboardInterrupt):
                ui.out()
                a = "b"
            if a.lower() in ("b", "brake", "stop", "s"):
                self.halt = True
            else:
                note = ("\nThe user stopped this command because it was taking too long or looked stuck. Don't run "
                        "it again as it was; if you need something like it, make sure it finishes on its own "
                        "(time limits, non-interactive flags).")
                if a:
                    note += " The user says: " + a
        elif status.startswith("stopped after"):
            note = ("\nIt hit the time limit. If it can legitimately take longer (install, build, download), run it "
                    "again with a bigger timeout; if it was waiting on something (network, input), fix that instead.")
        if code not in (0, None) and not nomatch and "&&" in command:
            note += ("\nNote: this command line uses &&, so every command after the one that failed did NOT run - "
                     "their results are missing, not empty. Run independent checks separately (or join them with ;).")
        if jr:
            note += self._journal_command(jr, command, plan, code)
        res = "exit code: %s%s\n" % (code, (" (" + status + ")") if status else "")
        return (res + clip("\n".join(chunks)) if chunks else res + "(no output)") + note

    def _journal_command(self, jr, command, plan, code):
        """Record a finished command: keep only file backups of files that really changed, then check them."""
        import filecmp
        files, undo, notes = plan
        kept, note = [], ""
        for f in files:
            p = f["path"]
            if not f.get("existed"):
                if os.path.lexists(p):
                    kept.append(f)
                continue
            b = f.get("backup")
            try:
                same = b and os.path.isfile(b) and os.path.isfile(p) and filecmp.cmp(b, p, shallow=False)
            except OSError:
                same = False
            if same:
                try:
                    os.remove(b)
                    jr.used -= f.get("bytes", 0)
                except OSError:
                    pass
                continue
            kept.append(f)
        jr.add_command(command, kept, undo, notes, code)
        for f in kept[:3]:
            if os.path.isfile(f["path"]):
                note += self._check(f["path"])
        return note

    def t_read_file(self, path, offset=1, limit=400):
        p = self.path(path)
        if os.path.isdir(p):
            return "Error: %s is a directory (use list_dir)" % p
        with open(p, "rb") as f:
            raw = f.read(5_000_000)
        if b"\0" in raw[:8000]:
            return "%s is a binary file (%s)" % (p, ui.human(os.path.getsize(p)))
        lines = raw.decode("utf-8", "replace").splitlines()
        offset = max(1, int(offset or 1))
        limit = max(1, min(int(limit or 400), 2000))
        sel = lines[offset - 1: offset - 1 + limit]
        if not sel:
            return "%s has %d lines; offset %d is past the end" % (p, len(lines), offset)
        ui.out("    " + ui.DIM + "└ lines %d-%d of %d" % (offset, offset + len(sel) - 1, len(lines)) + ui.R)
        body = "\n".join("%6d  %s" % (i, l) for i, l in enumerate(sel, offset))
        more = "\n[file has %d lines; continue with offset=%d]" % (len(lines), offset + len(sel)) \
            if offset - 1 + len(sel) < len(lines) else ""
        return clip(body) + more

    def t_write_file(self, path, content):
        p = self.path(path)
        locked = self._self_locked(p) or self._escalated(p)
        if locked:
            return locked
        old = None
        if os.path.exists(p):
            try:
                old = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                pass
        if old is not None:
            ui.out("    " + ui.DIM + "overwrite existing file:" + ui.R)
            self._show_diff(old, content, p)
        else:
            ui.out("    " + ui.DIM + "new file, %d lines, %s:" % (content.count("\n") + 1, ui.human(len(content.encode()))) + ui.R)
            for l in content.splitlines()[:12]:
                ui.out("    " + ui.OK + "+ " + l[: ui.cols() - 8] + ui.R)
            if content.count("\n") > 12:
                ui.out("    " + ui.DIM + "  ..." + ui.R)
        broken = self._would_break(p, old, content)
        if broken:
            return broken
        ok, why = self._approve("write", self._touches_self(path=p), _file_risk(p, content))
        if not ok:
            return "The user declined this write." + (" They said: " + why if why else "")
        entry = self.journal.file_entry(p, "write") if self.journal else None
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        if entry:
            self.journal.add(entry)
        ui.out("    " + ui.OK + "└ wrote " + p + ui.R)
        return "Wrote %d bytes to %s" % (len(content.encode()), p) + self._check(p, content)

    def t_generate_images(self, images, model=""):
        if not self.image_gen:
            return "Error: image generation isn't available in this mode."
        if not isinstance(images, list) or not images:
            return "Error: images must be a non-empty list of {path, prompt}."
        if len(images) > 60:
            return "Error: at most 60 pictures per call - split the rest into a second call."
        items = []
        for n, it in enumerate(images, 1):
            if not isinstance(it, dict) or not str(it.get("prompt", "")).strip() or not it.get("path"):
                return "Error: picture %d needs a path and a prompt." % n
            p = self.path(str(it["path"]))
            if not p.lower().endswith(".png"):
                p += ".png"
            locked = self._self_locked(p) or self._escalated(p)
            if locked:
                return locked
            items.append(dict(it, path=p))
        dupes = sorted({i["path"] for i in items if sum(1 for j in items if j["path"] == i["path"]) > 1})
        if dupes:
            return "Error: several pictures would be saved to the same file: %s" % ", ".join(dupes[:5])
        ui.out("    " + ui.DIM + "%d picture%s with Lain's image model - the chat pauses while it draws:" % (
            len(items), "" if len(items) == 1 else "s") + ui.R)
        for it in items[:8]:
            ui.out("    " + ui.OK + "+ " + ui.R + it["path"] + ui.DIM + "  " + str(it["prompt"])[:max(20, ui.cols() - len(it["path"]) - 12)] + ui.R)
        if len(items) > 8:
            ui.out("    " + ui.DIM + "  ... and %d more" % (len(items) - 8) + ui.R)
        over = [i["path"] for i in items if os.path.exists(i["path"])]
        if over:
            ui.out("    " + ui.WARN + "replaces %d existing file%s (backed up for /undo)" % (len(over), "" if len(over) == 1 else "s") + ui.R)
        ok, why = self._approve("draw")
        if not ok:
            return "The user declined drawing these pictures." + (" They said: " + why if why else "")

        def save(path, data):
            entry = self.journal.file_entry(path, "write") if self.journal else None
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
            if entry:
                self.journal.add(entry)
        return self.image_gen(items, str(model or ""), save)

    def t_edit_file(self, path, old_text, new_text, replace_all=False):
        p = self.path(path)
        locked = self._self_locked(p) or self._escalated(p)
        if locked:
            return locked
        text = open(p, encoding="utf-8", errors="replace").read()
        found, n = _locate(text, old_text)
        if n == 0:
            return "Error: old_text not found in %s.%s" % (p, _closest(text, old_text, p))
        old_text = found
        if n > 1 and not replace_all:
            return "Error: old_text appears %d times in %s. Add surrounding lines to make it unique, or set replace_all." % (n, p)
        new = text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)
        broken = self._would_break(p, text, new)
        if broken:
            return broken
        a, r = self._show_diff(text, new, p)
        ok, why = self._approve("edit", self._touches_self(path=p), _file_risk(p, new_text))
        if not ok:
            return "The user declined this edit." + (" They said: " + why if why else "")
        entry = self.journal.file_entry(p, "edit") if self.journal else None
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        if entry:
            self.journal.add(entry)
        ui.out("    " + ui.OK + "└ edited %s (+%d -%d)" % (p, a, r) + ui.R)
        return "Edited %s (%d replacement%s)" % (p, n if replace_all else 1,
                                                "s" if replace_all and n > 1 else "") + self._check(p, new)

    def _escalated(self, p):
        """A plain request tried to write a file: turn it into a change task first (plan -> user approves)."""
        if self.escalate and not (self.flow and self.flow.active()) and not (
                self.notes_file and os.path.dirname(p) == os.path.dirname(self.notes_file)):
            return self.escalate("write %s" % p) or ""
        return ""

    def _would_break(self, p, old, new):
        """Guardrail: refuse a change that turns a valid file (or a new one) into an invalid one."""
        try:
            ok_new, msg = checks.check_text(p, new)
        except Exception:
            return ""
        if ok_new is not False:
            return ""
        if old is not None:
            try:
                if checks.check_text(p, old)[0] is False:
                    return ""                      # it was already broken: let Lain repair it step by step
            except Exception:
                pass
        ui.out("    " + ui.RED + "✗ rejected - this would break the file: " + msg.split("\n")[0] + ui.R)
        return ("Rejected: this change would leave %s invalid (%s). The file was NOT changed. Fix the content and "
                "try again." % (p, msg))

    def _check(self, p, text=None):
        """Automatic syntax/config check after a change (the app's, not the model's)."""
        note = checks.check_note(p, text)
        head, _, lint = note.partition("\n[auto-lint")
        if head.strip():
            ok = "FAILED" not in head
            ui.out("    " + (ui.OK + "✓ " if ok else ui.RED + "✗ ") + head.strip().split("\n")[0].strip("[]") + ui.R)
        if lint:
            n = len(lint.strip().splitlines()) - 1
            ui.out("    " + ui.WARN + "! lint: %d possible bug%s" % (n, "s" if n != 1 else "") + ui.R)
        return note

    def t_multi_edit(self, path, edits):
        p = self.path(path)
        locked = self._self_locked(p) or self._escalated(p)
        if locked:
            return locked
        if not isinstance(edits, list) or not edits:
            return "Error: edits must be a non-empty list of {old_text, new_text}."
        text = open(p, encoding="utf-8", errors="replace").read()
        new = text
        for i, e in enumerate(edits, 1):
            if not isinstance(e, dict) or "old_text" not in e or "new_text" not in e:
                return "Error: edit %d needs old_text and new_text." % i
            old, n = _locate(new, e["old_text"])
            if n == 0:
                return ("Error: edit %d: old_text not found (after applying the edits before it). Nothing was changed.%s"
                        % (i, _closest(new, e["old_text"], p)))
            if n > 1 and not e.get("replace_all"):
                return "Error: edit %d: old_text appears %d times - add context or set replace_all. Nothing was changed." % (i, n)
            new = new.replace(old, e["new_text"]) if e.get("replace_all") else new.replace(old, e["new_text"], 1)
        broken = self._would_break(p, text, new)
        if broken:
            return broken
        a, r = self._show_diff(text, new, p)
        ok, why = self._approve("edit", self._touches_self(path=p), _file_risk(p, "\n".join(e["new_text"] for e in edits)))
        if not ok:
            return "The user declined these edits." + (" They said: " + why if why else "")
        entry = self.journal.file_entry(p, "edit") if self.journal else None
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(new)
        if entry:
            self.journal.add(entry)
        ui.out("    " + ui.OK + "└ edited %s (%d edits, +%d -%d)" % (p, len(edits), a, r) + ui.R)
        return "Edited %s (%d edits applied)" % (p, len(edits)) + self._check(p, new)

    def t_list_dir(self, path=".", depth=1):
        root = self.path(path)
        if not os.path.exists(root):
            return missing_path(root)
        if not os.path.isdir(root):
            return "Error: %s is a file, not a folder - use read_file." % root
        depth = max(1, min(int(depth or 1), 3))
        out, count = [], 0
        for dp, dns, fns in os.walk(root):
            lvl = dp[len(root):].count(os.sep)
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS) if lvl + 1 < depth else []
            ind = "  " * lvl
            if lvl:
                out.append(ind[:-2] + os.path.basename(dp) + "/")
            for d in (dns if lvl + 1 >= depth else []):
                out.append(ind + d + "/")
            for fn in sorted(fns):
                try:
                    sz = ui.human(os.path.getsize(os.path.join(dp, fn)))
                except OSError:
                    sz = "?"
                out.append("%s%s  (%s)" % (ind, fn, sz))
                count += 1
            if count > 400:
                out.append("... (truncated)")
                break
        if depth == 1:
            out = sorted([d + "/" for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]) + \
                [l for l in out if not l.endswith("/")]
        ui.out("    " + ui.DIM + "└ %d entries" % len(out) + ui.R)
        if not out:
            return root + "\n(empty folder - it exists, but has nothing in it)"
        return root + "\n" + clip("\n".join(out))

    def t_search_files(self, pattern, path=".", glob=None, max_results=100):
        rx = re.compile(pattern)
        root = self.path(path)
        if not os.path.exists(root):
            return missing_path(root)
        max_results = max(1, min(int(max_results or 100), 500))
        hits, scanned = [], 0
        targets = [(os.path.dirname(root), [], [os.path.basename(root)])] if os.path.isfile(root) else os.walk(root)
        for dp, dns, fns in targets:
            dns[:] = [d for d in dns if d not in SKIP_DIRS]
            for fn in fns:
                if glob and not fnmatch.fnmatch(fn, glob):
                    continue
                fp = os.path.join(dp, fn)
                try:
                    if os.path.getsize(fp) > 3_000_000:
                        continue
                    with open(fp, "rb") as f:
                        data = f.read()
                except OSError:
                    continue
                if b"\0" in data[:4000]:
                    continue
                scanned += 1
                for i, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append("%s:%d: %s" % (os.path.relpath(fp, root if os.path.isdir(root) else dp), i, line.strip()[:200]))
                        if len(hits) >= max_results:
                            break
                if len(hits) >= max_results:
                    break
            if len(hits) >= max_results:
                break
        ui.out("    " + ui.DIM + "└ %d matches in %d files scanned" % (len(hits), scanned) + ui.R)
        if hits:
            return clip("\n".join(hits))
        hint = (" No file in %s matched the name filter %r - search the parent folder or drop the filter." % (root, glob)
                if scanned == 0 and glob else
                " The pattern is a case-sensitive regex: try (?i) for any case, a shorter word, or a wider path/filter.")
        return "No matches (%d files scanned)." % scanned + hint

    def t_deep_read(self, question, path="", command="", glob="", max_parts=24):
        if not self.deep_reader:
            return "Error: deep_read isn't available right now."
        if bool(path) == bool(command):
            return "Error: give either path or command."
        try:
            max_parts = max(1, min(int(max_parts or 24), 80))
        except (TypeError, ValueError):
            max_parts = 24
        if command:
            if CHANGES.search(command) or kills_engine(command, self.engine_pid):
                return "Not run: deep_read only takes read-only commands. Use run_command for anything that changes things."
            ok, why = self._approve("read the output of", self._touches_self(command=command), risk_of(command, writes=False))
            if not ok:
                return "The user declined to run this command." + (" They said: " + why if why else "")
            try:
                with ui.Spinner("running the command"):
                    r = subprocess.run(command, shell=True, cwd=self.cwd, capture_output=True, timeout=600,
                                       stdin=subprocess.DEVNULL, **({"executable": "/bin/bash"} if not IS_WIN else {}))
            except subprocess.TimeoutExpired:
                return "Error: the command took over 10 minutes. Narrow it (a time range, a unit, head)."
            text = (r.stdout + (b"\n" + r.stderr if r.stderr.strip() else b"")).decode("utf-8", "replace")
            items = [("out", text)]
        else:
            root = self.path(path)
            if not os.path.exists(root):
                return "Error: %s doesn't exist." % root
            items = deepread.gather_paths(root, glob or "")
        lines = deepread.number(items)
        unread = [l for l, t in items if t is None]
        res = self.deep_reader(question, lines, max_parts)
        if unread:
            res += "\n(%d files not read - over the size budget: %s%s)" % (
                len(unread), ", ".join(unread[:8]), "..." if len(unread) > 8 else "")
        return res

    def t_code_search(self, pattern, lang, path=".", max_results=60):
        exe = codetools.find("ast-grep")
        if not exe:
            return "Error: code_search isn't installed (menu u installs the code tools). Use search_files."
        root = self.path(path)
        max_results = max(1, min(int(max_results or 60), 300))
        try:
            r = subprocess.run([exe, "run", "--pattern", pattern, "--lang", lang, "--json=stream", root],
                               capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return "Error: the search took over 2 minutes - narrow the path."
        err = r.stderr.decode("utf-8", "replace").strip()
        hits, n = [], 0
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            try:
                m = json.loads(line)
            except ValueError:
                continue
            n += 1
            if len(hits) < max_results:
                f = os.path.relpath(m.get("file", ""), root if os.path.isdir(root) else os.path.dirname(root))
                st = m.get("range", {}).get("start", {})
                text = " ".join((m.get("text") or "").split())
                hits.append("%s:%d: %s" % (f, st.get("line", 0) + 1, text[:240]))
        ui.out("    " + ui.DIM + "└ %d matches" % n + ui.R)
        if hits:
            return "\n".join(hits) + ("\n... %d more (narrow the path or pattern)" % (n - len(hits)) if n > len(hits) else "")
        if r.returncode not in (0, 1) or err:
            return "Error: %s" % (err[:600] or "ast-grep exit code %d" % r.returncode)
        return ("No matches. The pattern must be valid %s code (an expression or statement), with $X for one node and "
                "$$$ for many - e.g. call patterns need the parentheses: 'foo($$$)'." % lang)

    def t_system_info(self):
        h = self.hw
        lines = [
            "OS: %s (%s)" % (h["os"], platform.machine()),
            "Host: %s   User: %s" % (socket.gethostname(), getpass.getuser()),
            "CPU: %s (%d threads)" % (h["cpu"], h["threads"]),
            "RAM: %.0f GB" % h["ram"],
            "GPU: %s%s" % (h["gpu_name"], " (%.0f GB VRAM)" % h["vram_total"] if h["vram_total"] else ""),
            "Shell for run_command: %s" % self.shell,
            "Working directory: %s" % self.cwd,
            "Encrypted vault files folder: %s" % self.files_dir,
        ]
        for label, p in (("home", os.path.expanduser("~")), ("working dir", self.cwd)):
            try:
                du = shutil.disk_usage(p)
                lines.append("Disk (%s): %s free of %s" % (label, ui.human(du.free), ui.human(du.total)))
            except OSError:
                pass
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return "\n".join(lines)

    def t_service_health(self, name=""):
        name = str(name or "").strip()
        with ui.Spinner("checking services and this boot's logs"):
            text = self._health_win(name) if IS_WIN else self._health_linux(name)
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return text

    def _health_linux(self, name):
        if not shutil.which("systemctl"):
            return "This system has no systemctl (not systemd) - check its init system's own tools instead."
        rx = re.compile(re.escape(name), re.I) if name else None
        out = []
        props = ("Id,Description,ActiveState,SubState,Type,Result,WantedBy,ExecMainStartTimestampMonotonic,FragmentPath,"
                 "ConditionResult,ConditionTimestampMonotonic")
        for scope, flag in (("user services (systemctl --user, start at login)", ["--user"]),
                            ("system services (systemctl, start at boot)", ["--system"])):
            sc = ["systemctl"] + flag + ["--no-pager"]
            out.append("== %s ==" % scope)
            failed = [l.split()[0] for l in _capture(sc + ["--failed", "--no-legend", "--plain"]).splitlines() if l.split()]
            out.append("failed: " + (", ".join(failed) if failed else "none"))
            enabled = [l.split()[0] for l in _capture(sc + ["list-unit-files", "--state=enabled", "--type=service",
                                                            "--no-legend"]).splitlines() if l.split()]
            enabled = [u for u in enabled if not u.endswith("@.service")]
            down, exited = [], []
            for block in _capture(sc + ["show", "-p", props, "--"] + enabled).split("\n\n") if enabled else []:
                d = dict(l.split("=", 1) for l in block.splitlines() if "=" in l)
                if not d.get("Id") or d.get("ActiveState") in ("active", "activating", "reloading"):
                    continue
                if not set(d.get("WantedBy", "").split()) & _BOOT_TARGETS:
                    continue                    # started on demand (socket, D-Bus, timer...), not at boot/login
                ran = d.get("ExecMainStartTimestampMonotonic", "0") not in ("", "0")
                if d.get("Type") == "oneshot" and d.get("Result") == "success" and ran:
                    continue                    # a one-time job that ran fine
                if d.get("ConditionResult") == "no" and d.get("ConditionTimestampMonotonic", "0") not in ("", "0"):
                    continue                    # skipped on purpose: its start condition isn't met on this machine
                if ran and d.get("Result") == "success":
                    exited.append(d["Id"])      # ran and exited cleanly (often by design)
                    continue
                down.append("  %s - %s (%s/%s, result %s) - %s  [%s]" % (
                    d["Id"], "NEVER STARTED this boot" if not ran else "started, then stopped",
                    d.get("ActiveState"), d.get("SubState"), d.get("Result"), d.get("Description", ""),
                    d.get("FragmentPath", "")))
            out.append("enabled to start at boot/login but NOT running:" + ("\n" + "\n".join(down) if down else " none"))
            if exited:
                out.append("ran this boot and exited normally (usually fine): " + ", ".join(exited))
            jr = ["journalctl"] + flag + ["-b", "--no-pager", "-o", "cat"]
            warn = _capture(jr + ["-p", "warning", "-t", "systemd"]).splitlines()
            warn = [l for l in warn if not l.startswith("-- ")]
            out.append("this boot's warnings from the service manager:" +
                       ("\n  " + "\n  ".join(_count_lines(warn, 30)) if warn else " none"))
            if rx:
                units = set()
                for args in (["list-units", "--all", "--no-legend", "--plain"], ["list-unit-files", "--no-legend"]):
                    for l in _capture(sc + args).splitlines():
                        if l.split() and rx.search(l.split()[0]):
                            units.add(l.split()[0])
                units = sorted(u for u in units if not u.endswith(".mount"))[:8]
                for u in units:
                    out.append("-- %s --" % u)
                    st = _capture(sc + ["status", "-n", "0", "--", u]).strip()
                    out.append(st[:1500] or "(no status)")
                    out.append("unit file: " + (_capture(sc + ["show", "-p", "FragmentPath,UnitFileState,WantedBy,After,"
                                                                "Before,Requires", "--", u]).replace("\n", "; ").strip()))
                    logs = _capture(jr + ["-n", "15", "-u", u]).splitlines()
                    out.append("recent log lines:" + ("\n  " + "\n  ".join(_count_lines(logs, 15)) if logs else " none"))
                lines = [l for l in _capture(jr + ["-p", "info"]).splitlines() if rx.search(l)]
                out.append("this boot's log lines mentioning %r:" % name +
                           ("\n  " + "\n  ".join(_count_lines(lines[-60:], 30)) if lines else " none"))
            out.append("")
        if not name:
            out.append("(Tip: call again with name=... to see full status, unit files and logs of the services involved.)")
        return "\n".join(out)

    def _health_win(self, name):
        flt = name.replace("'", "''")
        ps = r"""
$ErrorActionPreference = 'SilentlyContinue'
$boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
'== services set to start automatically but NOT running (delayed/trigger-start ones are often normal) =='
Get-CimInstance Win32_Service | Where-Object { $_.StartMode -eq 'Auto' -and $_.State -ne 'Running' } |
  ForEach-Object { '  {0} - {1} ({2}, last exit code {3})' -f $_.Name, $_.DisplayName, $_.State, $_.ExitCode }
'== your own scheduled tasks whose last run failed =='
Get-ScheduledTask | Where-Object { $_.TaskPath -notlike '\Microsoft\*' -and $_.State -ne 'Disabled' } | ForEach-Object {
  $i = $_ | Get-ScheduledTaskInfo
  if ($i.LastTaskResult -ne 0 -and $i.LastTaskResult -ne 267011) { '  {0}{1} - last result 0x{2:X} at {3}' -f $_.TaskPath, $_.TaskName, $i.LastTaskResult, $i.LastRunTime } }
'== errors since this boot (System + Application, newest first) =='
Get-WinEvent -FilterHashtable @{LogName='System','Application'; Level=1,2; StartTime=$boot} -MaxEvents 300 |
  Group-Object ProviderName, Id | Select-Object -First 25 | ForEach-Object {
    $e = $_.Group[0]; $m = ($e.Message -split "`n")[0]; if ($m.Length -gt 200) { $m = $m.Substring(0,200) }
    '  {0}x {1} {2}: {3}' -f $_.Count, $e.ProviderName, $e.Id, $m.Trim() }
$f = '__NAME__'
if ($f) {
  "== everything matching '$f' =="
  Get-Service "*$f*" | ForEach-Object { $c = Get-CimInstance Win32_Service -Filter "Name='$($_.Name)'"
    '  service {0} - {1}: {2}, start {3}, runs {4}' -f $_.Name, $_.DisplayName, $_.Status, $c.StartMode, $c.PathName }
  Get-ScheduledTask | Where-Object { $_.TaskName -like "*$f*" } | ForEach-Object { $i = $_ | Get-ScheduledTaskInfo
    '  task {0}{1}: {2}, last result 0x{3:X} at {4}' -f $_.TaskPath, $_.TaskName, $_.State, $i.LastTaskResult, $i.LastRunTime }
  Get-CimInstance Win32_StartupCommand | Where-Object { $_.Name -like "*$f*" -or $_.Command -like "*$f*" } |
    ForEach-Object { '  startup entry {0}: {1} ({2})' -f $_.Name, $_.Command, $_.Location }
  Get-Process | Where-Object { $_.Name -like "*$f*" } | ForEach-Object { '  running process {0} (pid {1}) {2}' -f $_.Name, $_.Id, $_.Path }
  Get-WinEvent -FilterHashtable @{LogName='System','Application'; StartTime=$boot} -MaxEvents 3000 |
    Where-Object { $_.Message -like "*$f*" -or $_.ProviderName -like "*$f*" } | Select-Object -First 20 | ForEach-Object {
      $m = ($_.Message -split "`n")[0]; if ($m.Length -gt 200) { $m = $m.Substring(0,200) }
      '  log {0:HH:mm:ss} {1} {2}: {3}' -f $_.TimeCreated, $_.LevelDisplayName, $_.ProviderName, $m.Trim() }
}
""".replace("__NAME__", flt)
        return _capture(["powershell.exe", "-NoProfile", "-Command",
                         "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + ps], timeout=90).strip() \
            or "Couldn't read services/event logs (PowerShell gave no output)."

    # ------------------------------------------------------------------ security review
    _VERDICT = {"do": ("DO", "OK"), "optional": ("MAYBE", "WARN"), "skip": ("SKIP", "DIM")}

    def t_report_findings(self, title, items, context="", ran="", summary=""):
        if not isinstance(items, list) or not items:
            return "Error: items must be a non-empty list of findings."
        w = ui.cols()
        wrap = lambda text, ind: textwrap.wrap(str(text), max(30, w - len(ind) - 2), initial_indent=ind,
                                               subsequent_indent=ind) or [ind]
        ui.out()
        ui.out("  " + ui.ART + "── " + str(title) + " ──" + ui.R)
        for label, val in (("machine", context), ("ran", ran)):
            if str(val or "").strip():
                for l in wrap("%s: %s" % (label, val), "  "):
                    ui.out(ui.DIM + l + ui.R)
        self.report = []
        groups = {"do": [], "optional": [], "skip": []}
        for n, it in enumerate(items, 1):
            if not isinstance(it, dict):
                it = {"finding": str(it)}
            v = it.get("verdict") if it.get("verdict") in self._VERDICT else "optional"
            tag, col = self._VERDICT[v]
            col = getattr(ui, col)
            risk = it.get("fix_risk") if it.get("fix_risk") in ("none", "low", "medium", "high") else "?"
            rcol = ui.RED if risk == "high" else ui.WARN if risk == "medium" else ui.DIM
            ui.out()
            ui.out("  %s%2d  %-5s%s  %s" % (col, n, tag, ui.R, str(it.get("finding", "?"))[: w - 14]))
            for l in wrap("here: " + str(it.get("here", "")), "           "):
                ui.out(ui.DIM + l + ui.R)
            for l in wrap("fix:  " + str(it.get("fix", "")), "           "):
                ui.out(ui.DIM + l + ui.R)
            why = str(it.get("risk_why") or "").strip()
            for l in wrap("risk of the fix: %s%s" % (risk, " - " + why if why else ""), "           "):
                ui.out(rcol + l + ui.R)
            self.report.append({"n": n, "finding": str(it.get("finding", "?"))[:120], "verdict": v, "risk": risk})
            groups[v].append(str(n))
        ui.out()
        rec = "; ".join("%s: %s" % (k, ", ".join(groups[k])) for k in ("do", "optional", "skip") if groups[k])
        ui.out("  " + ui.ART + "recommended  " + ui.R + rec)
        if str(summary or "").strip():
            for l in wrap(summary, "  "):
                ui.out(l)
        ui.out("  " + ui.DIM + "answer with the numbers to fix, e.g. 'do %s' - nothing has been changed" %
               ",".join(groups["do"] or ["1"]) + ui.R)
        return ("[report] Shown to the user as one numbered list:\n" +
                "\n".join("%d. %s (verdict %s, fix risk %s)" % (r["n"], r["finding"], r["verdict"], r["risk"])
                          for r in self.report) +
                "\nThe table is already on screen - don't repeat it. At most add one or two sentences, then stop and "
                "wait: change nothing until the user picks numbers.")

    def t_security_overview(self):
        with ui.Spinner("looking at what this machine is and what it exposes"):
            text = self._security_win() if IS_WIN else self._security_linux()
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return text

    def _security_linux(self):
        pv, out = self.priv, []
        add = out.append
        if pv["root"]:
            add("Lain runs as: ROOT%s - every command has full control, no password prompt in between." %
                (" (sudo, real user %s, home %s)" % (pv["user"], pv["home"]) if pv["sudo"] else ""))
        else:
            add("Lain runs as: %s (normal user; commands that need root prompt for the sudo password)" % pv["user"])
        # --- what kind of machine
        users = []
        try:
            for l in open("/etc/passwd", encoding="utf-8", errors="replace"):
                f = l.rstrip("\n").split(":")
                if len(f) >= 7 and f[2].isdigit() and 1000 <= int(f[2]) < 60000 and not f[6].endswith(("nologin", "false")):
                    users.append(f[0])
        except OSError:
            pass
        gui = _capture(["systemctl", "get-default"]).strip() == "graphical.target" or \
            _capture(["systemctl", "is-active", "display-manager"]).strip() == "active"
        laptop = bool([b for b in os.listdir("/sys/class/power_supply") if b.startswith("BAT")]) \
            if os.path.isdir("/sys/class/power_supply") else False
        add("Machine: %s%s; people with a login: %d (%s)" % ("desktop with a graphical login" if gui else "no graphical login (server-like)",
                                                             ", laptop (battery)" if laptop else "", len(users), ", ".join(users) or "?"))
        admins = set()
        for g in ("sudo", "wheel", "admin"):
            f = _capture(["getent", "group", g]).strip().split(":")
            if len(f) >= 4 and f[3]:
                admins.update(f[3].split(","))
        add("Admin (sudo) accounts: %s" % (", ".join(sorted(admins)) or "none found"))
        # --- network exposure
        add("")
        add("Listening on the network (address -> who can reach it):")
        rows, unknown = [], 0
        for l in _capture(["ss", "-H", "-tulpn"]).splitlines():
            f = l.split()
            if len(f) < 5:
                continue
            proto, local = f[0], f[4]
            host, _, port = local.rpartition(":")
            host = host.strip("[]").split("%")[0]
            if host.startswith("127.") or host in ("::1", "localhost"):
                continue                                     # this PC only - not exposed
            m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', l)
            who = "%s (pid %s)" % (m.group(1), m.group(2)) if m else "?"
            if m:
                try:
                    args = open("/proc/%s/cmdline" % m.group(2), "rb").read().rstrip(b"\0").split(b"\0")
                    args = [x.decode("utf-8", "replace") for x in args]
                    env = open("/proc/%s/environ" % m.group(2), "rb").read().split(b"\0")
                    app = next((e[9:].decode("utf-8", "replace") for e in env if e.startswith(b"APPIMAGE=")), "")
                    shown = " ".join([app or args[0]] + args[1:])
                    if shown and shown != m.group(1):
                        who = "%s (pid %s: %s)" % (m.group(1), m.group(2), shown[:110])
                except (OSError, IndexError):
                    pass
            else:
                unknown += 1
            scope = "ALL networks this PC is on (LAN; internet only if the router forwards it)" \
                if host in ("0.0.0.0", "*", "::", "") else "network address %s" % host
            if proto == "udp" and port in ("5353", "68", "546", "5355", "1900"):
                scope += " - normal discovery/DHCP"
            elif proto == "udp" and port.isdigit() and int(port) >= 32768:
                continue                                     # a program's own reply socket (browser, games), not a service
            rows.append("  %s %s:%s  %s  <- %s" % (proto, host or "*", port, who, scope))
        out += rows or ["  nothing - no service accepts connections from other devices"]
        if unknown and not pv["root"]:
            add("  (? = owned by another user or the system: names need root - sudo ss -tulpn)")
        sshd = shutil.which("sshd") or os.path.exists("/usr/sbin/sshd")
        ssh_on = any(_capture(["systemctl", "is-active", u]).strip() == "active" for u in ("ssh", "sshd", "ssh.socket"))
        add("SSH server: %s" % ("RUNNING" if ssh_on else "installed but not running" if sshd else "not installed"))
        # --- firewall
        fw = []
        ufw = _capture(["ufw", "status"]) if pv["root"] else ""
        if ufw:
            fw.append("ufw: " + ufw.splitlines()[0].replace("Status: ", ""))
        elif shutil.which("ufw"):
            try:
                en = re.search(r"^ENABLED=(\w+)", open("/etc/ufw/ufw.conf").read(), re.M)
                pol = re.search(r'^DEFAULT_INPUT_POLICY="?(\w+)', open("/etc/default/ufw").read(), re.M) \
                    if os.path.exists("/etc/default/ufw") else None
                fw.append("ufw: %s (from ufw.conf)%s" % ("enabled" if en and en.group(1) == "yes" else "disabled",
                                                        ", incoming by default: %s" % pol.group(1) if pol else ""))
            except OSError:
                fw.append("ufw: installed, state unknown (needs root)")
        if _capture(["systemctl", "is-active", "firewalld"]).strip() == "active":
            fw.append("firewalld: active")
        if pv["root"] and shutil.which("nft"):
            n = len([l for l in _capture(["nft", "list", "ruleset"]).splitlines() if l.strip().startswith("chain ")])
            fw.append("nftables: %d chains loaded" % n)
        add("Firewall: " + ("; ".join(fw) if fw else "none found (no ufw/firewalld)"))
        if fw and rows:
            add("  (with a firewall on, 'listening' isn't the same as 'reachable': check its rules - sudo ufw status "
                "verbose - before calling a port exposed)")
        # --- disk, boot, updates
        src = _capture(["findmnt", "-no", "SOURCE", "/"]).strip()
        types = _capture(["lsblk", "-sno", "TYPE", src]).split() if src else []
        add("Disk encryption (system disk): %s" % ("yes (LUKS)" if "crypt" in types else "no" if types else "unknown"))
        sb = _capture(["mokutil", "--sb-state"]).strip().splitlines()
        add("Secure Boot: %s" % (sb[0] if sb else "unknown (mokutil not installed)"))
        auto = ""
        try:
            auto = open("/etc/apt/apt.conf.d/20auto-upgrades").read()
        except OSError:
            pass
        if os.path.exists("/etc/apt"):
            add("Automatic security updates (unattended-upgrades): %s" %
                ("on" if re.search(r'Unattended-Upgrade\s+"1"', auto) else "off or not configured"))
            up = [l for l in _capture(["apt", "list", "--upgradable"], timeout=30).splitlines() if "upgradable" in l]
            add("Updates waiting: %d package(s)%s" % (len(up), " - reboot required" if os.path.exists("/var/run/reboot-required") else ""))
        # --- security tools present
        have = [t for t in ("lynis", "rkhunter", "chkrootkit", "clamscan", "aide", "fail2ban-client", "nmap", "grype",
                            "syft", "trivy", "auditctl", "apparmor_status") if shutil.which(t)]
        add("Security tools installed: %s" % (", ".join(have) or "none"))
        add("")
        add("Judge every finding against this: checklist scanners (Lynis, CIS) assume a multi-user internet server. "
            "On a single-user desktop, things only matter if they're reachable (see the listening list) or protect "
            "against a real threat here; a 'fix' that can break drivers, builds or logins usually isn't worth it.")
        return "\n".join(out)

    def _security_win(self):
        ps = r"""
$ErrorActionPreference = 'SilentlyContinue'
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
"Lain runs as: $env:USERNAME" + $(if ($admin) { ' (ADMINISTRATOR - commands can change anything)' } else { ' (normal user; some checks below need admin)' })
$os = Get-CimInstance Win32_OperatingSystem
$bat = @(Get-CimInstance Win32_Battery).Count
"Machine: {0} {1}{2}" -f $os.Caption, $os.Version, $(if ($bat) { ', laptop (battery)' } else { '' })
"Local accounts (enabled): " + ((Get-LocalUser | Where-Object Enabled | ForEach-Object Name) -join ', ')
"Administrators group: " + ((Get-LocalGroupMember -SID S-1-5-32-544 | ForEach-Object Name) -join ', ')
''
'Listening on the network (not just this PC):'
Get-NetTCPConnection -State Listen | Where-Object { $_.LocalAddress -notmatch '^(127\.|::1$)' } |
  Sort-Object LocalPort -Unique | ForEach-Object { $p = Get-Process -Id $_.OwningProcess
    '  tcp {0}:{1}  {2} (pid {3})' -f $_.LocalAddress, $_.LocalPort, $p.ProcessName, $_.OwningProcess }
$rdp = (Get-ItemProperty 'HKLM:\System\CurrentControlSet\Control\Terminal Server').fDenyTSConnections
'Remote Desktop: ' + $(if ($rdp -eq 0) { 'ENABLED' } else { 'off' })
$smb = Get-SmbServerConfiguration
'SMB file sharing: SMB1 ' + $(if ($smb.EnableSMB1Protocol) { 'ON (old, insecure)' } else { 'off' }) + '; shares: ' + ((Get-SmbShare | ForEach-Object Name) -join ', ')
$rt = Get-Process | Where-Object { $_.ProcessName -match 'TeamViewer|AnyDesk|RustDesk|vnc|Parsec|Splashtop' } | ForEach-Object ProcessName | Sort-Object -Unique
'Remote-access tools running: ' + $(if ($rt) { $rt -join ', ' } else { 'none' })
'Firewall: ' + ((Get-NetFirewallProfile | ForEach-Object { '{0} {1} (inbound {2})' -f $_.Name, $(if ($_.Enabled) { 'on' } else { 'OFF' }), $_.DefaultInboundAction }) -join '; ')
$av = Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct | ForEach-Object displayName
'Antivirus registered: ' + ($av -join ', ')
$mp = Get-MpComputerStatus
if ($mp) { 'Defender: real-time {0}, signatures from {1:yyyy-MM-dd}' -f $(if ($mp.RealTimeProtectionEnabled) { 'on' } else { 'OFF' }), $mp.AntivirusSignatureLastUpdated }
$bl = Get-BitLockerVolume -MountPoint $env:SystemDrive
'Disk encryption (BitLocker on system drive): ' + $(if ($bl) { $bl.ProtectionStatus } else { 'unknown (needs admin)' })
$sb = Confirm-SecureBootUEFI
'Secure Boot: ' + $(if ($sb -eq $true) { 'on' } elseif ($sb -eq $false) { 'off' } else { 'unknown (needs admin)' })
$u = Get-HotFix | Sort-Object InstalledOn -Descending | Select-Object -First 1
'Last Windows update installed: {0:yyyy-MM-dd} ({1})' -f $u.InstalledOn, $u.HotFixID
''
"Judge every finding against this: checklists assume a managed corporate PC or server. On a personal PC, things matter if they are reachable from the network or protect against a real threat here."
"""
        return _capture(["powershell.exe", "-NoProfile", "-Command",
                         "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + ps], timeout=90).strip() \
            or "Couldn't read the security overview (PowerShell gave no output)."

    # ------------------------------------------------------------------ 1.4 tools
    def t_find_files(self, pattern, path=".", kind="file", max_depth=6, newer_than_days=None):
        r = devtools.find_files(self.path(path), pattern, max(1, min(int(max_depth or 6), 12)), kind or "file",
                                newer_than_days=newer_than_days)
        ui.out("    " + ui.DIM + "└ %d found" % max(0, r.count("\n") - (1 if r.startswith("No ") else 0)) + ui.R)
        return r

    def t_outline(self, path):
        r = devtools.outline(self.path(path))
        ui.out("    " + ui.DIM + "└ %d entries" % max(0, r.count("\n")) + ui.R)
        return r

    def t_document_info(self, path, compare="", preview=False):
        with ui.Spinner("measuring the document"):
            r = documents.describe(self.path(path), self.path(compare) if compare else "")
        ui.out("    " + ui.DIM + "└ %s" % ("compared" if compare else "measured") + ui.R)
        if preview and self.vision and self.scratch and not r.startswith("Error"):
            shots = []
            for doc in [path] + ([compare] if compare else []):
                shots += documents.render(self.path(doc), os.path.join(self.scratch, "doc-preview"), pages=1)
            for p in shots[:2]:
                r += "\n\n" + self.t_view_image(p)
        elif preview:
            r += "\n\n(no page preview: this model has no vision add-on - rely on the measurements above)"
        return r

    def t_git(self, action="status", target="", path=None):
        r = devtools.git_info(self.path(path) if path else self.cwd, action, target)
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return r

    def t_run_tests(self, path=None, command=None):
        where = self.path(path) if path else self.cwd
        if command:
            cmd, why, root = command, "given", where
        else:
            cmd, why, root = devtools.detect_tests(where)
            if not cmd:
                return "Not run: " + why
        ui.out("    " + ui.DIM + "test command (%s): %s" % (why, cmd) + ui.R)
        res = self.t_run_command(cmd, cwd=root, timeout=900)
        return res + "\n[tests: %s]" % ("PASSED" if res.startswith("exit code: 0") else "FAILED or didn't run - read the output above")

    def t_docs(self, query="", find="", source="auto", open=None, book=""):
        if not self.docs:
            return "Error: docs aren't available in this session."
        with ui.Spinner("looking it up in the offline docs"):
            r = self.docs.lookup(query, source or "auto", find, open or "", book)
        ui.out("    " + ui.DIM + "└ %s" % ui.human(len(r)) + ui.R)
        return r

    def t_package_info(self, name):
        with ui.Spinner("looking up the package"):
            r = systools.package(name)
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return r

    def t_hardware_info(self, area="all"):
        with ui.Spinner("reading hardware details"):
            r = systools.hardware(area)
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return r

    def t_net_diag(self, target=""):
        probes = self.online
        if not probes:
            ui.out("    " + ui.DIM + "Lain is offline: active tests would ping your router, look up example.com and "
                   "connect to 1.1.1.1%s" % (" and " + target if target else "") + ui.R)
            probes, _ = self._approve("test the network")
        with ui.Spinner("checking the network"):
            r = systools.network(target, probes)
        ui.out("    " + ui.DIM + "└ done" + ui.R)
        return r

    def t_measure(self, what, command="", pattern="", seconds=10, interval=1):
        try:
            seconds = max(1.0, min(float(seconds or 10), 600))
            interval = max(0.1, min(float(interval or 1), 60))
        except (TypeError, ValueError):
            seconds, interval = 10.0, 1.0
        stop = lambda: self.halt
        if (what or "").strip().lower() == "command" or command:
            if not command:
                return "Error: what=command needs a command."
            if kills_engine(command, self.engine_pid):
                return "Not run. " + ENGINE_KILL_REFUSAL % self.engine_pid
            ok, why = self._approve("run repeatedly for %ds" % seconds, self._touches_self(command=command),
                                    risk_of(command, writes=False))
            if not ok:
                return "The user declined." + (" They said: " + why if why else "")
            vals, durs, last = [], [], ""
            t_end = time.time() + seconds
            try:
                with ui.Spinner("measuring for %ds" % seconds) as sp:
                    while time.time() < t_end and not self.halt:
                        t0 = time.time()
                        r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command] if IS_WIN else ["bash", "-c", command],
                                           capture_output=True, text=True, errors="replace", timeout=max(10, interval * 5),
                                           stdin=subprocess.DEVNULL)
                        durs.append(time.time() - t0)
                        last = (r.stdout + r.stderr).strip()
                        v = systools.parse_number(last, pattern)
                        if v is not None:
                            vals.append(v)
                        sp.detail = "%d samples" % len(vals)
                        time.sleep(max(0, interval - (time.time() - t0)))
            except KeyboardInterrupt:
                pass
            except subprocess.TimeoutExpired:
                return "Error: the command took too long for repeated measurement."
            if not vals:
                return "No number found in the output (last output: %s). Give a pattern with one (group)." % last[:300]
            return ("%s over %.0fs: %s\none run of the command takes %.3fs on average (so samples can't be closer than "
                    "that)\nsamples: %s" % (command, seconds, systools._stats(vals, ""), sum(durs) / len(durs),
                                            " ".join("%g" % v for v in vals[:120])))
        try:
            with ui.Spinner("measuring %s for %ds" % (what, seconds)):
                r = systools.measure_preset(what, seconds, interval, stop)
        except KeyboardInterrupt:
            return "Stopped by the user."
        ui.out("    " + ui.DIM + "└ " + r.split("\n")[0][:ui.cols() - 8] + ui.R)
        return r

    def t_job_status(self, id=None, lines=30, wait=0):
        if not self.jobs:
            return "No background jobs in this session."
        try:
            wait = max(0, min(int(wait or 0), 900))
        except (TypeError, ValueError):
            wait = 0
        if wait and id is not None and self.jobs.jobs.get(int(id)):
            p, t0 = self.jobs.jobs[int(id)]["proc"], time.time()
            try:
                while p.poll() is None and time.time() - t0 < wait:
                    ui.clear_line()
                    ui.out("    %s%s%s waiting for job %s  %s" % (ui.ART, ui.SPIN[int(time.time() * 8) % len(ui.SPIN)], ui.R,
                                                                id, ui.DIM + ui.fmt_time(time.time() - t0) + " (Ctrl+C stops waiting)" + ui.R), end="")
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
            ui.clear_line()
        r = self.jobs.status(id, lines)
        ui.out("    " + ui.DIM + "└ " + r.split("\n")[0][:ui.cols() - 8] + ui.R)
        return r

    def t_job_stop(self, id):
        return self.jobs.stop(id) if self.jobs else "No background jobs."

    def t_remember(self, fact, scope="machine"):
        if not self.memory:
            return "Error: memory isn't available."
        r = self.memory.add(fact, scope)
        ui.out("    " + ui.ART + "◇ " + r + ui.R)
        return r

    def t_recall(self, query):
        if not self.memory:
            return "Error: memory isn't available."
        hits = self.memory.search(query)
        ui.out("    " + ui.DIM + "└ %d notes" % len(hits) + ui.R)
        return "\n".join("[%s] %s" % (s, l) for s, l in hits) or "No notes match %r." % query

    def t_forget(self, text):
        if not self.memory:
            return "Error: memory isn't available."
        n = self.memory.forget(text)
        ui.out("    " + ui.ART + "◇ forgot %d note%s" % (n, "" if n == 1 else "s") + ui.R)
        return "Deleted %d note(s) containing %r." % (n, text)

    def t_notes(self, action, text=""):
        if not self.notes_file:
            return "Error: notes aren't available."
        if action == "add":
            if not str(text).strip():
                return "Error: nothing to add."
            with open(self.notes_file, "a", encoding="utf-8") as f:
                f.write("\n## %s\n%s\n" % (time.strftime("%H:%M"), str(text).strip()))
            ui.out("    " + ui.DIM + "└ noted (%s)" % ui.human(os.path.getsize(self.notes_file)) + ui.R)
            return "Added to your notes."
        if action == "clear":
            open(self.notes_file, "w").close()
            return "Notes cleared."
        try:
            return clip(open(self.notes_file, encoding="utf-8").read()) or "(no notes yet)"
        except OSError:
            return "(no notes yet)"

    def t_expect_after_reboot(self, checks):
        if not self.memory:
            return "Error: memory isn't available."
        if not isinstance(checks, list) or not checks:
            return "Error: checks must be a non-empty list of {what, command, expect}."
        clean = []
        for c in checks[:15]:
            if not isinstance(c, dict) or not c.get("command"):
                return "Error: each check needs what and command."
            if CHANGES.search(c["command"]) or risk_of(c["command"], writes=False):
                return "Error: %r changes things - after-reboot checks must be read-only." % c["command"]
            clean.append({"what": str(c.get("what", c["command"]))[:120], "command": c["command"],
                          "expect": str(c.get("expect") or "exit0")})
        self.memory.set_pending(clean)
        for c in clean:
            ui.out("    " + ui.ART + "◇ after reboot: " + c["what"] + ui.R)
        return "Saved %d check(s). They run when Lain next starts after a reboot." % len(clean)

    def t_undo(self, scope="last"):
        if not self.journal:
            return "Error: no change journal in this session."
        j = self.journal
        if scope == "all":
            entries = [e for e in j.entries if not e["undone"]]
        else:
            req = j.last_request_with_changes()
            entries = j.of_request(req) if req is not None else []
        if not entries:
            return "Nothing recorded to undo."
        ui.out("    " + ui.WARN + "undo these changes:" + ui.R)
        for e in entries:
            ui.out("      " + j.describe(e))
            for u in e.get("undo") or []:
                ui.out("        " + ui.DIM + "-> " + u + ui.R)
        ok, why = self._approve("undo")
        if not ok:
            return "The user declined the undo." + (" They said: " + why if why else "")

        def run(cmd):                                 # j.undo() keeps journaling off while it runs these
            r = self.t_run_command(cmd)
            return r.startswith("exit code: 0"), r
        was_auto, self.auto = self.auto, True        # the list was approved as a whole
        try:
            lines = j.undo(entries, run)
        finally:
            self.auto = was_auto
        for l in lines:
            ui.out("    " + l)
        return "Undo results:\n" + "\n".join(lines)

    def t_learn(self, topic, fact, source=""):
        if not self.knowledge:
            return "Error: knowledge isn't available."
        r = self.knowledge.learn(topic, fact, source)
        ui.out("    " + ui.ART + "◇ " + r[:ui.cols() - 8] + ui.R)
        return r

    def t_save_playbook(self, symptom, cause, fix, title="", verify="", misleading="", tags=None):
        if not self.knowledge:
            return "Error: knowledge isn't available."
        r = self.knowledge.add_playbook({"title": title, "symptom": symptom, "cause": cause, "fix": fix,
                                         "verify": verify, "misleading": misleading, "tags": tags or []})
        if self.flow and not r.startswith("Error"):
            self.flow.playbook_saved = True
        ui.out("    " + ui.ART + "◇ " + r[:ui.cols() - 8] + ui.R)
        return r

    def t_propose_lesson(self, rule, why):
        if not self.knowledge:
            return "Error: knowledge isn't available."
        i = self.knowledge.propose_lesson(rule, why)
        ui.out()
        ui.out("  " + ui.ART + "◇ Lain suggests a rule for herself:" + ui.R)
        ui.out("    " + rule)
        ui.out("    " + ui.DIM + "why: " + why + ui.R)
        ui.flush_input()
        try:
            a = input("    keep this rule for future tasks? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            a = ""
        keep = a.startswith("y")
        self.knowledge.set_lesson(i, keep)
        return "The user %s this lesson." % ("approved - it will be shown to you in relevant future tasks" if keep else "declined")

    def t_second_opinion(self, question):
        if not self.second_opinion:
            return "Error: not available."
        return self.second_opinion(question)

    def t_screenshot(self):
        if not self.scratch:
            return "Error: no scratch folder."
        ok, why = self._approve("take a screenshot (only Lain sees it; it stays in RAM)")
        if not ok:
            return "The user declined the screenshot." + (" They said: " + why if why else "")
        dest = os.path.join(self.scratch, "screen-%s.png" % time.strftime("%H%M%S"))
        with ui.Spinner("taking a screenshot"):
            ok, msg = systools.screenshot(dest)
        if not ok:
            return "Error: " + msg
        return self.t_view_image(dest)

    def t_zoom(self, path, x, y, w, h, scale=2):
        src = self.path(path)
        if not os.path.isfile(src):
            return "Error: no such image: %s" % src
        dest = os.path.join(self.scratch or os.path.dirname(src), "zoom-%s.png" % time.strftime("%H%M%S"))
        try:
            ok, msg = systools.crop_zoom(src, dest, float(x), float(y), float(w), float(h), scale)
        except (TypeError, ValueError):
            return "Error: x, y, w, h must be numbers between 0 and 1."
        if not ok:
            return "Error: " + msg
        return self.t_view_image(dest)

    def t_web_search(self, query, max_results=8):
        r = web.web_search(query, max_results)
        ui.out("    " + ui.DIM + "└ %d results" % r.count("\n   http") + ui.R)
        return r

    def t_fetch_url(self, url, max_chars=15000, start=0):
        r = web.fetch_url(url, max_chars, start, self.scratch)
        ui.out("    " + ui.DIM + "└ %s of text" % ui.human(len(r)) + ui.R)
        return r
