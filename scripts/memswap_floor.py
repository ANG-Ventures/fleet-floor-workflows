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

Exit 1 on any FAIL. Stdlib only. Keep byte-identical with the copy embedded in
.github/workflows/memswap-floor.yml (tests/test_memswap_floor.py enforces it).
"""
import argparse
import fnmatch
import io
import os
import re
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
_VAL = r"(\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`|[^\s\"'`,;)\]}]+(?:\})?)"
LAUNCH_RE = re.compile(r"(?<![\w.-])(?:docker|podman|nerdctl)(?:" + _Q + r"\s*,\s*" + _Q + r"|[ \t]+)"
                       r"(?:container(?:" + _Q + r"\s*,\s*" + _Q + r"|[ \t]+))?(?:run|create)(?![\w-])")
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
    """-> comparable key: ("size", bytes) for a literal size, else ("expr", text sans quotes/${}/{})."""
    s = v.strip().strip("\"'`").strip().lower()
    s = re.sub(r"^\$\{([^}:]*)(?::?-[^}]*)?\}$", r"\1", s)  # ${MEM} / ${MEM:-1g} -> mem
    s = s.lstrip("$").strip("{}").strip()
    m = SIZE_RE.match(s)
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


def scan_text(text, window=30, ext=""):
    """Pure. -> list of (line, check, detail) for one file's text (ext picks the comment syntax)."""
    code = strip_comments(text, ext)
    if "mem" not in code and "-m" not in code:
        return []
    launches = [line_of(code, m.start()) for m in LAUNCH_RE.finditer(code)]
    mems, swaps = [], []  # (line, kind, raw value)
    if launches:
        near = lambda ln: any(abs(ln - l) <= window for l in launches)  # noqa: E731
        for m in MEM_RE.finditer(code):
            ln = line_of(code, m.start())
            if near(ln):
                mems.append((ln, "flag", m.group(1), "--memory"))
        for m in SHORT_M_RE.finditer(code):
            ln = line_of(code, m.start())
            if near(ln) and _size_like(m.group(1)):
                mems.append((ln, "flag", m.group(1), "-m"))
        for m in SWAP_RE.finditer(code):
            swaps.append((line_of(code, m.start()), "flag", m.group(1)))
    for m in MEMLIMIT_RE.finditer(code):
        mems.append((line_of(code, m.start()), "limit", m.group(1), "mem_limit"))
    for m in SWAPLIMIT_RE.finditer(code):
        swaps.append((line_of(code, m.start()), "limit", m.group(1)))
    out, used, paired = [], set(), set()
    # pass 1: every cap takes the nearest free swap of EQUAL value, so a correct launch is never robbed by a
    # neighbour; pass 2 reports the rest against the nearest free swap (unequal) or none (missing).
    for j, (ln, kind, raw, flag) in enumerate(sorted(mems)):
        eq = sorted((abs(sl - ln), i) for i, (sl, sk, sraw) in enumerate(swaps)
                    if sk == kind and i not in used and abs(sl - ln) <= window and norm(sraw) == norm(raw))
        if eq:
            used.add(eq[0][1])
            paired.add(j)
    for j, (ln, kind, raw, flag) in enumerate(sorted(mems)):
        if j in paired:
            continue
        cand = [(abs(sl - ln), i) for i, (sl, sk, _) in enumerate(swaps)
                if sk == kind and i not in used and abs(sl - ln) <= window]
        swap_flag, swap_name = ("--memory-swap", "--memory-swap") if kind == "flag" else \
            ("memswap_limit", "memswap_limit")
        fix = ("set %s equal to %s (%s %s): equal means the container gets no swap, so its cap is a hard RAM "
               "cap and one runaway task cannot fill the host's shared swap (t_98d73625: --memory 16g alone let "
               "each CyberGym sandbox add 16 GiB of swap on ci-box)" % (swap_flag, flag, swap_name, raw.strip()))
        if not cand:
            out.append((ln, "memswap_missing", "%s %s with no %s within %d lines: %s"
                        % (flag, raw.strip(), swap_name, window, fix)))
            continue
        i = sorted(cand)[0][1]
        used.add(i)
        sraw = swaps[i][2].strip()
        why = "unlimited swap" if norm(sraw) == ("expr", "-1") else "swap may exceed the cap"
        out.append((ln, "memswap_unequal", "%s %s but %s %s (line %d, %s): %s"
                    % (flag, raw.strip(), swap_name, sraw, swaps[i][0], why, fix)))
    return out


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


def iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in PRUNE)
        for fn in sorted(filenames):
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
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    entries, bad = [], []
    af = os.path.join(root, ALLOW_FILE)
    if os.path.isfile(af):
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
    for rel, p in iter_files(root):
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
        if not e["used"]:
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
