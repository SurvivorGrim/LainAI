"""What Lain learns, kept in the vault so it survives sessions without retraining the model:

  playbooks  - resolved problems: symptom -> root cause -> fix -> how it was verified -> what misled.
               Curated ACE-style: small incremental updates, near-duplicates merged, old unused ones pruned.
  knowledge  - topic files ("dossiers"): domain facts with their sources, e.g. knowledge/openrgb.md.
  lessons    - rules about Lain's OWN mistakes ("SDK objects are snapshots"), only active once the user
               approves them; loaded only when relevant to the task.

Everything is searched with a small pure-Python BM25 index (offline, no dependencies); with the search helper
models on the drive (retrieval.py) also by meaning, and every candidate is checked by a reranker."""
import datetime
import json
import math
import os
import re

_WORD = re.compile(r"[a-z0-9][a-z0-9._+-]{1,}")
_STOP = set("the a an and or of to in on for with is are was were be been it this that from by as at not no "
            "but if then so do does did done can could should would will just into than too very my your our "
            "their its i you we they he she them me us".split())


def overlap(a, b):
    return len(set(words(a)) & set(words(b)))


def words(text):
    return [w for w in _WORD.findall((text or "").lower()) if w not in _STOP]


class BM25:
    def __init__(self, docs, k1=1.4, b=0.75):
        self.docs = [words(d) for d in docs]
        self.k1, self.b = k1, b
        self.avg = sum(map(len, self.docs)) / max(1, len(self.docs))
        self.df = {}
        for d in self.docs:
            for w in set(d):
                self.df[w] = self.df.get(w, 0) + 1

    def scores(self, query):
        q = words(query)
        n = len(self.docs)
        out = []
        for d in self.docs:
            if not d:
                out.append(0.0)
                continue
            tf, s = {}, 0.0
            for w in d:
                tf[w] = tf.get(w, 0) + 1
            for w in q:
                if w in tf:
                    idf = math.log(1 + (n - self.df[w] + 0.5) / (self.df[w] + 0.5))
                    s += idf * tf[w] * (self.k1 + 1) / (tf[w] + self.k1 * (1 - self.b + self.b * len(d) / self.avg))
            out.append(s)
        return out


# ---------------------------------------------------------------------- privacy scrubber for web queries
def scrub(query, user="", host=""):
    """Remove personal details before a query leaves the machine: user and host names, home paths, IP and
    MAC addresses, serial-looking strings, e-mail addresses."""
    q = query or ""
    for secret in {user, host, os.path.basename(os.path.expanduser("~"))} - {""}:
        if len(secret) >= 3:
            q = re.sub(re.escape(secret), "", q, flags=re.I)
    q = re.sub(r"(/home/|/Users/|C:\\Users\\)[^\s/\\]+", " ", q)
    q = re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", " ", q)
    q = re.sub(r"\b([0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", " ", q, flags=re.I)
    q = re.sub(r"\S+@\S+\.\w+", " ", q)
    q = re.sub(r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9-]{10,}\b", " ", q)      # serial numbers
    return re.sub(r"\s+", " ", q).strip()


class Knowledge:
    MAX_PLAYBOOKS = 300

    def __init__(self, store_dir):
        self.dir = store_dir
        self.kdir = os.path.join(store_dir, "topics")
        os.makedirs(self.kdir, exist_ok=True)
        self.pb_file = os.path.join(store_dir, "playbooks.json")
        self.lessons_file = os.path.join(store_dir, "lessons.json")
        self.retriever = None      # retrieval.Retriever: search by meaning (optional; keyword search without it)

    # ------------------------------------------------------------------ storage helpers
    def _load(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def _save(self, path, data):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, path)

    def _rank(self, query, docs, k, kw_hits, kind="task"):
        """Indexes of docs that match query, best first: by meaning + reranker when available, else kw_hits()."""
        if self.retriever and self.retriever.available():
            try:
                return self.retriever.rank(query, docs, BM25(docs).scores(query), k, kw_hits, kind)
            except Exception:
                pass
        return kw_hits()

    # ------------------------------------------------------------------ playbooks
    def add_playbook(self, pb):
        """pb: {title, symptom, cause, fix, verify, misleading, tags}. Merges into a near-duplicate instead of
        piling up (ACE: incremental deltas, not rewrites)."""
        need = ("symptom", "cause", "fix")
        if not all(str(pb.get(k, "")).strip() for k in need):
            return "Error: a playbook needs symptom, cause and fix."
        pbs = self._load(self.pb_file)
        text = " ".join(str(pb.get(k, "")) for k in ("title", "symptom", "cause"))
        if pbs:
            sc = BM25([" ".join(str(p.get(k, "")) for k in ("title", "symptom", "cause")) for p in pbs]).scores(text)
            best = max(range(len(pbs)), key=lambda i: sc[i])
            a, b = set(words(text)), set(words(" ".join(str(pbs[best].get(k, "")) for k in ("title", "symptom", "cause"))))
            if a and len(a & b) / len(a | b) > 0.6:
                old = pbs[best]
                for k in ("fix", "verify", "misleading"):
                    if pb.get(k) and pb[k] not in str(old.get(k, "")):
                        old[k] = (str(old.get(k, "")) + " | " + str(pb[k])).strip(" |")[:1200]
                old["seen"] = old.get("seen", 1) + 1
                old["updated"] = datetime.date.today().isoformat()
                self._save(self.pb_file, pbs)
                return "Merged into existing playbook: %s (seen %d times)" % (old.get("title", "?"), old["seen"])
        pb = {k: str(pb.get(k, ""))[:1200] for k in ("title", "symptom", "cause", "fix", "verify", "misleading")}
        pb.update(tags=[str(t)[:30] for t in (pb.get("tags") or [])][:8], seen=1, used=0,
                  created=datetime.date.today().isoformat(), updated=datetime.date.today().isoformat())
        pbs.append(pb)
        if len(pbs) > self.MAX_PLAYBOOKS:            # prune: least seen/used and oldest go first
            pbs.sort(key=lambda p: (p.get("seen", 1) + 2 * p.get("used", 0), p.get("updated", "")))
            pbs = pbs[len(pbs) - self.MAX_PLAYBOOKS:]
        self._save(self.pb_file, pbs)
        return "Saved playbook: %s" % (pb["title"] or pb["symptom"][:60])

    def relevant_playbooks(self, query, k=3, min_score=2.0):
        pbs = self._load(self.pb_file)
        if not pbs:
            return []
        docs = [" ".join(str(p.get(x, "")) for x in ("title", "symptom", "cause", "fix")) + " " + " ".join(p.get("tags", []))
                for p in pbs]

        def kw():
            sc = BM25(docs).scores(query)
            order = sorted(range(len(pbs)), key=lambda i: -sc[i])
            # BM25 scores are tiny in a small collection, so also require real word overlap with the task
            return [i for i in order[:k] if sc[i] > 0 and overlap(query, docs[i]) >= 2]
        hits = [pbs[i] for i in self._rank(query, docs, k, kw, "problem")]
        if hits:
            for p in hits:
                p["used"] = p.get("used", 0) + 1
            self._save(self.pb_file, pbs)
        return hits

    @staticmethod
    def format_playbook(p):
        return ("- %s\n  symptom: %s\n  cause: %s\n  fix: %s%s%s" % (
            p.get("title") or p.get("symptom", "")[:60], p.get("symptom", ""), p.get("cause", ""), p.get("fix", ""),
            "\n  verified by: " + p["verify"] if p.get("verify") else "",
            "\n  misleading: " + p["misleading"] if p.get("misleading") else ""))

    # ------------------------------------------------------------------ topic knowledge (dossiers)
    def _topic_file(self, topic):
        return os.path.join(self.kdir, re.sub(r"[^\w.-]+", "-", topic.lower()).strip("-")[:60] + ".md")

    def learn(self, topic, fact, source=""):
        topic, fact = str(topic or "").strip(), " ".join(str(fact or "").split())
        if not topic or len(fact) < 10:
            return "Error: give a topic and a fact (at least a sentence)."
        p = self._topic_file(topic)
        existing = open(p, encoding="utf-8").read() if os.path.exists(p) else "# %s\n" % topic
        if fact.lower()[:80] in existing.lower():
            return "Already known."
        line = "- [%s] %s%s\n" % (datetime.date.today().isoformat(), fact[:1500], "  (source: %s)" % source if source else "")
        with open(p, "w", encoding="utf-8") as f:
            f.write(existing + line)
        return "Learned (%s): %s" % (topic, fact[:120])

    def topics(self):
        try:
            return sorted(f[:-3] for f in os.listdir(self.kdir) if f.endswith(".md"))
        except OSError:
            return []

    def search_knowledge(self, query, k=8):
        lines = []
        for t in self.topics():
            for l in open(os.path.join(self.kdir, t + ".md"), encoding="utf-8"):
                if l.startswith("- "):
                    lines.append((t, l.strip()))
        if not lines:
            return []
        docs = [t + " " + l for t, l in lines]

        def kw():
            sc = BM25(docs).scores(query)
            order = sorted(range(len(lines)), key=lambda i: -sc[i])
            return [i for i in order[:k] if sc[i] > 0 and overlap(query, docs[i]) >= 2]
        return [lines[i] for i in self._rank(query, docs, k, kw)]

    # ------------------------------------------------------------------ lessons (need the user's approval)
    def propose_lesson(self, rule, why, tags=()):
        ls = self._load(self.lessons_file)
        ls.append({"rule": str(rule)[:400], "why": str(why)[:400], "tags": list(tags)[:6], "approved": None,
                   "date": datetime.date.today().isoformat()})
        self._save(self.lessons_file, ls)
        return len(ls) - 1

    def set_lesson(self, i, approved):
        ls = self._load(self.lessons_file)
        if 0 <= i < len(ls):
            ls[i]["approved"] = approved
            self._save(self.lessons_file, ls)

    def lessons(self, pending=False):
        ls = self._load(self.lessons_file)
        return [(i, l) for i, l in enumerate(ls) if (l.get("approved") is None if pending else l.get("approved") is True)]

    def relevant_lessons(self, query, k=5):
        ap = self.lessons()
        if not ap:
            return []
        docs = [l["rule"] + " " + l.get("why", "") + " " + " ".join(l.get("tags", [])) for _, l in ap]

        def kw():
            sc = BM25(docs).scores(query)
            order = sorted(range(len(ap)), key=lambda i: -sc[i])
            return [i for i in order[:k] if sc[i] > 0 and overlap(query, ap[i][1]["rule"] + " " + " ".join(ap[i][1].get("tags", []))) >= 1]
        hits = [ap[i][1]["rule"] for i in self._rank(query, docs, k, kw)]
        # lessons without tags are general: always include up to 3 of them
        general = [l["rule"] for _, l in ap if not l.get("tags")][:3]
        return list(dict.fromkeys(hits + general))[:k + 3]

    def context_for(self, query):
        """Text block for the model at the start of a task: matching playbooks, topic facts and lessons."""
        out = []
        pbs = self.relevant_playbooks(query)
        if pbs:
            out.append("Playbooks from problems you solved before (check whether they really match - same symptom "
                       "is not proof of the same cause):\n" + "\n".join(self.format_playbook(p) for p in pbs))
        kn = self.search_knowledge(query)
        if kn:
            out.append("Your topic knowledge that may apply:\n" + "\n".join("[%s] %s" % (t, l[2:]) for t, l in kn))
        ls = self.relevant_lessons(query)
        if ls:
            out.append("Lessons the user approved from your earlier mistakes:\n" + "\n".join("- " + l for l in ls))
        return "\n\n".join(out)
