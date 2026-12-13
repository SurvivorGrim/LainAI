"""Search by meaning for what Lain has learned (playbooks, topic knowledge, lessons). Two small helper models run
on the CPU in their own llama-server, started only when needed (the graphics card stays with the chat model):

  embedder  EmbeddingGemma-300M: turns each text into a vector, so 'fans spin up at night' finds a playbook
            titled 'cooling curve too aggressive after resume' even with no words in common (recall)
  reranker  Qwen3-Reranker-0.6B: reads the question next to each candidate and scores 0-1 how well it really
            answers it, so near-misses that only share words are dropped (precision)

Both are optional: with neither, keyword search (BM25) works as before."""
import hashlib
import json
import math
import os
import secrets
import subprocess
import time
import urllib.request

from . import ui
from .engine import _free_port, detached, IS_WIN

HELPER_DIR = os.path.join("models", "helpers")
HELPERS = {
    "embed": {"repo": "ggml-org/embeddinggemma-300M-GGUF", "file": "embeddinggemma-300M-Q8_0.gguf",
              "args": ["--embedding", "--pooling", "mean", "-c", "2048", "-ub", "2048", "-b", "2048"]},
    "rerank": {"repo": "ggml-org/Qwen3-Reranker-0.6B-Q8_0-GGUF", "file": "qwen3-reranker-0.6b-q8_0.gguf",
               "args": ["--reranking", "-c", "8192", "-ub", "8192", "-b", "8192"]},
}
DIMS = 256              # EmbeddingGemma vectors are trained to be cut to 256 numbers (small cache, same ranking)
RERANK_MIN = 0.02       # reranker score a candidate needs to count as relevant. The reranker is only sure of real
                        # matches when the query says what kind of match is wanted (INSTRUCT): measured matches
                        # 0.03-0.95, unrelated notes <= 0.006
INSTRUCT = {"problem": "Find saved notes about the same problem (same symptom, same likely cause) as:",
            "task": "Find saved facts or rules that apply to this task:"}
COSINE_MIN = 0.45       # without a reranker: how similar a text must be to count


def helper_path(root, kind):
    return os.path.join(root, HELPER_DIR, HELPERS[kind]["file"])


def missing(root):
    return [k for k in HELPERS if not os.path.exists(helper_path(root, k))]


class _Server:
    """One helper llama-server on the CPU, started on first use."""

    def __init__(self, exe, model, args, scratch, kind):
        self.exe, self.model, self.args, self.kind = exe, model, args, kind
        self.scratch = scratch
        self.proc, self.failed = None, False
        self.port, self.key = _free_port(), secrets.token_urlsafe(24)

    def _start(self):
        threads = max(2, (os.cpu_count() or 4) // 2)
        env = dict(os.environ)
        if not IS_WIN:
            env["LD_LIBRARY_PATH"] = os.path.dirname(self.exe) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        log = open(os.path.join(self.scratch, "helper-%s.log" % self.kind), "w")
        self.proc = subprocess.Popen([self.exe, "-m", self.model, "--host", "127.0.0.1", "--port", str(self.port),
                                      "--api-key", self.key, "-ngl", "0", "-t", str(threads), "--no-webui"] + self.args,
                                     stdout=log, stderr=subprocess.STDOUT, env=env, cwd=os.path.dirname(self.exe),
                                     **detached())
        t0 = time.time()
        with ui.Spinner("loading the %s helper (CPU)" % ("search" if self.kind == "embed" else "ranking")):
            while time.time() - t0 < 90:
                if self.proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen("http://127.0.0.1:%d/health" % self.port, timeout=1) as r:
                        if r.status == 200:
                            return True
                except OSError:
                    pass
                time.sleep(0.3)
        self.stop()
        self.failed = True
        return False

    def post(self, path, body, timeout=120):
        if self.failed:
            return None
        if not (self.proc and self.proc.poll() is None) and not self._start():
            return None
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except (OSError, ValueError):
            return None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _norm(v):
    v = v[:DIMS]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))


class Retriever:
    def __init__(self, root, engine_exe, scratch, cache_file):
        self.embedder = self.reranker = None
        if os.path.exists(helper_path(root, "embed")):
            self.embedder = _Server(engine_exe, helper_path(root, "embed"), HELPERS["embed"]["args"], scratch, "embed")
        if os.path.exists(helper_path(root, "rerank")):
            self.reranker = _Server(engine_exe, helper_path(root, "rerank"), HELPERS["rerank"]["args"], scratch, "rerank")
        self.cache_file = cache_file
        self._cache = None

    def available(self):
        return bool((self.embedder and not self.embedder.failed) or (self.reranker and not self.reranker.failed))

    # ------------------------------------------------------------------ embeddings (cached in the vault)
    def _load(self):
        if self._cache is None:
            try:
                self._cache = json.load(open(self.cache_file, encoding="utf-8"))
            except (OSError, ValueError):
                self._cache = {}
        return self._cache

    def _save(self):
        tmp = self.cache_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._cache, f, separators=(",", ":"))
        os.replace(tmp, self.cache_file)

    def embed(self, texts, query=False):
        """Vectors for texts (None when the embedder isn't available). Documents are cached by content hash."""
        if not self.embedder or self.embedder.failed:
            return None
        fmt = (lambda t: "task: search result | query: " + t) if query else (lambda t: "title: none | text: " + t)
        cache = {} if query else self._load()
        keys = [hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()[:20] for t in texts]
        todo = [i for i, k in enumerate(keys) if k not in cache]
        for s in range(0, len(todo), 32):
            batch = todo[s:s + 32]
            r = self.embedder.post("/v1/embeddings", {"input": [fmt(texts[i])[:6000] for i in batch], "model": "embed"})
            if not r or "data" not in r:
                return None
            for i, d in zip(batch, sorted(r["data"], key=lambda d: d.get("index", 0))):
                cache[keys[i]] = [round(x, 4) for x in _norm(d["embedding"])]
        if todo and not query:
            live = set(keys)
            if len(cache) > 4 * len(live) + 500:          # forget texts that no longer exist
                for k in [k for k in cache if k not in live]:
                    del cache[k]
            self._save()
        return [cache[k] for k in keys]

    # ------------------------------------------------------------------ reranking
    def rerank(self, query, docs):
        """Scores 0-1 per doc (None when the reranker isn't available)."""
        if not self.reranker or self.reranker.failed or not docs:
            return None
        r = self.reranker.post("/v1/rerank", {"model": "rerank", "query": query,
                                               "documents": [d[:3000] for d in docs], "top_n": len(docs)})
        if not r or "results" not in r:
            return None
        out = [0.0] * len(docs)
        for x in r["results"]:
            out[x["index"]] = float(x.get("relevance_score", 0.0))
        return out

    def rank(self, query, docs, bm25, k, fallback, kind="task"):
        """Indexes of the docs that really match query, best first. bm25: keyword scores per doc. fallback():
        the plain keyword result, used when the helpers can't run."""
        if not docs:
            return []
        by_kw = [i for i in sorted(range(len(docs)), key=lambda i: -bm25[i]) if bm25[i] > 0][:20]
        cand = list(by_kw)
        sims = None
        qv = self.embed([query], query=True)
        if qv:
            dv = self.embed(docs)
            if dv:
                sims = [cosine(qv[0], v) for v in dv]
                for i in sorted(range(len(docs)), key=lambda i: -sims[i])[:20]:
                    if i not in cand:
                        cand.append(i)
        if not cand:
            return []
        scores = self.rerank(INSTRUCT[kind] + " " + query, [docs[i] for i in cand])
        if scores:
            hits = sorted(((s, i) for s, i in zip(scores, cand) if s >= RERANK_MIN), reverse=True)
            return [i for _, i in hits[:k]]
        if sims:
            hits = sorted(((sims[i], i) for i in cand if sims[i] >= COSINE_MIN), reverse=True)
            keep = [i for _, i in hits[:k]]
            return keep + [i for i in fallback() if i not in keep][:max(0, k - len(keep))]
        return fallback()

    def stop(self):
        for s in (self.embedder, self.reranker):
            if s:
                s.stop()
