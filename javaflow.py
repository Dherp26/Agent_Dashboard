# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Java method extraction and call-chain building for the PR review page.

Heuristic, not a compiler: methods are found by brace structure, calls are
matched by method name (plus receiver when it is `this`/absent). Reflection,
method references and lambdas passed around can be missed.
"""
import re

KEYWORDS = {
    "if", "for", "while", "switch", "catch", "synchronized", "return", "new",
    "else", "try", "do", "super", "this", "assert", "throw", "case", "class",
    "interface", "enum", "record", "yield", "instanceof",
}
TYPE_DECL = re.compile(r"\b(class|interface|enum|record)\s+\w+")
ANON_CLASS = re.compile(r"\bnew\s+[\w.<>?, ]+\s*\([^()]*\)\s*$", re.S)
CALL = re.compile(r"(?:(\w+)\s*\.\s*)?\b([A-Za-z_]\w*)\s*\(")
MAPPING = re.compile(
    r"@(Get|Post|Put|Delete|Patch|Request)Mapping\s*(?:\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*\"([^\"]*)\")?")


def strip_java(src):
    """Blank out comments and string/char literals, keeping offsets and newlines."""
    out = list(src)
    i, n = 0, len(src)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = src[i]
        if src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif src.startswith('"""', i):
            j = src.find('"""', i + 3)
            j = n if j < 0 else j + 3
            blank(i + 1, j - 1)
            i = j
        elif c in "\"'":
            j = i + 1
            while j < n and src[j] != c and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            j = min(j + 1, n)
            blank(i + 1, j - 1)
            i = j
        else:
            i += 1
    return "".join(out)


def _line_starts(text):
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())
    return starts


def _line_of(starts, pos):
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _method_header(seg):
    """If seg (text before a '{') ends in a method signature, return (name, offset of name)."""
    s = seg.rstrip()
    s = re.sub(r"\bthrows\s+[\w.,\s<>]+$", "", s).rstrip()
    if not s.endswith(")"):
        return None
    depth, k = 0, len(s) - 1
    while k >= 0:
        if s[k] == ")":
            depth += 1
        elif s[k] == "(":
            depth -= 1
            if depth == 0:
                break
        k -= 1
    if k < 0:
        return None
    m = re.search(r"([A-Za-z_]\w*)\s*$", s[:k])
    if not m:
        return None
    name = m.group(1)
    if name in KEYWORDS:
        return None
    before = s[:m.start()].rstrip()
    if not before or before[-1] in "@.=,(":
        return None
    prev_word = re.search(r"(\w+)\s*$", before)
    if prev_word and prev_word.group(1) in KEYWORDS:
        return None
    if not (before[-1].isalnum() or before[-1] in "_>]$"):
        return None
    return name, m.start()


def extract_methods(src, path):
    """Return method dicts: name, cls, start, end (1-based, start includes javadoc/annotations), body."""
    text = strip_java(src)
    starts = _line_starts(text)
    cls = re.sub(r"\.java$", "", path.rsplit("/", 1)[-1])
    class_mapping = ""
    stack, methods = [], []
    seg_start = 0
    for i, c in enumerate(text):
        if c == "{":
            seg = text[seg_start:i]
            kind = "other"
            top = stack[-1][0] if stack else None
            if TYPE_DECL.search(seg) or (top in (None, "type") and ANON_CLASS.search(seg)):
                kind = "type"
                if not class_mapping:
                    raw = src[seg_start:i]
                    mm = re.search(r"@RequestMapping\s*\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*\"([^\"]*)\"", raw)
                    if mm:
                        class_mapping = mm.group(1)
            elif top == "type":
                hdr = _method_header(seg)
                if hdr:
                    kind = "method"
                    first = seg_start + (len(seg) - len(seg.lstrip()))
                    stack.append((kind, i, hdr[0], first))
                    seg_start = i + 1
                    continue
            stack.append((kind, i, None, None))
            seg_start = i + 1
        elif c == "}":
            if stack:
                kind, open_pos, name, first = stack.pop()
                if kind == "method":
                    start_line = _line_of(starts, first)
                    end_line = _line_of(starts, i)
                    methods.append({
                        "name": name, "cls": cls, "path": path,
                        "sigStart": start_line, "start": start_line, "end": end_line,
                        "bodyText": text[open_pos:i + 1],
                        "header": src[first:open_pos],
                    })
            seg_start = i + 1
        elif c == ";":
            seg_start = i + 1
    lines = src.split("\n")
    for m in methods:
        # pull preceding javadoc / comment lines into the displayed range
        s = m["start"] - 1
        while s - 1 >= 0 and re.match(r"\s*(/\*\*|/\*|\*|//|\*/)", lines[s - 1]):
            s -= 1
        m["start"] = s + 1
        mm = MAPPING.search(m["header"])
        if mm:
            verb = mm.group(1).upper()
            verb = "ANY" if verb == "REQUEST" else verb
            m["route"] = f"{verb} {(class_mapping + (mm.group(2) or '')) or '/'}"
    return methods


def build_flow(files, test_texts):
    """files: list of {path, headSrc, rows}; rows are full-file diff rows with n (new line) and t.

    Returns {"methods": [...], "chains": [tree...]}.
    """
    changed = []
    for f in files:
        rows = f["rows"]
        added = {r["n"] for r in rows if r["t"] == "+"}
        removed_anchor = [r["a"] for r in rows if r["t"] == "-"]
        for m in extract_methods(f["headSrc"], f["path"]):
            rng = range(m["start"], m["end"] + 1)
            add_in = sum(1 for n in rng if n in added)
            rem_in = sum(1 for a in removed_anchor if m["start"] <= a <= m["end"])
            if not add_in and not rem_in:
                continue
            body_lines = m["end"] - m["sigStart"] + 1
            sig_added = all(n in added for n in range(m["sigStart"], m["end"] + 1))
            m["status"] = "NEW" if sig_added and not rem_in else "CHANGED"
            m["plus"], m["minus"] = add_in, rem_in
            m["id"] = f"{m['path']}#{m['name']}@{m['sigStart']}"
            m["rows"] = [r for r in rows if (r["t"] != "-" and m["start"] <= r["n"] <= m["end"])
                         or (r["t"] == "-" and m["start"] <= r["a"] <= m["end"])]
            m["lines"] = body_lines
            changed.append(m)

    by_name = {}
    for m in changed:
        by_name.setdefault(m["name"], []).append(m)

    edges = {m["id"]: [] for m in changed}
    incoming = {m["id"]: 0 for m in changed}
    for m in changed:
        seen = set()
        for cm in CALL.finditer(m["bodyText"]):
            recv, name = cm.group(1), cm.group(2)
            if name in KEYWORDS or name not in by_name:
                continue
            targets = [t for t in by_name[name] if t["id"] != m["id"]]
            if recv in (None, "this"):
                same = [t for t in targets if t["cls"] == m["cls"]]
                targets = same or targets
            for t in targets:
                if t["id"] not in seen:
                    seen.add(t["id"])
                    edges[m["id"]].append(t["id"])
                    incoming[t["id"]] += 1

    tested = set()
    for m in changed:
        pat = re.compile(r"\b" + re.escape(m["name"]) + r"\s*\(")
        if any(pat.search(t) for t in test_texts):
            tested.add(m["id"])

    index = {m["id"]: m for m in changed}

    def is_entry(m):
        return m["cls"].endswith("Controller") or "/api/" in m["path"] or m["cls"].endswith(("EventHandler", "Listener", "ListenerService"))

    roots = [m for m in changed if incoming[m["id"]] == 0]
    roots.sort(key=lambda m: (not is_entry(m), m["path"], m["sigStart"]))

    def tree(mid, path):
        kids = [tree(k, path | {k}) for k in edges[mid] if k not in path]
        return {"id": mid, "children": kids}

    chains, covered = [], set()

    def mark(t):
        covered.add(t["id"])
        for k in t["children"]:
            mark(k)

    for r in roots:
        t = tree(r["id"], {r["id"]})
        mark(t)
        chains.append(t)
    for m in changed:  # members of pure cycles
        if m["id"] not in covered:
            t = tree(m["id"], {m["id"]})
            mark(t)
            chains.append(t)

    methods = []
    for m in changed:
        methods.append({k: m[k] for k in ("id", "name", "cls", "path", "start", "end", "sigStart", "status",
                                          "plus", "minus", "rows")}
                       | {"route": m.get("route"), "tested": m["id"] in tested})
    return {"methods": methods, "chains": chains, "edgeCount": sum(len(v) for v in edges.values())}
