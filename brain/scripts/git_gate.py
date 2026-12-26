#!/usr/bin/env python3
"""PreToolUse gate: refuse git commands that throw away the whole working tree, and commits that
change a file's line endings.

    hook: python .brain/scripts/git_gate.py --pre-tool-use   (hook JSON on stdin)

The checker is imported only after reading the command. If it cannot run, deny Git calls
through the usual PreToolUse response. This requires the host to start this entry point.

Any tool call whose input carries a shell `command` is checked, so the same gate covers Claude
Code's Bash and PowerShell tools and Codex's shell tool. Registered by render_hooks.py.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys


def command_of(tool_input: object) -> str:
    """The shell command of a tool call. An argv list (Codex may send one) is checked both as one
    command line (`git reset --hard`) and element by element (`bash -lc "<script>"`)."""
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(command, list):
        parts = [str(part) for part in command]
        return " ".join(parts) + "\n" + "\n".join(parts)
    return command if isinstance(command, str) else ""


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _own_worktree(cwd: str) -> bool:
    try:
        result = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=cwd or None, capture_output=True,
                                text=True, timeout=5)
    except (FileNotFoundError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and "/worktrees/" in result.stdout.replace("\\", "/")


class _ProbeError(Exception):
    """Git protection started, but the best-effort line-ending probe could not finish."""


def eol_changes(command: str, cwd: str, tool: str = "Bash") -> list[str]:
    from git_guard import eol_changes as check
    try:
        return check(command, cwd, tool)
    except OSError as exc:
        raise _ProbeError from exc


def decide(payload: object) -> dict | None:
    """The PreToolUse deny answer for a hook payload, or None to let the call through."""
    if not isinstance(payload, dict):
        return None
    from git_guard import danger, eol_reason
    command = command_of(payload.get("tool_input"))
    cwd = str(payload.get("cwd") or "")
    found = danger(command)
    if found is not None and not (" -C " not in command and "cd " not in command and _own_worktree(cwd)):
        return _deny(
            f"git_gate: `{found}` throws away the whole working tree, including uncommitted work of "
            "any other session open in this folder. Undo only the files you changed, by path "
            "(`git restore -- <file>`, `git checkout -- <file>`, `git stash push -- <file>`). If the "
            "whole tree really has to go, the user runs it in their own terminal."
        )
    changed = eol_changes(command, cwd, str(payload.get("tool_name") or ""))
    return _deny(eol_reason(changed)) if changed else None


def _report(failed: bool) -> None:
    try:
        import hook_health
        hook_health.record("PreToolUse", failed)
    except (Exception, SystemExit):  # diagnostics must never change a tool decision
        pass


_HEREDOC = re.compile(r"""(?<!<)<<(-?)[ \t]*(['"]?)([\w.-]+)\2(?=$|[ \t;|&<>])""")
_PIPE = re.compile(r"(?<!\|)\|(?!\|)&?")
_SHELLS = {"sh", "bash", "zsh"}
_SHELL_COMMAND = re.compile(r"-[a-zA-Z]*c[a-zA-Z]*")


def _commands(source: str, *, comments: bool = False):
    """Yield the words of each simple command, keeping quoted separators together."""
    import shlex
    separators = ";&|()\n"
    lexer = shlex.shlex(source, posix=True, punctuation_chars=separators + "<>")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#" if comments else ""
    if re.search(r"[A-Za-z]:\\|\\git(?:\.exe)?\b", source, re.I):
        lexer.escape = ""
    words = []
    for token in lexer:
        if token and all(char in separators for char in token):
            yield words
            words = []
        else:
            words.append(token)
    yield words


def _shell_source(script: str) -> str:
    """Remove continuations and comments before shlex, keeping the next command's newline."""
    if "#" not in script and "<<" not in script and "\\\n" not in script and "\\\r\n" not in script:
        return script
    lines = iter(script.replace("\r\n", "\n").split("\n"))
    output = []
    quote = ""
    doc = None
    for line in lines:
        if doc:
            if (line.lstrip("\t") if doc[1] else line) == doc[3]:
                doc = None
            continue
        start = at = 0
        while at < len(line):
            char = line[at]
            if char == "\\" and quote != "'":
                if at + 1 == len(line):
                    break  # continuation: drop both the backslash and the newline
                output.append(line[at:at + 2])
                at += 2
                continue
            if quote:
                if char == quote:
                    quote = ""
            elif char in "'\"":
                quote = char
            elif char == "#" and (not output or output[-1] in " \t\n;&|()"):
                output.append("\n")
                break
            elif char in ";&|()":
                start = at + 1
                # A shell can execute the piped body as a script.
                if doc and (pipe := _PIPE.match(line, at)):
                    words = next(_commands(line[pipe.end():], comments=True))
                    program, arg = _program(words)
                    if program in _SHELLS and not any(_SHELL_COMMAND.fullmatch(w) for w in words[arg:]):
                        doc = None
            elif char == "<" and not doc and (marker := _HEREDOC.match(line, at)):
                # Keep this whole header (including any pipeline). Skip only its data lines.
                program, _ = _program(next(_commands(line[start:at])))
                if program in {"cat", "tee"}:
                    doc = marker
            output.append(char)
            at += 1
        else:
            output.append("\n")
    return "".join(output)


# These wrapper options consume a separate argument. Attached values take only one word.
_WRAPPER_VALUES = {
    "env": {"-u", "--unset", "-C", "--chdir", "-a", "--argv0"},
    "sudo": {"-u", "--user", "-g", "--group", "-h", "--host", "-D", "--chdir", "-p", "--prompt"},
    "exec": {"-a"},
    "command": set(),
}


def _program(words: list[str]) -> tuple[str, int]:
    """Return the executable and the position of its first argument, past simple wrappers."""
    at = 0
    while at < len(words):
        word = words[at]
        at += 1
        if word == "&" or re.match(r"^[A-Za-z_]\w*=", word):
            continue
        program = re.split(r"[/\\]", word)[-1].lower().removesuffix(".exe")
        if program not in _WRAPPER_VALUES:
            return program, at
        while at < len(words) and words[at].startswith("-"):
            option = words[at]
            at += 1
            if option == "--":
                break
            if program == "command" and option in {"-v", "-V"}:
                return "", at  # a lookup only
            if option in _WRAPPER_VALUES[program] or (program == "env" and re.fullmatch(r"-[iv]+[uCa]", option)):
                at += 1
    return "", at


def _runs_git(raw: str | list[str], depth: int = 0) -> bool:
    """Fallback when git_guard cannot run. Check program positions, not search terms or paths."""
    def invocation(words: list[str]) -> bool:
        program, start = _program(words)
        if program == "git":
            return True
        posix = program in _SHELLS
        if posix or program in {"cmd", "powershell", "pwsh"}:
            for i in range(start, len(words) - 1):
                if (posix and _SHELL_COMMAND.fullmatch(words[i])
                        or not posix and words[i].lower() in {"/c", "-c", "-command"}):
                    script = i if posix else i + 1
                    while posix and script < len(words) and re.fullmatch(r"[-+][a-zA-Z]+", words[script]):
                        # Bash accepts options after -c. The -o/-O forms also take a name.
                        script += 2 if words[script].endswith(("o", "O")) else 1
                    if script < len(words) and words[script] == "--":
                        script += 1
                    return script < len(words) and _runs_git(words[script], depth + 1)
        return False

    try:
        if isinstance(raw, list):
            return invocation(raw) or (len(raw) == 1 and _runs_git(raw[0], depth))
        if depth > 4:
            raise ValueError
        return any(invocation(words) for words in _commands(_shell_source(raw)))
    except (Exception, SystemExit):
        # An unavailable parser or incomplete shell quoting must not disable protection.
        return bool(re.search(r"""\bg['"\\]*i['"\\]*t\b""", command_of({"command": raw}), re.I))


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # exit 2 would make the harness block the tool call
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pre-tool-use", action="store_true", required=True,
                        help="Read the PreToolUse hook JSON on stdin (the registered form).")
    parser.parse_args(argv)
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    except (ValueError, RecursionError, OSError, AttributeError):
        return 0
    if not isinstance(payload, dict) or not isinstance(payload.get("tool_input"), dict):
        return 0
    raw = payload["tool_input"].get("command")
    if isinstance(raw, list) and not all(isinstance(part, str) for part in raw):
        return 0
    command = command_of(payload["tool_input"])
    if not command.strip():
        return 0
    try:
        answer = decide(payload)
    except _ProbeError:
        _report(failed=True)
        return 0
    except (Exception, SystemExit):  # a failed checker must still produce a normal deny response
        _report(failed=True)
        if not _runs_git(raw):
            return 0
        answer = _deny("git_gate: Git safety check failed. Run doctor.py and restore the hook "
                       "with install.py before retrying.")
    else:
        _report(failed=False)
    if answer is not None:
        sys.stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
