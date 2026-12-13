"""The engineering process, owned by the harness instead of the model.

A request is put on a TRACK (quick answer, review, troubleshoot, change). Non-quick tracks run in PHASES, each
with its own goal, tool set, step budget, thinking budget and exit requirements that are checked in code:

  troubleshoot: investigate -> diagnose -> research -> plan -> [user approves] -> execute -> verify -> report
  change:       investigate -> plan -> [user approves] -> execute -> verify -> report
  review:       investigate -> report                          (read-only from start to end)

Look-but-don't-touch is enforced: in read-only phases the change tools aren't offered and commands that would
change something are refused. Every tool result becomes evidence (E1, E2...), every user message during a task
an observation (U1...) that outranks Lain's own readings. Diagnosis needs competing hypotheses and a supported
one; plans need a check and a rollback per step plus success criteria; VERIFY runs those criteria itself and
offers a rollback when they fail. Fresh-context critics review the diagnosis and the plan.

Design follows what works for small models: fixed pipelines over free-roaming agents (Agentless), interface
guardrails (SWE-agent), several hypotheses tested in turn (SRE agents), a finish gate that re-reads the task
(Mingbird) and learning through curated playbooks instead of retraining (ACE)."""
import re
import subprocess
import time

from . import ui

IS_WIN = __import__("os").name == "nt"

READ_TOOLS = {"read_file", "list_dir", "search_files", "deep_read", "code_search", "find_files", "outline", "document_info", "system_info",
              "service_health",              "security_overview", "hardware_info", "net_diag", "package_info", "docs", "git", "measure",
              "job_status", "recall", "notes", "web_search", "fetch_url", "view_image", "screenshot", "zoom",
              "run_command", "remember", "forget", "learn"}
WRITE_TOOLS = {"write_file", "edit_file", "multi_edit", "run_tests", "job_stop", "generate_images"}
ALWAYS = {"undo", "learn", "propose_lesson"}     # restoring a known-good state is never "touching" (and asks first)

PHASES = {
    "investigate": {
        "title": "investigate", "readonly": True, "budget": 20, "think": 900,
        "tools": READ_TOOLS | {"phase_done", "second_opinion"},
        "goal": "Look, don't touch. Build the full picture: what is supposed to happen, what actually happens, "
                "what changed and when. Read the configs/scripts/units/logs involved, the versions installed and "
                "the live state. Batch independent read-only checks in one step. Nothing you run may change "
                "anything - not even 'just a test' (no setters, profile loads, restarts, writes).",
        "exit": "call phase_done with a short summary of what you found (cite evidence IDs like E3, U1).",
    },
    "diagnose": {
        "title": "diagnose", "readonly": True, "budget": 12, "think": 4000,
        "tools": READ_TOOLS | {"hypothesis", "phase_done", "second_opinion"},
        "goal": "Explain the problem. Record 2-4 COMPETING hypotheses with the hypothesis tool (what each predicts "
                "and a read-only test that would tell them apart), run the tests, and mark each supported or "
                "refuted with evidence IDs. Check every measurement before trusting it: could it be a cached "
                "snapshot, too slow, read at different moments, the wrong device or time window? What the user "
                "saw (U-observations) outranks your readings - if they conflict, suspect your measurement.",
        "exit": "phase_done once the cause is supported by evidence (several hypotheses may be supported when several "
                "things contribute) and every other one is refuted or marked untested. If the user already told you "
                "the cause, cite their message (U...) as evidence - don't re-prove what they showed you.",
    },
    "research": {
        "title": "research", "readonly": True, "budget": 10, "think": 1500,
        "tools": {"docs", "web_search", "fetch_url", "research", "learn", "notes", "recall", "package_info",
                  "hypothesis", "phase_done", "read_file"},
        "goal": "Check the diagnosis against what others know: the documentation for the exact versions installed "
                "and known issues that match this symptom (the research tool does this in one call). Save "
                "lasting domain facts with learn (topic + fact + source).",
        "exit": "phase_done with what the research confirmed or changed (cite sources).",
    },
    "plan": {
        "title": "plan", "readonly": True, "budget": 8, "think": 3000,
        "tools": {"read_file", "find_files", "outline", "docs", "package_info", "recall", "change_plan",
                  "phase_done", "run_command", "service_health"},
        "goal": "Design the fix for the supported cause - the smallest change that fixes the cause, not the symptom. "
                "Write it with change_plan: each step's action, expected effect, a read-only check and a rollback; "
                "success criteria (read-only commands with expected results) decided NOW, before anything changes; "
                "and how you'll test it safely first (dry run, validate a copy, one device first). Criteria must "
                "prove the result is GOOD, not just that it exists: when only a person can judge it (how pictures "
                "look, sound, a UI), add a criterion with expect 'ask:QUESTION' and a command that lists or opens "
                "the result. Use full paths in criteria - '~' isn't expanded inside quotes.",
        "exit": "phase_done - the user then reviews and approves the plan.",
    },
    "execute": {
        "title": "execute", "readonly": False, "budget": 25, "think": 900,
        "tools": READ_TOOLS | WRITE_TOOLS | {"phase_done", "second_opinion"},
        "goal": "Carry out the APPROVED plan, one step at a time, in order. After each step run its check. Test "
                "safely first where the plan says so. Don't change anything outside the plan - if the plan turns "
                "out wrong, stop and say so instead of improvising. Never change a value the user specified (a size, name, "
                "path, version) to work around a problem - ask first. When a change has no effect, check that the "
                "code you changed actually runs (print the condition's values) before editing again.",
        "exit": "phase_done when every step is done and checked.",
    },
    "verify": {
        "title": "verify", "readonly": True, "budget": 8, "think": 900,
        "tools": READ_TOOLS | {"run_tests", "phase_done"},
        "goal": "The app has run the success criteria (results above). Add any evidence still missing, e.g. "
                "measurements over time.",
        "exit": "phase_done.",
    },
    "report": {
        "title": "report", "readonly": True, "budget": 6, "think": 1500,
        "tools": {"report_findings", "save_playbook", "learn", "remember", "recall", "read_file", "phase_done"},
        "goal": "Report to the user.",
        "exit": "answer the user (no tool needed).",
    },
}

TRACKS = {
    "troubleshoot": ["investigate", "diagnose", "research", "plan", "execute", "verify", "report"],
    "change": ["investigate", "plan", "execute", "verify", "report"],
    "review": ["investigate", "report"],
}
TRACK_LABEL = {"troubleshoot": "troubleshooting", "change": "change", "review": "review (read-only)"}

_TROUBLE = re.compile(r"\b(why|not working|doesn'?t work|isn'?t working|broken|fail(s|ed|ing)?|error|issue|problem|"
                      r"wrong|stopped|won'?t|can'?t|cannot|crash\w*|slow|freez\w*|out of sync|glitch\w*|bug|diagnos\w*|"
                      r"troubleshoot\w*|investigat\w*|figure out|what'?s (wrong|different|going on|happening)|"
                      r"compare|no longer|used to)\b", re.I)
_CHANGE = re.compile(r"\b(install|set ?up|configure|enable|disable|change|update|upgrade|remove|uninstall|create|"
                     r"make|add|fix|harden|move|rename|delete|build|write|implement|refactor|automate|schedule|"
                     r"replace|migrate|deploy|clean ?up)\b", re.I)
_REVIEW = re.compile(r"\b(audit|review|scan|check|inspect|look (at|into|over)|assess|evaluate|is .* (safe|ok|secure))\b", re.I)
_ASK = re.compile(r"\?\s*$|\b(let me know|tell me|which (one|of)|would you like|do you want|want me to|should i|"
                  r"shall i|confirm|choose|pick)\b", re.I)


_PROPOSE = re.compile(r"\b(propose|suggest|recommend|what would you|how would you|how (should|could) (i|we)|"
                      r"(only|just) (look|investigate|check|diagnose|report)|don'?t (change|touch|fix)|do not (change|touch|fix)|"
                      r"without (changing|touching)|report (back|a solution|a fix))\b", re.I)


def wants_proposal(text):
    """The user asked for a proposal/diagnosis, not for changes - the plan must come back for approval."""
    return bool(_PROPOSE.search(text or ""))


def classify(text, job):
    """Which track a request needs. Quick questions stay quick."""
    if job not in ("SysAdmin", "Coding"):
        return "quick"
    t = text.strip()
    if re.search(r"\b(revert|undo|roll ?back|put (it|everything) back)\b", t, re.I):
        return "quick"                       # rolling back is the undo tool's job, in any phase
    short_reply = len(t) <= 25 and re.match(r"^(yes|no|ok|okay|y|n|yep|nope|do it|go( ahead)?|thanks|thank you|sure)\b", t, re.I)
    if len(t) < 12 or t.startswith("(") or short_reply:
        return "quick"
    trouble, change, review = _TROUBLE.search(t), _CHANGE.search(t), _REVIEW.search(t)
    if trouble and (change or not review or re.search(r"\bfix|why|wrong\b", t, re.I)):
        return "troubleshoot"
    if review and not change:
        return "review"
    if change:
        return "change"
    if trouble:
        return "troubleshoot"
    return "quick"


_QUOTED_TILDE = re.compile(r"""['"]~/""")
_PERF = re.compile(r"\b(slow\w*|performance|perf|fps|frame ?rates?|lag\w*|stutter\w*|sluggish|speed (it |this )?up|"
                   r"faster|optimi[sz]\w*|cpu (use|usage|load)|latency|choppy)\b", re.I)
_LOOKS = re.compile(r"\b(a?e?sth?etics?|asthetic|look(s|ing)? (the )?same|same look|look and feel|appearance|visuals?|"
                    r"animation|how it looks)\b", re.I)
_MEASURES = re.compile(r"\b(fps|frames?|ms|msec|seconds?|time[ds]?|timeit|perf_counter|cprofile|profile|benchmark|"
                       r"measure\w*|cpu|%|per ?sec\w*|latency|duration)\b", re.I)
PERF_NOTE = ("This is a PERFORMANCE task: measure before you change anything. Get a baseline in numbers for the "
             "thing the user called slow (frames per second / ms per frame, the time an operation takes, CPU use - "
             "e.g. a frame timer, python -m cProfile -s cumtime, the measure tool) and find where the time actually "
             "goes. Guesses about what 'should' be slow don't count. The plan needs a criterion that measures the same "
             "number again, so before/after can be compared.")
LOOKS_NOTE = ("The user cares how it LOOKS: the result must look the same as before (or as they described). The plan "
              "needs an 'ask:' criterion so the user confirms the look - you can't judge that from code or numbers.")


def _first_line(result, n=170):
    lines = [l.strip() for l in (result or "").splitlines() if l.strip()]
    if lines and lines[0].startswith("exit code"):
        code = lines[0]
        rest = " ".join(lines[1:3])
        return ("%s · %s" % (code, rest))[:n]
    return " ".join(lines[:2])[:n]


class Flow:
    def __init__(self):
        self.reset()

    def reset(self):
        self.track = None
        self.phases = []
        self.i = 0
        self.request = ""
        self.evidence = []          # [{"id", "src", "what", "summary"}]
        self.hyps = {}              # id -> {...}
        self.plan = None
        self.criteria = []
        self.steps = 0
        self.nudged = set()
        self.critic = {}            # phase -> critic text (each gate reviews once)
        self.allow_changes = False
        self.start_req = None
        self.started = 0
        self.verify_results = ""
        self.budget_warned = False
        self.budget_grace = 0       # step count the user OK'd at a budget checkpoint (0 = none yet)
        self.playbook_saved = False
        self.anchor = ""            # the location the user named for this task (repeated in every phase)

    # ------------------------------------------------------------------ state
    def active(self):
        return bool(self.track)

    @property
    def phase(self):
        return self.phases[self.i] if self.active() else None

    def info(self):
        return PHASES[self.phase] if self.active() else None

    def readonly(self):
        return self.active() and self.info()["readonly"] and not self.allow_changes

    def allowed(self, name):
        if not self.active():
            return True
        if name in ALWAYS or (self.allow_changes and name in WRITE_TOOLS):
            return True
        return name in self.info()["tools"]

    def budget(self):
        """Step budget of the current phase; executing a long plan gets room for every step plus its check."""
        b = self.info()["budget"]
        if self.phase == "execute" and self.plan:
            b = max(b, 3 * len(self.plan.get("steps", [])) + 10)
        return b

    def think_cap(self):
        return self.info()["think"] if self.active() else None

    def banner(self):
        if not self.active():
            return ""
        parts = []
        for j, p in enumerate(self.phases):
            name = PHASES[p]["title"] + (" (you approve)" if p == "plan" else "")
            parts.append((ui.OK + "✓ " if j < self.i else ui.ART + "▸ " if j == self.i else ui.DIM) + name + ui.R)
        return "  %s%s%s  %s" % (ui.ART, TRACK_LABEL[self.track], ui.R, (ui.DIM + " → " + ui.R).join(parts))

    def status(self):
        return "[%s · phase %s · step %d/%d%s]" % (TRACK_LABEL[self.track], self.phase, self.steps, self.budget(),
                                                  " · read-only" if self.readonly() else "")

    # ------------------------------------------------------------------ starting / continuing
    def start(self, track, text, journal_req, context=""):
        self.reset()
        self.track, self.phases, self.request = track, list(TRACKS[track]), text
        self.start_req, self.started = journal_req, time.time()
        self.observe_user(text)
        note = ["(Lain app: this is a %s task. The app runs it in phases: %s. You are in phase 1: %s." % (
            TRACK_LABEL[track], " -> ".join(self.phases), self.phase.upper()), self.phase_text()]
        if context:
            note.append(context)
        return "\n".join(note) + ")"

    def _said(self):
        """Everything the user said in this task (the request and their observations)."""
        return "\n".join([self.request or ""] + [e["summary"] for e in self.evidence if e["src"] == "user"])

    def perf_task(self):
        return bool(_PERF.search(self._said()))

    def looks_matter(self):
        return bool(_LOOKS.search(self._said()))

    def phase_text(self):
        inf = self.info()
        t = "Goal: %s\nTo finish this phase: %s" % (inf["goal"], inf["exit"])
        if self.phase in ("investigate", "diagnose", "plan") and self.perf_task():
            t += "\n" + PERF_NOTE
        if self.phase == "plan" and self.looks_matter():
            t += "\n" + LOOKS_NOTE
        if getattr(self, "anchor", ""):
            t += "\n" + self.anchor.strip("()").replace("Lain app: ", "Reminder: ", 1)
        if inf["readonly"]:
            t += "\nThis phase is READ-ONLY: changing commands are refused by the app."
        return t

    def observe_user(self, text):
        uid = "U%d" % (sum(1 for e in self.evidence if e["src"] == "user") + 1)
        self.evidence.append({"id": uid, "src": "user", "what": "user said", "summary": " ".join(text.split())[:300]})
        return uid

    def record(self, name, head, result):
        eid = "E%d" % (sum(1 for e in self.evidence if e["src"] == "tool") + 1)
        self.evidence.append({"id": eid, "src": "tool", "what": "%s %s" % (name, head[:120]),
                              "summary": _first_line(result)})
        if name != "job_status":       # waiting for a background job isn't work done in the phase
            self.steps += 1
        return eid

    def ledger(self, last=50):
        return "\n".join("%s %s: %s" % (e["id"], e["what"], e["summary"]) for e in self.evidence[-last:])

    def user_obs(self):
        return "\n".join("%s: %s" % (e["id"], e["summary"]) for e in self.evidence if e["src"] == "user")

    def budget_note(self):
        b = self.budget()
        if self.steps >= b and not self.budget_warned:
            self.budget_warned = True
            return (" [Lain app: the step budget for %s (%d) is used up. Wrap up: call phase_done with what you have, "
                    "or say what is blocking you.]" % (self.phase, b))
        return ""

    def over_budget(self):
        return self.steps >= max(self.budget() + 6, self.budget_grace)

    def extend_budget(self):
        """The user said continue at the over-budget checkpoint: allow another full budget before asking again."""
        self.budget_grace = self.steps + self.budget()

    # ------------------------------------------------------------------ tools the model calls
    def t_hypothesis(self, statement, predicts="", test="", status="open", evidence=None, id=None, confidence=None):
        hid = id or "H%d" % (len(self.hyps) + 1)
        h = self.hyps.get(hid, {"id": hid})
        if statement:
            h["statement"] = str(statement)[:300]
        for k, v in (("predicts", predicts), ("test", test)):
            if v:
                h[k] = str(v)[:300]
        if status in ("open", "supported", "refuted", "untested"):
            h["status"] = status
        if evidence:
            ev = evidence if isinstance(evidence, list) else re.findall(r"[EU]\d+", str(evidence))
            known = {e["id"] for e in self.evidence}
            bad = [x for x in ev if x not in known]
            if bad:
                return "Error: unknown evidence IDs %s. Cite IDs from tool results ([E7]) or user messages (U2)." % bad
            h["evidence"] = sorted(set(h.get("evidence", []) + list(ev)), key=lambda x: (x[0], int(x[1:])))
        if confidence is not None:
            try:
                h["confidence"] = max(0.0, min(1.0, float(confidence)))
            except (TypeError, ValueError):
                pass
        if not h.get("statement"):
            return "Error: a new hypothesis needs a statement."
        self.hyps[hid] = h
        ui.out("    " + ui.ART + "◇ %s [%s] %s" % (hid, h.get("status", "open"), h["statement"][:ui.cols() - 20]) + ui.R)
        return "Recorded %s (%s). All hypotheses:\n%s" % (hid, h.get("status", "open"), self.hyp_text())

    def hyp_text(self):
        return "\n".join("%s [%s%s] %s | predicts: %s | test: %s | evidence: %s" % (
            h["id"], h.get("status", "open"), " %.0f%%" % (100 * h["confidence"]) if "confidence" in h else "",
            h["statement"], h.get("predicts", "-"), h.get("test", "-"), ",".join(h.get("evidence", [])) or "-")
            for h in self.hyps.values()) or "(none yet)"

    def t_change_plan(self, steps, criteria, scope="", safe_test=""):
        from .tools import CHANGES, risk_of
        if not isinstance(steps, list) or not steps:
            return "Error: steps must be a non-empty list."
        if not isinstance(criteria, list) or not criteria:
            return "Error: give at least one success criterion: {what, command, expect} - a read-only check decided before the change."
        problems = []
        for n, s in enumerate(steps, 1):
            if not isinstance(s, dict) or not s.get("action"):
                return "Error: step %d needs an action." % n
            if not s.get("check"):
                problems.append("step %d has no check" % n)
            if not s.get("rollback"):
                problems.append("step %d has no rollback" % n)
            s["risk_note"] = risk_of(str(s.get("action", "")), writes=False)
        for n, c in enumerate(criteria, 1):
            if not isinstance(c, dict) or not c.get("command"):
                return "Error: criterion %d needs a command." % n
            if CHANGES.search(c["command"]) or risk_of(c["command"], writes=False):
                problems.append("criterion %d changes things - criteria must be read-only checks" % n)
            c.setdefault("expect", "exit0")
        for n, s in enumerate(steps, 1):
            if _QUOTED_TILDE.search(str(s.get("check", ""))):
                problems.append("step %d's check has '~/' inside quotes, which isn't expanded - use the full path" % n)
        for n, c in enumerate(criteria, 1):
            if _QUOTED_TILDE.search(c["command"]):
                problems.append("criterion %d has '~/' inside quotes, which isn't expanded - use the full path" % n)
        if self.perf_task() and not any(_MEASURES.search("%s %s %s" % (c.get("what", ""), c["command"], c.get("expect", "")))
                                         for c in criteria):
            problems.append("this is a performance task - add a criterion that measures the same number as your "
                            "baseline (fps, ms per frame, seconds, CPU %) so before/after can be compared")
        if self.looks_matter() and not any(str(c.get("expect", "")).startswith("ask:") for c in criteria):
            problems.append("the user cares how it looks - add a criterion with expect 'ask:Does it look the same as "
                            "before?' and a command that starts the program (in the background, with a time limit) "
                            "so they can see it")
        if problems:
            return "Error: the plan isn't complete: %s. Fix these and send the whole plan again." % "; ".join(problems)
        self.plan = {"steps": steps, "scope": str(scope)[:300], "safe_test": str(safe_test)[:300]}
        self.criteria = criteria
        ui.out("    " + ui.ART + "◇ change plan: %d step%s, %d success criteri%s" % (
            len(steps), "s" if len(steps) > 1 else "", len(criteria), "a" if len(criteria) > 1 else "on") + ui.R)
        return "Plan recorded:\n" + self.plan_text() + "\nCall phase_done to send it to the user for approval."

    def plan_text(self, color=False):
        if not self.plan:
            return "(no plan)"
        c = (lambda col, t: col + t + ui.R) if color else (lambda col, t: t)
        out = []
        if self.plan.get("scope"):
            out.append("scope: " + self.plan["scope"])
        for n, s in enumerate(self.plan["steps"], 1):
            out.append(c(ui.ART, "%d. %s" % (n, s["action"])))
            for k, label in (("expect", "expect"), ("check", "check"), ("rollback", "undo")):
                if s.get(k):
                    out.append(c(ui.DIM, "     %s: %s" % (label, s[k])))
            if s.get("risk_note"):
                out.append(c(ui.RED, "     ⚠ " + s["risk_note"]))
        if self.plan.get("safe_test"):
            out.append("test first: " + self.plan["safe_test"])
        out.append("success criteria (checked automatically after the change):")
        for cr in self.criteria:
            out.append(c(ui.DIM, "  - %s:  %s  (expect %s)" % (cr.get("what", ""), cr["command"], cr.get("expect", "exit0"))))
        return "\n".join(out)

    # ------------------------------------------------------------------ gates
    def gate(self, summary=""):
        """What's missing before this phase may end ("" = nothing)."""
        p = self.phase
        if p == "diagnose":
            hs = list(self.hyps.values())
            sup = [h for h in hs if h.get("status") == "supported"]
            if len(hs) < 2:
                return ("record at least 2 competing hypotheses (what else could explain the same symptoms?) - "
                        "models tend to lock onto the first explanation.")
            if not sup:
                return ("mark the hypothesis (or hypotheses, if several things contribute) that the evidence "
                        "supports as supported.")
            unbacked = [h["id"] for h in sup if not h.get("evidence")]
            if unbacked:
                return ("%s needs evidence IDs: from a test you ran (E...) or what the user told you (U...)."
                        % ", ".join(unbacked))
            if [h for h in hs if h.get("status") == "open"]:
                return ("every hypothesis needs a status: supported, refuted (with evidence) or untested (if it can't "
                        "be tested read-only or doesn't matter now) - none may stay open.")
        if p == "plan" and not self.plan:
            return "write the plan with change_plan first."
        return ""

    def advance(self):
        self.i += 1
        self.steps = 0
        self.budget_warned = False
        self.budget_grace = 0
        return self.phase

    def skip_to(self, phase):
        if phase in self.phases:
            self.i = self.phases.index(phase)
            self.steps = 0
            self.budget_warned = False
            self.budget_grace = 0

    def criteria_results(self, timeout=60):
        """Run the success criteria (read-only) and return (all_ok, text)."""
        lines, all_ok = [], True
        for c in self.criteria:
            try:
                r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", c["command"]] if IS_WIN else ["bash", "-c", c["command"]],
                                   capture_output=True, text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
                out, code = (r.stdout + r.stderr).strip(), r.returncode
            except (OSError, subprocess.SubprocessError) as e:
                out, code = str(e), None
            exp = str(c.get("expect", "exit0")).strip()
            if exp.lower().startswith("ask:"):
                ok = self._ask_user(exp[4:].strip(), c, code, out)
            else:
                ok = expect_ok(exp, code, out)
            all_ok &= ok
            lines.append("%s %s - expect %s - got exit %s: %s" % ("PASS" if ok else "FAIL", c.get("what", c["command"]),
                                                                c.get("expect", "exit0"), code, out.replace("\n", " ")[:200]))
        return all_ok, "\n".join(lines)

    @staticmethod
    def _ask_user(question, c, code, out):
        """A criterion only a person can judge: show the command's output and ask."""
        ui.out("    " + ui.ART + "? " + (c.get("what") or question) + ui.R)
        for l in out.splitlines()[:12]:
            ui.out("      " + ui.DIM + l[:ui.cols() - 10] + ui.R)
        ui.flush_input()
        try:
            a = input("    " + ui.WARN + (question or "does this look right?") + ui.R + " [y]es / [n]o > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            a = "n"
        return a.startswith("y")

    def finish_gate_text(self, journal_summary=""):
        lines = ["(Lain app - REPORT. First re-read the user's original request, word for word:",
                 "\"%s\"" % self.request[:1500],
                 "Answer exactly that. For each thing asked: done or not, and the evidence (cite E/U IDs)."]
        if self.hyps:
            lines.append("Diagnosis: " + "; ".join("%s %s" % (h["id"], h["statement"]) for h in self.hyps.values()
                                                   if h.get("status") == "supported"))
        if self.verify_results:
            lines.append("Success criteria results:\n" + self.verify_results)
        if journal_summary:
            lines.append("Changes the app recorded (report exactly these, with how to undo - the user can type /undo):\n"
                         + journal_summary)
        if self.track == "review":
            lines.append("Present the findings with report_findings (one numbered list, verdicts), then stop.")
        elif self.track == "troubleshoot" and not self.playbook_saved:
            lines.append("If the problem is solved and verified, first save what you learned with save_playbook "
                         "(symptom, cause, fix, how it was verified, what was misleading).")
        lines.append("Keep it short. Never claim something you didn't observe.)")
        return "\n".join(lines)

    def asks_user(self, text):
        return bool(_ASK.search((text or "").strip()[-400:]))


def expect_ok(expect, code, out):
    """exit0 | exit:N | contains:TEXT | not:TEXT | regex:RE | <N, <=N, >N, >=N, ==N (first number in the output)."""
    e = (expect or "exit0").strip()
    if e in ("exit0", "ok", ""):
        return code == 0
    if e.startswith("exit:"):
        return str(code) == e[5:].strip()
    if e.startswith("contains:"):
        want = e[9:].strip().lower()
        return want in out.lower() or bool(_norm(want)) and _norm(want) in _norm(out)
    if e.startswith("not:"):
        return e[4:].strip().lower() not in out.lower()
    if e.startswith("regex:"):
        return bool(re.search(e[6:].strip(), out))
    m = re.match(r"^(<=|>=|==|<|>)\s*(-?\d+(?:\.\d+)?)", e)
    if m:
        n = re.search(r"-?\d+(?:\.\d+)?", out)
        if not n:
            return False
        a, b = float(n.group(0)), float(m.group(2))
        return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b, "==": a == b}[m.group(1)]
    return e.lower() in out.lower() or bool(_norm(e)) and _norm(e) in _norm(out)


def _norm(t):
    """Compare text ignoring case, spaces and punctuation: 'nonblank' matches '23/23 non-blank'."""
    return re.sub(r"[\W_]+", "", t.lower())
