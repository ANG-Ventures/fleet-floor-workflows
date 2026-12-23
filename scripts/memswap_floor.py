#!/usr/bin/env python3
"""memswap-floor: a memory-capped container must not swap (--memory-swap equal to --memory).

Card t_8e93cc50, incident t_98d73625 / t_909b91c8: CyberGym task sandboxes ran `docker run --memory 16g` with no
`--memory-swap`. Docker then lets each container use ANOTHER 16 GiB of swap, so a handful of sandboxes filled
ci-box's shared 16 GiB swap and a looping compile drew 508 OOM kills in 2 h.

Checks (per file; "near" = within --window lines):
  memswap_missing  a memory cap with no swap cap near it:
                     `--memory X` / `--memory=X` / `-m X` in a `docker|podman|nerdctl run|create` argv
                     (shell, Python/JS list argv, f-strings), or `mem_limit: X` (compose, docker-py kwarg)
  memswap_unequal  the swap cap near it is not the same value (a different size, a different variable, or -1)
Fix: give the container `--memory-swap` equal to `--memory` (compose / docker-py: `memswap_limit` equal to
`mem_limit`). Equal means no swap: the cap is a hard RAM cap and the kernel OOM-kills inside the container.
Values compare as sizes when both are literals (1g == 1024m), else as text with quotes and ${} stripped, so
`"--memory", SANDBOX_MEMORY, "--memory-swap", SANDBOX_MEMORY` passes. `-m` counts only when its value is a size
literal or a name containing "mem" (`python -m pkg` inside a container command is not a memory cap).

Allowlist: `.memswap-floor-allow` at the scanned root (and/or --allow-text), one entry per line:
    <path-glob> <check|*> <reason, >= 10 chars>
An entry with no reason FAILs (allowlist_bad); an entry that suppresses nothing WARNs (allowlist_stale).

--pr-head SHA (opt-in, `changed-only` in the workflow): on a pull_request merge commit, scan only the files the PR
adds or changes. The rule lives within one file, so a file the PR left alone cannot gain a finding. The whole tree is
scanned as before when the changed-file list cannot be read, or when the PR edits the allowlist or a workflow that
calls memswap-floor (see pr_files).

Exit 1 on any FAIL. Stdlib only. Keep byte-identical with the copy embedded in
.github/workflows/memswap-floor.yml (tests/test_memswap_floor.py enforces it).
"""
import argparse
import fnmatch
import io
import os
import re
import subprocess
import sys
import tokenize

ALLOW_FILE = ".memswap-floor-allow"
CHECKS = ("memswap_missing", "memswap_unequal")
SUFFIXES = {".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".yml", ".yaml", ".service",
            ".mk"}
NAMES = {"Makefile", "makefile", "GNUmakefile", "Justfile", "justfile"}
PRUNE = {".git", "node_modules", "vendor", "dist", "build", ".venv", "venv", "__pycache__", ".tox",
         ".mypy_cache", ".pytest_cache", ".worktrees"}
MAX_BYTES = 2_000_000

_Q = "[\"'`]"
_SEP = r"(?:=|" + _Q + r"?\s*,\s*|[ \t]+(?:\\\n[ \t]*)?)"
# a value: one quoted string, or a bare run that keeps whole `[...]` / `{...}` / `(...)` / `$(...)` groups and a
# prefixed string (cfg["ram"], {n}m, ${MEM:-1g}, $(ram_limit), str(ram), f"{ram}g"); a value inside a %-formatted
# flag string keeps its operand (`"--memory=%s" % ram` -> `%s" % ram`), so two different operands never compare equal.
_BARE = r"(?:\$\([^)\n]*\)|[^\s\"'`,;()\[\]{}]|\[[^\]\n]*\]|\{[^}\n]*\}|\([^)\n]*\))+"
_PREFIXED = r"[A-Za-z]{1,2}(?:\"[^\"\n]*\"|'[^'\n]*')"
_PCT = r"(?:[\"']\s*%\s*(?:\([^)\n]*\)|[\w.]+(?:\[[^\]\n]*\]|\([^)\n]*\))?))?"
_VAL = r"(\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`|" + _PREFIXED + r"|" + _BARE + _PCT + r")"
LAUNCH_RE = re.compile(r"(?<![\w.-])(?:docker|podman|nerdctl)(?:" + _Q + r"\s*,\s*\[?\s*" + _Q + r"|[ \t]+)"
                       r"(?:container(?:" + _Q + r"\s*,\s*" + _Q + r"|[ \t]+))?(run|create|update)(?![\w-])")
MEM_RE = re.compile(r"(?<![\w-])--memory(?![\w-])" + _SEP + _VAL)
SHORT_M_RE = re.compile(r"(?<![\w-])-m(?![\w-])" + _SEP + _VAL)
SWAP_RE = re.compile(r"(?<![\w-])--memory-swap(?![\w-])" + _SEP + _VAL)
# `mem_limit: X` (yaml/json/dict key), `mem_limit=X` (kwarg: no space before `=`), `["mem_limit"] = X` (subscript).
# `mem_limit = X` with a space is a plain variable (or prose), not a container setting.
_LIM = r"[\"']?(?:\s*:|=|[\"']\]\s*=)\s*"
MEMLIMIT_RE = re.compile(r"(?<![\w-])mem_limit" + _LIM + _VAL)
SWAPLIMIT_RE = re.compile(r"(?<![\w-])memswap_limit" + _LIM + _VAL)
SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([bkmgt]?)(?:i?b)?$")
UNIT = {"": 1, "b": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}

COMMENT_RE = re.compile(r"^\s*(?:#(?!!)|//|<!--|\*\s|/\*)")
BLOCK_RE = re.compile(r"/\*[\s\S]*?\*/")
JS_EXT = (".js", ".mjs", ".cjs", ".ts", ".tsx")


def _keep_lines(m):
    return "\n" * m.group(0).count("\n")


def _strip_py(text):
    """Blank python comments and DOCSTRINGS (a string literal that is a whole statement) only. Every other
    string literal is kept: a triple-quoted shell payload handed to subprocess is code, not prose.
    Untokenizable source is returned unchanged (scan more, never less)."""
    try:
        toks = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return text
    starts = [0]
    for line in text.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    skip = (tokenize.NL, tokenize.COMMENT)
    sig = [t for t in toks if t.type not in skip]
    spans = [(t.start, t.end) for t in toks if t.type == tokenize.COMMENT]
    for i, t in enumerate(sig):
        if t.type != tokenize.STRING:
            continue
        prev = sig[i - 1].type if i else tokenize.NEWLINE
        nxt = sig[i + 1].type if i + 1 < len(sig) else tokenize.ENDMARKER
        if prev in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT) and nxt in (tokenize.NEWLINE,
                                                                                   tokenize.ENDMARKER):
            spans.append((t.start, t.end))
    chars = list(text)
    for (r0, c0), (r1, c1) in spans:
        for k in range(starts[r0 - 1] + c0, min(starts[r1 - 1] + c1, len(chars))):
            if chars[k] != "\n":
                chars[k] = " "
    return "".join(chars)


def _cut_inline(line, js):
    """Drop a trailing comment outside quotes: `//` for JS, `#` at a word start for shell/yaml/unit."""
    q, i = None, 0
    while i < len(line):
        c = line[i]
        if q:
            if c == "\\" and (js or q != "'"):
                i += 2
                continue
            if c == q:
                q = None
        elif c in "\"'" or (js and c == "`"):
            q = c
        elif c == "\\":
            i += 2
            continue
        elif js and line.startswith("//", i):
            return line[:i]
        elif not js and c == "#" and (i == 0 or line[i - 1] in " \t;"):
            return line[:i]
        i += 1
    return line


def strip_comments(text, ext=""):
    """Blank comments (whole-line and trailing #, //, JS /* */ blocks, python comments + docstrings), keeping
    line numbers. Prose ABOUT the flags is not a container launch."""
    if ext == ".py":
        text = _strip_py(text)
    elif ext in JS_EXT:
        text = BLOCK_RE.sub(_keep_lines, text)
    out = []
    for l in text.split("\n"):
        if COMMENT_RE.match(l):
            out.append("")
        elif ext == ".py":
            out.append(l)
        else:
            out.append(_cut_inline(l, ext in JS_EXT))
    return "\n".join(out)


def norm(v):
    """-> comparable key: ("size", bytes) for a literal size, else ("expr", the text). Only one layer of quotes is
    dropped and `${NAME}` is read as `$NAME`; case and `${NAME:-default}` defaults are kept, so `${MEM:-1g}` and
    `${MEM:-2g}` stay different."""
    s = v.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'`":
        s = s[1:-1].strip()
    s = re.sub(r"^\$\{(\w+)\}$", r"$\1", s)
    m = SIZE_RE.match(s.lower())
    if m:
        return ("size", int(float(m.group(1)) * UNIT[m.group(2)]))
    return ("expr", s)


def line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def _size_like(v):
    """`-m` is a memory cap only with a unit (512m, 2g) or a name holding "mem": `curl -m 8`, `install -m 0750`
    and `python -m pkg` are not."""
    s = v.strip().strip("\"'`").strip().lower()
    return re.match(r"^\d+(?:\.\d+)?\s*[kmgt]i?b?$", s) is not None or "mem" in s


def _report(out, ln, kind, flag, raw, swap, window):
    swap_name = "--memory-swap" if kind == "flag" else "memswap_limit"
    fix = ("set %s equal to %s (%s %s): equal means the container gets no swap, so its cap is a hard RAM "
           "cap and one runaway task cannot fill the host's shared swap (t_98d73625: --memory 16g alone let "
           "each CyberGym sandbox add 16 GiB of swap on ci-box)" % (swap_name, flag, swap_name, raw.strip()))
    if swap is None:
        out.append((ln, "memswap_missing", "%s %s with no %s %s: %s" % (
            flag, raw.strip(), swap_name, "in the same launch" if kind == "flag" else "within %d lines" % window,
            fix)))
        return
    sln, sraw = swap[0], swap[1].strip()
    if norm(sraw) == norm(raw):
        return
    why = "unlimited swap" if norm(sraw) == ("expr", "-1") else "swap may exceed the cap"
    out.append((ln, "memswap_unequal", "%s %s but %s %s (line %d, %s): %s"
                % (flag, raw.strip(), swap_name, sraw, sln, why, fix)))


def scan_text(text, window=30, ext=""):
    """Pure. -> list of (line, check, detail) for one file's text (ext picks the comment syntax)."""
    code = strip_comments(text, ext)
    if "mem" not in code and "-m" not in code:
        return []
    out = []
    # flags: each belongs to the launch (`docker run|create|update`) nearest BEFORE it (else the next one after it,
    # for an argv list built before the launcher), within `window` lines. Docker reads the LAST occurrence of a
    # flag, so each run/create compares its last memory cap with its last swap cap. `update` launches only own
    # flags (an update's --memory-swap never lends itself to a neighbouring run).
    markers = [(m.start(), line_of(code, m.start()), m.group(1)) for m in LAUNCH_RE.finditer(code)]
    if markers:
        groups = {}

        def owner(pos, ln):
            before = [k for k, (mp, ml, _) in enumerate(markers) if mp <= pos and ln - ml <= window]
            if before:
                return before[-1]
            after = [k for k, (mp, ml, _) in enumerate(markers) if mp > pos and ml - ln <= window]
            return after[0] if after else None

        def add(m, slot, flag):
            ln = line_of(code, m.start())
            k = owner(m.start(), ln)
            if k is not None:
                groups.setdefault(k, {"mem": [], "swap": []})[slot].append((m.start(), ln, m.group(1), flag))

        for m in MEM_RE.finditer(code):
            add(m, "mem", "--memory")
        for m in SHORT_M_RE.finditer(code):
            if _size_like(m.group(1)):
                add(m, "mem", "-m")
        for m in SWAP_RE.finditer(code):
            add(m, "swap", "--memory-swap")
        for k in sorted(groups):
            g = groups[k]
            if markers[k][2] == "update" or not g["mem"]:
                continue
            _, ln, raw, flag = max(g["mem"])
            swap = max(g["swap"])[1:3] if g["swap"] else None
            _report(out, ln, "flag", flag, raw, swap, window)
    # compose / docker-py: a memswap_limit belongs to the NEAREST mem_limit (ties: the one above it); in YAML only a
    # mem_limit of the SAME mapping (same indent, no shallower key between them) can own it.
    lines = code.split("\n")
    mems = [(line_of(code, m.start()), m.group(1)) for m in MEMLIMIT_RE.finditer(code)]
    swaps = [(line_of(code, m.start()), m.group(1)) for m in SWAPLIMIT_RE.finditer(code)]
    yaml_like = ext in (".yml", ".yaml")

    def indent(ln):
        l = lines[ln - 1]
        return len(l) - len(l.lstrip())

    def same_mapping(a, b):
        lo, hi = min(a, b), max(a, b)
        ind = indent(a)
        return indent(b) == ind and all(not lines[i - 1].strip() or indent(i) >= ind for i in range(lo, hi + 1))

    owned = {k: [] for k in range(len(mems))}
    for sl, sraw in swaps:
        ranked = sorted((abs(sl - ml), ml > sl, k) for k, (ml, _) in enumerate(mems)
                        if not yaml_like or same_mapping(ml, sl))
        if ranked and ranked[0][0] <= window:
            owned[ranked[0][2]].append((sl, sraw))
    for k, (ln, raw) in enumerate(mems):
        cand = owned[k]
        eq = [c for c in cand if norm(c[1]) == norm(raw)]
        _report(out, ln, "limit", "mem_limit", raw, (eq or sorted(cand, key=lambda c: abs(c[0] - ln)) or [None])[0],
                window)
    return sorted(out)


def is_candidate(path, name):
    ext = os.path.splitext(name)[1]
    if name in NAMES or ext in SUFFIXES:
        return True
    if ext:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(128)
    except OSError:
        return False
    return head.startswith(b"#!") and re.search(rb"sh|python|node|bun|deno", head.split(b"\n")[0]) is not None


def pr_files(root, pr_head):
    """-> (paths under root the PR adds or changes, why). (None, why) = scan the whole tree. HEAD must be the merge
    commit GitHub built for this PR (second parent = the PR head), so HEAD^1..HEAD is the PR's own diff."""
    def git(*args):
        return os.fsdecode(subprocess.run(("git", "-C", root) + args, check=True, stdout=subprocess.PIPE).stdout)
    try:
        if git("rev-parse", "--verify", "HEAD^2").strip() != pr_head:
            return None, "HEAD is not the merge commit of the PR head"
        prefix = git("rev-parse", "--show-prefix").rstrip("\n")
        top = os.path.join(root, git("rev-parse", "--show-cdup").rstrip("\n"))
        # --no-renames: a renamed file is listed under its new path (allowlist globs match paths), its old one as deleted
        names = [n for n in git("diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD").split("\0") if n]
    except (OSError, subprocess.CalledProcessError) as e:
        return None, "the PR's changed files cannot be read (%s)" % e
    if not names:
        return None, "the PR's diff is empty"
    for n in names:
        if n == prefix + ALLOW_FILE:
            return None, "the PR changes %s" % n
        if n.startswith(".github/workflows/") and os.path.isfile(os.path.join(top, n)):
            with open(os.path.join(top, n), encoding="utf-8", errors="replace") as f:
                if "memswap-floor" in f.read():
                    return None, "the PR changes %s, which calls this check" % n
    return [n[len(prefix):] for n in names if n.startswith(prefix)], "%d changed paths" % len(names)


def _walk(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in PRUNE)
        yield dirpath, sorted(filenames)


def iter_files(root, only=None):
    """only: relative paths to look at (deleted ones are skipped); None = the whole tree. Same file filters, and like
    os.walk no symlinked directory is followed (a deleted path can still open through one)."""
    real = os.path.realpath(root)
    dirs = _walk(root) if only is None else [
        (os.path.join(root, os.path.dirname(r)), [os.path.basename(r)]) for r in sorted(only)
        if not PRUNE & set(r.split("/")[:-1]) and os.path.isfile(os.path.join(root, r))
        and os.path.realpath(os.path.join(root, os.path.dirname(r))) == os.path.normpath(
            os.path.join(real, os.path.dirname(r)))]
    for dirpath, filenames in dirs:
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if os.path.islink(p) or not is_candidate(p, fn):
                continue
            try:
                if os.path.getsize(p) > MAX_BYTES:
                    continue
            except OSError:
                continue
            yield os.path.relpath(p, root).replace(os.sep, "/"), p


def parse_allow(text, origin):
    entries, bad = [], []
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 2)
        if len(parts) < 3 or len(parts[2].strip()) < 10 or (parts[1] != "*" and parts[1] not in CHECKS):
            bad.append("%s:%d: %r (want `<path-glob> <%s|*> <reason, >= 10 chars>`)"
                       % (origin, i, line, "|".join(CHECKS)))
            continue
        entries.append({"glob": parts[0], "check": parts[1], "reason": parts[2].strip(),
                        "where": "%s:%d" % (origin, i), "used": False})
    return entries, bad


def allowed(entries, rel, check):
    hit = False
    for e in entries:
        if (e["check"] in ("*", check)) and fnmatch.fnmatchcase(rel, e["glob"]):
            e["used"] = True
            hit = True
    return hit


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--window", type=int, default=30)
    ap.add_argument("--allow-text", default=os.environ.get("MEMSWAP_FLOOR_ALLOW", ""))
    ap.add_argument("--github", action="store_true", help="emit ::error/::warning annotations")
    ap.add_argument("--pr-head", default="", help="PR head sha: scan only the files the PR adds or changes")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    only, why = pr_files(root, a.pr_head) if a.pr_head else (None, "not asked for changed files only")
    print("memswap-floor: %s (%s)" % ("whole tree" if only is None else "changed files only", why))
    entries, bad = [], []
    af = os.path.join(root, ALLOW_FILE)
    if os.path.islink(af):  # never read (and echo) a file outside the checkout through the allowlist
        bad.append("%s is a symlink: commit the allowlist as a regular file" % ALLOW_FILE)
    elif os.path.isfile(af):
        with open(af, encoding="utf-8") as f:
            e, b = parse_allow(f.read(), ALLOW_FILE)
        entries += e
        bad += b
    if a.allow_text.strip():
        e, b = parse_allow(a.allow_text, "input:allowlist")
        entries += e
        bad += b
    fails, warns, suppressed, scanned = [], [], 0, 0
    for msg in bad:
        fails.append((ALLOW_FILE, 1, "allowlist_bad", msg))
    for rel, p in iter_files(root, only):
        scanned += 1
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        if "mem" not in text and "-m" not in text:
            continue
        for ln, check, detail in scan_text(text, a.window, os.path.splitext(rel)[1]):
            if allowed(entries, rel, check):
                suppressed += 1
                continue
            fails.append((rel, ln, check, detail))
    for e in entries:
        if only is None and not e["used"]:  # a scoped run cannot tell an unused entry from an unscanned file
            warns.append((ALLOW_FILE, 1, "allowlist_stale",
                          "%s `%s %s` suppresses nothing: drop it" % (e["where"], e["glob"], e["check"])))
    for rel, ln, check, detail in fails:
        print("FAIL %s:%d %s %s" % (rel, ln, check, detail))
        if a.github:
            print("::error file=%s,line=%d,title=memswap-floor %s::%s" % (rel, ln, check, detail.replace("\n", " ")))
    for rel, ln, check, detail in warns:
        print("WARN %s %s %s" % (rel, check, detail))
        if a.github:
            print("::warning file=%s,title=memswap-floor %s::%s" % (rel, check, detail))
    print("memswap-floor: %d files scanned, %d FAIL, %d WARN, %d allowlisted"
          % (scanned, len(fails), len(warns), suppressed))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
