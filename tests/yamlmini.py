"""A deliberately small YAML reader for the config files this repo owns.

PyYAML is not a dependency and Phase 5 is not allowed to add one, so this reads
**exactly** the subset the files in ``grafana/``, ``monitoring/`` and ``ha/`` use,
and raises :class:`YamlError` for everything else rather than guessing. That is the
point: a parser that silently mis-reads a tab or an anchor would let
``tests/test_ha_automation.py`` pass on a file Home Assistant rejects.

Supported
    * block mappings (``key: value``) and nested mappings by indentation
    * block sequences (``- value``, ``- key: value`` plus continuation lines, and
      sequences nested inside sequence items)
    * plain, single-quoted and double-quoted scalars
    * block scalars ``|``, ``|-``, ``|+``, ``>``, ``>-``, ``>+`` (literal and folded)
    * full-line comments, blank lines, and one leading ``---``
    * ``null``/``~``, ``true``/``false``, integers and floats

Refused (with the line number)
    * tabs anywhere
    * flow collections (``[a, b]``, ``{a: b}``)
    * anchors and aliases (``&a``, ``*a``)
    * multiple documents
    * quoted keys, duplicate keys, a line that is not ``key: value``
    * unterminated quotes

Limitations worth knowing
    * relative indentation *inside* a block scalar is not preserved (each line is
      stripped), and blank lines inside a folded ``>`` scalar are dropped. None of
      our files need either.
    * an inline ``# comment`` is stripped only when the value is unquoted.
"""

from __future__ import annotations

import re
from pathlib import Path

__all__ = ["YamlError", "load", "loads"]

_INT = re.compile(r"^[+-]?\d+$")
_FLOAT = re.compile(r"^[+-]?(\d+\.\d*|\.\d+)([eE][+-]?\d+)?$")
_BLOCK_STYLES = ("|", "|-", "|+", ">", ">-", ">+")


class YamlError(ValueError):
    """Something outside the supported subset (or genuinely wrong YAML)."""


def load(path: str | Path) -> object:
    """Read and parse one YAML file."""
    return loads(Path(path).read_text(encoding="utf-8"))


def loads(text: str) -> object:
    """Parse YAML text. Returns None for an empty document."""
    reader = _Reader(text)
    first = reader.peek()
    if first is None:
        return None
    value = reader.parse_block(first[0])
    remainder = reader.peek()
    if remainder is not None:
        raise YamlError(f"line {remainder[2]}: unexpected indentation")
    return value


class _Reader:
    """Cursor over the raw lines; ``peek`` skips blanks and comments."""

    def __init__(self, text: str) -> None:
        self.lines = text.splitlines()
        self.index = 0
        self.document_seen = False
        self.content_seen = False

    # -- cursor -----------------------------------------------------------

    def peek(self) -> tuple[int, str, int] | None:
        """Next significant line as ``(indent, content, lineno)``."""
        while self.index < len(self.lines):
            raw = self.lines[self.index]
            lineno = self.index + 1
            self._reject_tabs(raw, lineno)
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                self.index += 1
                continue
            if stripped == "---":
                if self.document_seen or self.content_seen:
                    raise YamlError(
                        f"line {lineno}: multiple documents are not supported"
                    )
                self.document_seen = True
                self.index += 1
                continue
            self.content_seen = True
            return len(raw) - len(raw.lstrip(" ")), stripped, lineno
        return None

    def advance(self) -> None:
        self.index += 1

    def rewrite(self, indent: int, content: str) -> None:
        """Re-indent the current line, so ``- key: value`` can open a mapping."""
        self.lines[self.index] = " " * indent + content

    def read_block_scalar(self, parent_indent: int, style: str) -> str:
        """Consume the indented lines after ``key: |`` (or ``>``)."""
        collected: list[str] = []
        while self.index < len(self.lines):
            raw = self.lines[self.index]
            lineno = self.index + 1
            self._reject_tabs(raw, lineno)
            if not raw.strip():
                collected.append("")
                self.index += 1
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if indent <= parent_indent:
                break
            collected.append(raw.strip())
            self.index += 1
        while collected and collected[-1] == "":
            collected.pop()
        if style.startswith(">"):
            text = " ".join(part for part in collected if part)
        else:
            text = "\n".join(collected)
        return text if style.endswith("-") else text + "\n"

    # -- recursive descent -------------------------------------------------

    def parse_block(self, indent: int) -> object:
        line = self.peek()
        if line is None:
            return None
        if line[1] == "-" or line[1].startswith("- "):
            return self.parse_sequence(indent)
        return self.parse_mapping(indent)

    def parse_mapping(self, indent: int) -> dict:
        result: dict = {}
        while True:
            line = self.peek()
            if line is None or line[0] < indent:
                return result
            if line[0] > indent:
                raise YamlError(f"line {line[2]}: unexpected indentation")
            if line[1] == "-" or line[1].startswith("- "):
                raise YamlError(
                    f"line {line[2]}: a sequence item where a key was expected"
                )
            key, rest = _split_key(line[1], line[2])
            if key in result:
                raise YamlError(f"line {line[2]}: duplicate key {key!r}")
            self.advance()
            result[key] = self._value_for(rest, indent, line[2])

    def _value_for(self, rest: str, indent: int, lineno: int) -> object:
        """The value after ``key:``: inline, a block scalar, or a nested block."""
        if rest in _BLOCK_STYLES:
            return self.read_block_scalar(indent, rest)
        if rest != "":
            return _scalar(rest, lineno)
        nested = self.peek()
        if nested is None:
            return None
        if nested[0] > indent:
            return self.parse_block(nested[0])
        if nested[0] == indent and (nested[1] == "-" or nested[1].startswith("- ")):
            # A sequence at the same indent as its key is valid YAML.
            return self.parse_sequence(indent)
        return None

    def parse_sequence(self, indent: int) -> list:
        result: list = []
        while True:
            line = self.peek()
            if line is None or line[0] < indent:
                return result
            if line[0] > indent:
                raise YamlError(f"line {line[2]}: unexpected indentation")
            if not (line[1] == "-" or line[1].startswith("- ")):
                return result
            content = line[1][1:].strip()
            if content == "":
                self.advance()
                nested = self.peek()
                if nested is None or nested[0] <= indent:
                    result.append(None)
                else:
                    result.append(self.parse_block(nested[0]))
                continue
            if _looks_like_key(content):
                dedented = len(line[1]) - len(line[1][1:].lstrip())
                item_indent = line[0] + dedented
                self.rewrite(item_indent, content)
                result.append(self.parse_mapping(item_indent))
                continue
            self.advance()
            result.append(_scalar(content, line[2]))

    @staticmethod
    def _reject_tabs(raw: str, lineno: int) -> None:
        if "\t" in raw:
            raise YamlError(f"line {lineno}: tab characters are not supported")


def _looks_like_key(content: str) -> bool:
    # A quoted scalar is a value even when it contains a colon ('a:b').
    if content.startswith(("&", "*", "[", "{", "'", '"')):
        return False
    head, sep, _ = content.partition(":")
    return bool(sep) and bool(head.strip()) and not head.strip().startswith("-")


def _split_key(content: str, lineno: int) -> tuple[str, str]:
    if content.startswith('"') or content.startswith("'"):
        raise YamlError(f"line {lineno}: quoted keys are not supported")
    if ":" not in content:
        raise YamlError(f"line {lineno}: expected 'key: value', got {content!r}")
    key, _, rest = content.partition(":")
    key = key.strip()
    if not key:
        raise YamlError(f"line {lineno}: empty key")
    rest = rest.strip()
    if not rest.startswith(("'", '"')) and " #" in rest:
        rest = rest.split(" #", 1)[0].rstrip()
    return key, rest


def _scalar(text: str, lineno: int) -> object:
    text = text.strip()
    if text.startswith(("&", "*")):
        raise YamlError(f"line {lineno}: anchors and aliases are not supported")
    if text.startswith(("[", "{")):
        raise YamlError(f"line {lineno}: flow collections are not supported")
    if text.startswith('"'):
        if len(text) < 2 or not text.endswith('"'):
            raise YamlError(f"line {lineno}: unterminated double-quoted scalar")
        return _unescape(text[1:-1], lineno)
    if text.startswith("'"):
        if len(text) < 2 or not text.endswith("'"):
            raise YamlError(f"line {lineno}: unterminated single-quoted scalar")
        return text[1:-1].replace("''", "'")
    if ": " in text:
        # ``key: a: b`` is not YAML: a plain scalar may not contain a colon
        # followed by a space. Rejecting it keeps the parser's promise that what
        # it accepts, Home Assistant accepts too.
        raise YamlError(
            f"line {lineno}: ':' followed by a space in a plain value ({text!r}); "
            f"quote it"
        )
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if _INT.match(text):
        return int(text)
    if _FLOAT.match(text):
        return float(text)
    return text


def _unescape(text: str, lineno: int) -> str:
    escapes = {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}
    out = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= len(text):
            raise YamlError(f"line {lineno}: a trailing backslash")
        following = text[index]
        out.append(escapes.get(following, "\\" + following))
        index += 1
    return "".join(out)
