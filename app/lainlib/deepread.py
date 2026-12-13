"""Read inputs far bigger than the context window (big logs, whole folders, long documents) without losing
the details: the app cuts the text into parts that fit, the model reads each part with a FRESH context and
writes down only what bears on the question (with file:line labels), then the notes are combined - again in
fresh contexts, recursively if they're still too big - into one answer. Based on the recursive / map-reduce
long-context approach: no part of the text competes with the conversation for room, and the conversation
only gets the distilled result."""
import fnmatch
import os
import re

MAX_LINE = 500             # characters kept per line (minified files, base64 blobs)
MAX_FILE = 64 * 2**20      # bytes read from one file
TEXTS = re.compile(r"\.(log|txt|md|rst|json|ya?ml|toml|ini|conf|cfg|csv|tsv|xml|html?|py|sh|bash|ps1|js|ts|tsx|jsx|"
                   r"c|h|cc|cpp|hpp|rs|go|java|kt|cs|rb|php|lua|sql|service|timer|socket|desktop|env|tf|gradle|"
                   r"cmake|mk|nix|vue|svelte|css|scss|srt|vtt)$|(^|/)(Makefile|Dockerfile|README|LICENSE|[^/.]+)$", re.I)
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache", ".mypy_cache", "target", "dist", "build"}


def _is_text(data):
    return b"\0" not in data[:8000]


def gather_paths(root, glob="", max_bytes=96 * 2**20):
    """[(label, text)] for a file or every text file under a folder (sorted, skipped: binaries, vendored folders)."""
    out, total = [], 0
    if os.path.isfile(root):
        files = [(root, os.path.basename(root))]
    else:
        files = []
        for dp, dns, fns in os.walk(root):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
            for fn in sorted(fns):
                rel = os.path.relpath(os.path.join(dp, fn), root)
                if glob and not (fnmatch.fnmatch(fn, glob) or fnmatch.fnmatch(rel, glob)):
                    continue
                if not glob and not TEXTS.search(rel.replace(os.sep, "/")):
                    continue
                files.append((os.path.join(dp, fn), rel))
    for path, label in files:
        if total >= max_bytes:
            out.append((label, None))           # not read: over the budget
            continue
        try:
            with open(path, "rb") as f:
                data = f.read(min(MAX_FILE, max_bytes - total))
        except OSError:
            continue
        if not _is_text(data):
            continue
        total += len(data)
        out.append((label, data.decode("utf-8", "replace")))
    return out


def number(items):
    """[(label, text)] -> list of labelled lines 'label:N| text'."""
    lines = []
    for label, text in items:
        if text is None:
            continue
        for i, l in enumerate(text.splitlines(), 1):
            if len(l) > MAX_LINE:
                l = l[:MAX_LINE] + " [...%d more chars]" % (len(l) - MAX_LINE)
            lines.append("%s:%d| %s" % (label, i, l))
    return lines


def split(lines, part_chars):
    """Cut labelled lines into parts of at most part_chars characters (never inside a line)."""
    parts, cur, size = [], [], 0
    for l in lines:
        if cur and size + len(l) + 1 > part_chars:
            parts.append(cur)
            cur, size = [], 0
        cur.append(l)
        size += len(l) + 1
    if cur:
        parts.append(cur)
    return parts


def _span(part):
    a, b = part[0].split("|", 1)[0], part[-1].split("|", 1)[0]
    fa, _, la = a.rpartition(":")
    fb, _, lb = b.rpartition(":")
    return "%s lines %s-%s" % (fa, la, lb) if fa == fb else "%s:%s to %s:%s" % (fa, la, fb, lb)


MAP_SYSTEM = ("You read ONE part of a much larger text for someone who can't see it. Extract only what helps answer "
              "their question - nothing else. Every line of the text starts with its label (file:line|). Copy that "
              "label and the exact words for each point; never invent a label. If nothing in this part is relevant, "
              "answer exactly NONE.")
REDUCE_SYSTEM = ("You merge notes that several readers took from different parts of a large text. Keep every concrete "
                 "detail that bears on the question - labels (file:line), exact quotes, numbers, times, counts - "
                 "drop repeats and anything irrelevant. Never add facts that aren't in the notes.")


def map_prompt(question, part, i, n):
    return [{"role": "system", "content": MAP_SYSTEM},
            {"role": "user", "content": "Question: %s\n\nPart %d of %d (%s):\n<<<\n%s\n>>>\n\nList what in this part bears "
             "on the question: at most 12 short bullets, each '- LABEL: what it shows \"exact words\"'. If the question "
             "asks how often or when, give counts and first/last times seen in this part. Answer NONE if nothing here "
             "is relevant." % (question, i, n, _span(part), "\n".join(part))}]


def reduce_prompt(question, notes, final, coverage):
    body = "\n\n".join(notes)
    if final:
        ask = ("Answer the question from these notes. Cite the labels (file:line) for each claim. Say plainly what the "
               "notes do NOT show (missing evidence is a finding too). Coverage: %s. Be concise: at most 350 words." % coverage)
    else:
        ask = "Merge these notes into one list (at most 30 bullets), keeping labels and exact quotes."
    return [{"role": "system", "content": REDUCE_SYSTEM},
            {"role": "user", "content": "Question: %s\n\nNotes:\n%s\n\n%s" % (question, body, ask)}]


def run(question, lines, ask, part_chars, max_parts=24, say=print):
    """ask(messages, final) -> text or None. Returns (answer, notes, stats)."""
    if not lines:
        return "There was no text to read.", [], {"parts": 0, "read": 0, "relevant": 0, "lines": 0, "coverage": "empty"}
    parts = split(lines, part_chars)
    i, skipped = 0, max(0, len(parts) - max_parts)
    parts = parts[:max_parts]
    notes, n = [], len(parts)
    stopped = False
    for i, p in enumerate(parts, 1):
        say("part %d/%d  %s" % (i, n, _span(p)))
        try:
            r = ask(map_prompt(question, p, i, n), False)
        except KeyboardInterrupt:
            stopped = True
            break
        r = (r or "").strip()
        if r and not re.fullmatch(r"(?i)\W*none\W*", r):
            notes.append("[part %d: %s]\n%s" % (i, _span(p), r))
    read = i if not stopped else i - 1
    coverage = "read %d of %d parts%s%s" % (read, n + skipped, " (stopped by the user)" if stopped else "",
                                            " - the rest was over the limit (raise max_parts or narrow the input)" if skipped else "")
    stats = {"parts": n + skipped, "read": read, "relevant": len(notes), "lines": len(lines), "coverage": coverage}
    if not notes:
        return "Nothing in the text bears on the question (%s)." % coverage, [], stats
    # combine: merge groups of notes until they fit in one prompt, then answer
    work = notes
    rounds = 0
    while sum(len(x) for x in work) > part_chars and len(work) > 1 and rounds < 4:
        rounds += 1
        groups = split(work, part_chars)
        say("combining notes: %d groups" % len(groups))
        merged = []
        for g in groups:
            try:
                merged.append((ask(reduce_prompt(question, g, False, coverage), False) or "").strip() or "\n".join(g))
            except KeyboardInterrupt:
                merged.append("\n".join(g))
        work = merged
    say("writing the answer")
    try:
        answer = (ask(reduce_prompt(question, work, True, coverage), True) or "").strip()
    except KeyboardInterrupt:
        answer = ""
    return answer or "(no combined answer - see the notes)", notes, stats
