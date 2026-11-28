"""Background jobs: long installs, builds and downloads run on their own while Lain keeps working. Output goes
to a log in Lain's private scratch area (RAM on Linux); jobs are stopped when Lain exits."""
import os
import subprocess
import time

IS_WIN = os.name == "nt"


class Jobs:
    def __init__(self, scratch):
        self.dir = os.path.join(scratch, "jobs")
        os.makedirs(self.dir, exist_ok=True)
        self.jobs = {}          # id -> {"proc", "command", "log", "start", "cwd", "seen"}
        self.n = 0

    def start(self, command, cwd):
        self.n += 1
        jid = self.n
        log = os.path.join(self.dir, "job-%d.log" % jid)
        f = open(log, "wb")
        if IS_WIN:
            argv = ["powershell.exe", "-NoProfile", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
            kw = {"creationflags": 0x08000000 | 0x00000200}
        else:
            argv = ["bash", "-c", command]
            kw = {"start_new_session": True}          # Ctrl+C in Lain doesn't kill it
        p = subprocess.Popen(argv, cwd=cwd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)
        f.close()
        self.jobs[jid] = {"proc": p, "command": command, "log": log, "start": time.time(), "cwd": cwd, "seen": 0,
                          "end": None}
        return jid

    def _tail(self, j, lines=30):
        try:
            with open(j["log"], "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 64000))
                data = f.read().decode("utf-8", "replace")
        except OSError:
            return "", 0
        data = data.replace("\r\n", "\n")
        data = "\n".join(l.rsplit("\r", 1)[-1] for l in data.split("\n"))      # progress bars: keep the last state
        return "\n".join(data.splitlines()[-lines:]), size

    def status(self, jid=None, lines=30):
        if not self.jobs:
            return "No background jobs in this session."
        if jid is None:
            out = []
            for i, j in self.jobs.items():
                code = j["proc"].poll()
                if code is not None and j["end"] is None:
                    j["end"] = time.time()
                el = (j["end"] or time.time()) - j["start"]
                out.append("job %d: %s · %ds · %s" % (i, "running" if code is None else "finished, exit code %s" % code,
                                                     el, j["command"][:120]))
            return "\n".join(out)
        j = self.jobs.get(int(jid))
        if not j:
            return "Error: no job %s. Jobs: %s" % (jid, ", ".join(map(str, self.jobs)) or "none")
        code = j["proc"].poll()
        if code is not None and j["end"] is None:
            j["end"] = time.time()
        tail, size = self._tail(j, max(5, min(int(lines or 30), 200)))
        el = (j["end"] or time.time()) - j["start"]
        grew = size - j["seen"]
        j["seen"] = size
        state = "RUNNING for %ds" % el if code is None else "FINISHED after %ds with exit code %s" % (el, code)
        return "job %d %s (%s)\ncommand: %s\noutput %s since you last checked; last lines:\n%s" % (
            int(jid), state, "ok" if code == 0 else "check the output" if code else "still going", j["command"],
            "+%d bytes" % grew if grew else "unchanged", tail or "(no output yet)")

    def stop(self, jid):
        j = self.jobs.get(int(jid))
        if not j:
            return "Error: no job %s." % jid
        if j["proc"].poll() is not None:
            return "job %s had already finished (exit code %s)." % (jid, j["proc"].returncode)
        self._kill(j["proc"])
        return "job %s stopped." % jid

    @staticmethod
    def _kill(p):
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
            else:
                import signal
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass

    def running(self):
        return [i for i, j in self.jobs.items() if j["proc"].poll() is None]

    def stop_all(self):
        for i in self.running():
            self._kill(self.jobs[i]["proc"])

    def finished_news(self):
        """Jobs that finished since the model last heard about them (to mention at the next step)."""
        news = []
        for i, j in self.jobs.items():
            if j["proc"].poll() is not None and not j.get("announced"):
                j["announced"] = True
                news.append("job %d finished with exit code %s (%s)" % (i, j["proc"].returncode, j["command"][:80]))
        return news
