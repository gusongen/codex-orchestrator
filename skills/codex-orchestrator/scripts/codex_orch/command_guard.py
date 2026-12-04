"""Guard direct shell commands that can damage or stall shared storage."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import PurePosixPath

from .host_adapter import MalformedToolPayload, guard_payload_error, normalize_tool_payload

_GUARD = "codex-command-guard"
_TOOLS = {"run_command", "bash", "run_shell_command"}
_ALLOW = {"decision": "allow"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_MOUNT = re.compile(r"(?:cpfs|data|oss[\w-]*\*?)", re.ASCII)
_WRAPPER_FLAGS = {
    "env": {"-i", "--ignore-environment"},
    "nice": set(),
    "nohup": set(),
    "timeout": {"--foreground", "--preserve-status", "-v", "--verbose"},
}
_WRAPPER_VALUES = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(),
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
}
_DU_VALUE_OPTIONS = {
    "B", "d", "I", "t", "block-size", "exclude", "exclude-from", "max-depth", "threshold",
}
_REDIRECTION = "\0"


def _segment_words(segment: list[str]) -> list[str]:
    words = iter(shlex.split("".join(segment)))
    operands = []
    for word in words:
        if word == _REDIRECTION:
            if next(words, _REDIRECTION) == _REDIRECTION:
                raise ValueError("Missing redirection target")
        else:
            operands.append(word)
    return operands


def _shell_segments(command: str) -> list[list[str]]:
    segments, segment = [], []
    quote = ""
    word_start = True
    index = 0
    while index < len(command):
        char = command[index]
        following = command[index + 1:index + 2]
        index += 1
        if char == "\\" and quote != "'" and following:
            if following != "\n":
                segment.extend((char, following))
                word_start = False
            index += 1
            continue
        if quote:
            if quote == '"' and (char == "`" or char == "$" and following == "("):
                raise ValueError("Shell substitution")
            if char == quote:
                quote = ""
            segment.append(char)
        elif char in "\"'":
            quote = char
            segment.append(char)
            word_start = False
        elif char == "#" and word_start:
            newline = command.find("\n", index)
            index = len(command) if newline == -1 else newline
        elif char in ";\n|" or char == "&" and following == "&":
            if char in "|&" and following == char:
                index += 1
            segments.append(_segment_words(segment))
            segment.clear()
            word_start = True
        elif char in "<>":
            if char == "<" and following == "<":
                raise ValueError("Here-document or here-string")
            if segment and segment[-1] in "0123456789":
                # Remove an attached descriptor only when it is the entire preceding word.
                descriptor = re.search(r"(?:^|[ \t])([0-9]+)$", "".join(segment))
                if descriptor:
                    del segment[-len(descriptor[1]):]
            segment.extend((" ", _REDIRECTION, " "))
            if following in ("&", ">") or char == ">" and following == "|":
                index += 1
            word_start = True
        elif char in "()&`":
            # Substitutions, background jobs and groups need a shell parser.
            raise ValueError("Unsupported shell syntax")
        else:
            segment.append(char)
            word_start = char in " \t"
    segments.append(_segment_words(segment))
    return segments


def _program(word: str) -> str:
    parent, _, name = word.rpartition("/")
    return name if "/" not in word or parent in ("/bin", "/usr/bin") else ""


def _unwrap(words: list[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(words) and _ASSIGNMENT.match(words[index]):
        index += 1
    while index < len(words):
        word = words[index]
        index += 1
        program = _program(word)
        if program not in _WRAPPER_FLAGS:
            return program, words[index:]
        while index < len(words) and words[index].startswith("-"):
            option, separator, _ = words[index].partition("=")
            index += 1
            if option == "--":
                break
            if option in _WRAPPER_VALUES[program]:
                if not separator:
                    index += 1
            elif not option.startswith("--") and len(option) > 2 and option[:2] in _WRAPPER_VALUES[program]:
                continue
            elif option not in _WRAPPER_FLAGS[program] and not (
                program == "nice" and re.fullmatch(r"-\d+", option)
            ):
                return "", []
        if program == "env":
            while index < len(words) and _ASSIGNMENT.match(words[index]):
                index += 1
        if program == "timeout":
            if index >= len(words) or not re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", words[index]):
                return "", []
            index += 1
    return "", []


def _mount_target(word: str) -> str:
    path = PurePosixPath(word)
    if (not path.is_absolute() or any(char in word for char in "$`{}")
            or not 3 <= len(path.parts) <= 4 or path.parts[:2] != ("/", "mnt")
            or ".." in path.parts or not _MOUNT.fullmatch(path.parts[2])):
        return ""
    return path.parts[2]


def _rm_targets(args: list[str]) -> list[str]:
    recursive = False
    operands = []
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-"):
            if arg == "--recursive" or re.fullmatch(r"-[fIiRrvd]*[rR][fIiRrvd]*", arg):
                recursive = True
            elif not re.fullmatch(r"-[fIivd]+", arg) and arg not in {
                "--force", "--interactive", "--verbose", "--dir", "--one-file-system",
                "--preserve-root", "--no-preserve-root", "--interactive=never",
                "--interactive=once", "--interactive=always",
            }:
                return []
        else:
            operands.append(arg)
    return operands if recursive else []


def _du_targets(args: list[str]) -> list[str]:
    operands = []
    options = True
    words = iter(args)
    for word in words:
        if options and word == "--":
            options = False
        elif options and word.startswith("--"):
            option, separator, _ = word[2:].partition("=")
            if option in {"help", "version", "files0-from"}:
                return []
            if option in _DU_VALUE_OPTIONS and not separator:
                next(words, None)
        elif options and word.startswith("-"):
            for index, flag in enumerate(word[1:], start=1):
                if flag in _DU_VALUE_OPTIONS:
                    if index == len(word) - 1:
                        next(words, None)
                    break
        else:
            operands.append(word)
    return operands


def _find_targets(args: list[str]) -> list[str]:
    targets = []
    for index, word in enumerate(args):
        if not targets and word in ("-H", "-L", "-P", "--"):
            continue
        if word.startswith("-") or word in ("!", "("):
            break
        targets.append(word)
    else:
        return targets

    bounded = False
    expression = iter(args[index:])
    for word in expression:
        if word in ("-exec", "-execdir", "-ok", "-okdir"):
            for value in expression:
                if value in (";", "+"):
                    break
        elif word == "-maxdepth":
            depth = next(expression, "")
            bounded = bool(re.fullmatch(r"(?:0+|0*[123])", depth))
    return [] if bounded else targets


def _disabled(environ) -> bool:
    return environ.get("CODEX_COMMAND_GUARD", "").strip().lower() in {"0", "off", "false", "no"}


def evaluate_command_guard(payload: object, *, environ=None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    if _disabled(source):
        return dict(_ALLOW)
    try:
        name, args = normalize_tool_payload(payload, guarded_tools=_TOOLS)
        if name not in _TOOLS:
            return dict(_ALLOW)
        command = args.get("CommandLine", args.get("command"))
        if not isinstance(command, str) or not command.strip() or "\0" in command:
            raise MalformedToolPayload
        try:
            segments = _shell_segments(command)
        except ValueError:
            return dict(_ALLOW)
        for segment in segments:
            program, operands = _unwrap(segment)
            if program == "rm" and any(_mount_target(arg).startswith("oss") for arg in _rm_targets(operands)):
                return {"decision": "deny", "reason": "Recursive removal at an OSS mount or bucket top level is unsafe. Use storage-audit purge-verified."}
            if program in {"find", "du"}:
                targets = _find_targets(operands) if program == "find" else _du_targets(operands)
                if any(map(_mount_target, targets)):
                    return {"decision": "deny", "reason": "Unbounded traversal at a shared storage mount or top-level child is unsafe. Use storage-audit quick <DIR> --depth 2 --top 20."}
    except MalformedToolPayload:
        return guard_payload_error(_GUARD, environ=source)
    except Exception:
        return guard_payload_error(_GUARD, environ=source, internal=True)
    return dict(_ALLOW)


def main() -> int:
    if _disabled(os.environ):
        decision = dict(_ALLOW)
    else:
        try:
            payload = json.load(sys.stdin)
        except (ValueError, RecursionError):
            decision = guard_payload_error(_GUARD)
        except Exception:
            decision = guard_payload_error(_GUARD, internal=True)
        else:
            decision = evaluate_command_guard(payload)
    print(json.dumps(decision))
    return 0
