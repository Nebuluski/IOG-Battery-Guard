#!/usr/bin/env python3
"""tabguard.py -- tests must never open a Windows Terminal tab (GEN-184).

With Windows Terminal as the default terminal, every NEW console becomes a new
tab and takes the focus. SW_HIDE and -WindowStyle Hidden do not stop it.
CREATE_NO_WINDOW, ProcessStartInfo.CreateNoWindow, Start-Process -NoNewWindow
or a stub compiled with /target:winexe do.

Scope: git-tracked TEST code only -- .py/.ps1/.psm1/.cmd/.bat under a directory
named tests, test or spec, or named test_*.py, *_test.py, *.test.ps1,
*.Tests.ps1. Production scripts are out of scope.

Rules:
  new-console     a flag or call that makes a new console, or a batch `start`
  hidden-window   a WindowStyle Hidden form
  start-process   Start-Process with no -NoNewWindow and no http(s) URL target
  console-exe     csc /out: with no /target:winexe or /target:library, or
                  Add-Type -OutputType ConsoleApplication

Escape, with a reason, on the same line, or on a comment-only line above the
line or above the first line of its statement. Inside a multi-line string too.
  # tabguard: ok - <reason>

Usage: tabguard.py [--root PATH]
Exit codes: 0 = clean (or no test files), 1 = findings, 2 = cannot run.
Standard library only. ASCII-only output.
"""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import subprocess
import sys
import tokenize
import warnings

SUFFIXES = (".py", ".ps1", ".psm1", ".cmd", ".bat")
TEST_DIRS = {"tests", "test", "spec"}
TEST_NAME = re.compile(r"^(?:test_.*\.py|.*_test\.py|.*\.tests?\.ps1)$", re.IGNORECASE)

NEW_CONSOLE = re.compile(
    r"CREATE_NEW_CONSOLE|creationflags\s*=\s*(?:0x0*10|16)\b|wShowWindow|os\.startfile",
    re.IGNORECASE,
)
# `cmd /c ... start` in two steps, so a long line stays linear.
CMD_C = re.compile(r"\bcmd(?:\.exe)?['\"]?\s*(?:,\s*)?['\"]?/c\b", re.IGNORECASE)
START_WORD = re.compile(
    r"\bstart\b(?!['\"]?\s*(?:,\s*)?['\"]?/b\b)",
    re.IGNORECASE,
)
# Hiding a STARTUPINFO window is harmless beside CREATE_NO_WINDOW.
SHOW_HIDE = re.compile(r"wShowWindow\s*=\s*(?:0\b|(?:subprocess\.)?SW_HIDE\b)")
# A batch `start` in command position.
BATCH_START = re.compile(r"(?:^|[&(|])[ \t]*(?:@[ \t]*)?start(?![\w.\-:=\\])", re.IGNORECASE)
START_B = re.compile(
    r"""^(?:[ \t]+(?:"[^"]*"|/d[ \t]+(?:"[^"]*"|[^ \t"]+)|/(?!b\b)\w+))*[ \t]*/b\b""",
    re.IGNORECASE,
)
HIDDEN_START = re.compile(
    r"-WindowStyle\s+Hidden|WindowStyle\s*=\s*['\"]?Hidden|ProcessWindowStyle\]?::Hidden"
    r"|['\"]-WindowStyle['\"]\s*,\s*['\"]Hidden",
    re.IGNORECASE,
)
# The quoted right side of a comparison asserts text; it launches nothing.
COMPARED = re.compile(
    r"""-[ci]?(?:not)?(?:like|match|contains|eq|ne)\s+(?:"[^"]*"|'[^']*')""",
    re.IGNORECASE,
)
# Python: a literal directly before `in` / `not in` is searched for, not run.
SEARCHED = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')(?=[ \t]+(?:not[ \t]+)?in\b)""")
# An argument must follow: a bare "Start-Process" string is a name, not a launch.
START_PROCESS = re.compile(r"\bStart-Process\b(?=[ \t]+[^\s|)\]},]|[ \t]*`)", re.IGNORECASE)
# Mocks, lookups and function definitions name the cmdlet without running it.
NOT_A_LAUNCH = re.compile(
    r"(?:\bMock|\bfunction|\bAssert-MockCalled|\bGet-Command|\bGet-Help|-Invoke|-CommandName)"
    r"(?:[ \t]+-\w+(?:[ \t]+(?!-)[^\s;{}|()&]+)?)*[ \t]+['\"]?$",
    re.IGNORECASE,
)
# Still inside the message string of a throw, a test title or a log call.
MESSAGE = re.compile(
    r"(?:\bthrow|(?:^|[;{])[ \t]*(?:It|Context|Describe)"
    r"|\bWrite-(?:Host|Warning|Error|Output|Verbose)|\bpytest\.(?:fail|skip|xfail)"
    r"|\braise[ \t]+[\w.]+)[ \t]*\(?[ \t]*[rfbu]{0,2}(['\"])(?:(?!\1|\$\().)*$",
    re.IGNORECASE,
)
NO_NEW_WINDOW = re.compile(r"-NoNewWindow\b", re.IGNORECASE)
URL_TARGET = re.compile(r"Start-Process\s+(?:-FilePath\s+)?\\?['\"]?https?://", re.IGNORECASE)
SPLAT = re.compile(r"(?<![\w@])@([A-Za-z_]\w*)")
CSC = re.compile(r"(?<![A-Za-z])csc(?![A-Za-z])", re.IGNORECASE)
CSC_OUT = re.compile(r"(?<![\w-])[/-]out:", re.IGNORECASE)
CSC_NO_CONSOLE = re.compile(r"(?<![\w-])[/-]t(?:arget)?:(?:winexe|library)\b", re.IGNORECASE)
ADD_TYPE_CONSOLE = re.compile(r"\bOutputType\s*[=\s]\s*['\"]?ConsoleApplication", re.IGNORECASE)
ESCAPE = re.compile(r"tabguard:\s*ok\b(.*)", re.IGNORECASE)
STRING_ESCAPE = re.compile(r"#[ \t]*tabguard:.*", re.IGNORECASE)
# Line endings that carry a statement onto the next line, per language.
CONTINUES = {"py": ("`", "\\", "^"), "ps": ("`", ",", "|"), "bat": ("^",)}

ADVICE = (
    "Use CREATE_NO_WINDOW, CreateNoWindow, -NoNewWindow or csc /target:winexe. "
    "If it is safe, add: # tabguard: ok - <reason>"
)


class Fatal(Exception):
    """A one-line error: print it and exit 2."""


def git_ls_files(root):
    """Tracked paths ('/'-separated, relative to root). Raises Fatal."""
    try:
        proc = subprocess.run(
            ["git", "-C", root, "ls-files", "-z", "--cached"],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise Fatal(f"cannot run git: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise Fatal(f"not a git repo or git failed: {err or root}")
    return [p for p in proc.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def is_test_code(rel):
    parts = rel.split("/")
    name = parts[-1]
    if not name.lower().endswith(SUFFIXES):
        return False
    if TEST_NAME.match(name):
        return True
    return any(d.lower() in TEST_DIRS for d in parts[:-1])


def read_text(path):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as exc:
        raise Fatal(f"cannot read tracked file {path}: {exc}") from exc
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", "replace")
    else:
        text = data.decode("utf-8-sig", "replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def split_hash_comment(line, powershell=False):
    """(code, comment) at the first `#` that is not inside a quoted string."""
    quote, skip = None, False
    for i, ch in enumerate(line):
        if skip:
            skip = False
        elif powershell and ch == "`" and quote != "'":
            skip = True
        elif quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#":
            return line[:i], line[i:]
    return line, ""


def _comment_only(lines):
    return [line.lstrip().startswith("#") for line in lines]


def _split_lines_only(lines):
    pairs = [split_hash_comment(line) for line in lines]
    first = list(range(len(lines)))
    return [p[0] for p in pairs], [p[1] for p in pairs], _comment_only(lines), first


def split_python(text):
    """(code, comments, comment-only flags, first row of each logical line).

    Comments and docstrings are blanked from the code.
    """
    lines = text.split("\n")
    code = list(lines)
    comments = [""] * len(lines)
    first = list(range(len(lines)))
    skipped = {
        tokenize.NL,
        tokenize.COMMENT,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
    }
    fstring_start = getattr(tokenize, "FSTRING_START", None)
    fstring_end = getattr(tokenize, "FSTRING_END", None)
    strings, opened, logical = [], [], None
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                row, col = tok.start
                comments[row - 1] = tok.string
                code[row - 1] = code[row - 1][:col]
            if tok.type == tokenize.STRING and tok.start[0] != tok.end[0]:
                strings.append((tok.start[0], tok.end[0]))
            elif tok.type == fstring_start:
                opened.append(tok.start[0])
            elif tok.type == fstring_end and opened:
                start = opened.pop()
                if start != tok.end[0]:
                    strings.append((start, tok.end[0]))
            if tok.type == tokenize.NEWLINE and logical is not None:
                for row in range(logical, min(tok.end[0], len(lines))):
                    first[row] = logical
                logical = None
            elif tok.type not in skipped and logical is None:
                logical = tok.start[0] - 1
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the scanned file's own escape warnings
            tree = ast.parse(text)
    except (SyntaxError, ValueError, tokenize.TokenError):
        return _split_lines_only(lines)
    # A `#` inside a multi-line string is no token, but it can hold an escape.
    for start, end in strings:
        for row in range(start - 1, end):
            found = STRING_ESCAPE.search(lines[row])
            if found and found.group(0) not in comments[row]:
                comments[row] += " " + found.group(0)
    for node in ast.walk(tree):
        # A bare string statement: a docstring or comment prose.
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for i in range(node.lineno - 1, node.end_lineno):
                code[i] = ""
    return code, comments, _comment_only(lines), first


def split_powershell(text):
    """(code, comments, comment-only flags) for .ps1/.psm1, with <# #> blocks."""
    code, comments = [], []
    in_block, closer = False, None
    for line in text.split("\n"):
        kept, dropped = "", ""
        rest = line
        if closer:
            if line.startswith(closer):
                closer, rest = None, line[2:]
            else:  # a here-string body: `<#` starts no block here
                before, comment = split_hash_comment(line, powershell=True)
                code.append(before)
                comments.append(comment)
                continue
        while rest:
            if in_block:
                end = rest.find("#>")
                if end < 0:
                    dropped, rest = dropped + rest, ""
                else:
                    dropped, rest = dropped + rest[: end + 2], rest[end + 2 :]
                    in_block = False
                continue
            before, comment = split_hash_comment(rest, powershell=True)
            if comment and before.endswith("<"):
                kept, rest, in_block = kept + before[:-1], comment, True
                continue
            kept, dropped, rest = kept + before, dropped + comment, ""
        if kept.rstrip().endswith(("@'", '@"')):
            closer = kept.rstrip()[-1] + "@"
        code.append(kept)
        comments.append(dropped)
    only = [not c.strip() and bool(n) for c, n in zip(code, comments)]
    return code, comments, only


def split_batch(text):
    code, comments, only = [], [], []
    for line in text.split("\n"):
        s = line.lstrip().lstrip("@").lower()
        is_comment = s.startswith("::") or s == "rem" or s.startswith(("rem ", "rem\t"))
        code.append("" if is_comment else line)
        comments.append(line if is_comment else "")
        only.append(is_comment)
    return code, comments, only


def bracket_delta(line, kind):
    """Open minus close brackets outside quotes."""
    opening, closing = ("([{", ")]}") if kind == "py" else ("([", ")]")
    quote, depth, skip = None, 0, False
    for ch in line:
        if skip:
            skip = False
        elif kind == "py" and quote and ch == "\\":
            skip = True
        elif kind == "ps" and ch == "`" and quote != "'":
            skip = True
        elif quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in opening:
            depth += 1
        elif ch in closing:
            depth -= 1
    return depth


def statements(code, kind):
    """(first, last) line indexes of each logical statement."""
    start, depth = 0, 0
    for i, line in enumerate(code):
        depth = max(0, depth + bracket_delta(line, kind))
        if depth or line.rstrip().endswith(CONTINUES[kind]):
            if i - start < 60:
                continue
        yield start, i
        start, depth = i + 1, 0
    if start < len(code):
        yield start, len(code) - 1


def command_text(code, i, kind):
    """Line i plus its continuation lines: the text of one launch."""
    python = kind == "py"
    out = [code[i]]
    depth = 0 if python else max(0, bracket_delta(code[i], kind))
    j = i
    while j + 1 < len(code) and j - i < 60:
        cur, nxt = code[j].rstrip(), code[j + 1].lstrip()
        concat = python and cur.endswith(("'", '"')) and re.match(r"[rfbu]{0,2}['\"]", nxt, re.I)
        if not (cur.endswith(CONTINUES[kind]) or concat or depth):
            break
        j += 1
        out.append(code[j])
        if not python:
            depth = max(0, depth + bracket_delta(code[j], kind))
    return "\n".join(out)


def splat_has_no_new_window(command, whole):
    for name in SPLAT.findall(command):
        n = re.escape(name)
        if re.search(rf"\${n}\s*=\s*@\{{[^}}]*\bNoNewWindow\b", whole, re.I | re.S):
            return True
        if re.search(rf"\${n}(?:\.|\[['\"])NoNewWindow", whole, re.I):
            return True
    return False


def new_console(line):
    if NEW_CONSOLE.search(line):
        return True
    cmd = CMD_C.search(line)
    return bool(cmd and START_WORD.search(line, cmd.end()))


def batch_start(line):
    """True for a `start` command with no /b and no URL target."""
    for m in BATCH_START.finditer(line):
        end = line.find("&", m.end())
        rest = line[m.end() : end if end >= 0 else len(line)]
        if not START_B.match(rest) and not re.search(r"https?://", rest, re.I):
            return True
    return False


def escape_for(i, kind, code, comments, only, first):
    """The escape match that covers line i, or None."""
    found = ESCAPE.search(comments[i])
    if found:
        return found
    top = i  # the first line of a run of continuation lines
    while top > 0 and code[top - 1].rstrip().endswith(CONTINUES[kind]):
        top -= 1
    for start in (i, top, first[i]):
        if start > 0 and only[start - 1]:
            found = ESCAPE.search(comments[start - 1])
            if found:
                return found
    return None


def scan(rel, text):
    """[(line number, rule, source line)] for one test file."""
    low = rel.lower()
    if low.endswith(".py"):
        kind = "py"
        code, comments, only, first = split_python(text)
    else:
        kind = "bat" if low.endswith((".cmd", ".bat")) else "ps"
        split = split_batch if kind == "bat" else split_powershell
        code, comments, only = split(text)
        first = list(range(len(code)))
        for start, end in statements(code, kind):
            first[start : end + 1] = [start] * (end + 1 - start)
    lines = text.split("\n")
    whole = "\n".join(code)
    found = set()

    for i, raw in enumerate(code):
        line = SEARCHED.sub("", raw) if kind == "py" else raw
        if new_console(line):
            near = code[max(0, min(i - 10, first[i])) : i + 11]
            harmless = not new_console(SHOW_HIDE.sub("", line)) and any(
                "CREATE_NO_WINDOW" in other for other in near
            )
            if not harmless:
                found.add((i, "new-console"))
        if kind == "bat" and batch_start(line):
            found.add((i, "new-console"))
        if HIDDEN_START.search(COMPARED.sub("", line)):
            found.add((i, "hidden-window"))
        if ADD_TYPE_CONSOLE.search(line):
            found.add((i, "console-exe"))
        matches = list(START_PROCESS.finditer(line))
        if not matches:
            continue
        command = command_text(code, i, kind)
        if kind == "py":
            command = SEARCHED.sub("", command)
        starts = [m.start() for m in START_PROCESS.finditer(command)]
        for m in matches:
            before = line[: m.start()]
            if NOT_A_LAUNCH.search(before) or MESSAGE.search(before):
                continue
            later = [s for s in starts if s > m.start()]
            one = command[m.start() : later[0] if later else len(command)]
            if NO_NEW_WINDOW.search(one) or URL_TARGET.match(one):
                continue
            if splat_has_no_new_window(one, whole):
                continue
            found.add((i, "start-process"))

    if CSC.search(whole):
        for start, end in statements(code, kind):
            chunk = code[start : end + 1]
            if CSC_NO_CONSOLE.search("\n".join(chunk)):
                continue
            for offset, line in enumerate(chunk):
                if CSC_OUT.search(line):
                    found.add((start + offset, "console-exe"))

    out = []
    for i, rule in sorted(found):
        escape = escape_for(i, kind, code, comments, only, first)
        if escape:
            if not re.search(r"^\s*(?:-+|:)\s*\w", escape.group(1)):
                out.append((i + 1, "escape-without-reason", lines[i].strip()))
            continue
        out.append((i + 1, rule, lines[i].strip()))
    return out


def run(root):
    files = [p for p in git_ls_files(root) if is_test_code(p)]
    if not files:
        print("tabguard: no test files; nothing to do.")
        return 0
    count = 0
    for rel in sorted(files):
        path = os.path.join(root, *rel.split("/"))
        for line_no, rule, source in scan(rel, read_text(path)):
            text = f"{rel}:{line_no}: {rule}: {source[:160]}"
            print(text.encode("ascii", "backslashreplace").decode("ascii"))
            count += 1
    if count:
        print(f"tabguard: {count} finding(s) in {len(files)} test file(s).")
        print(ADVICE)
        return 1
    print(f"tabguard: clean, {len(files)} test file(s) scanned.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=".", help="repo root (default: cwd)")
    args = ap.parse_args(argv)
    try:
        return run(os.path.abspath(args.root))
    except Fatal as exc:
        print(f"tabguard: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
