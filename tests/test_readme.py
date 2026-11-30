"""The README must tell the truth: its command examples are executed and compared.

Every fenced ``console`` block that starts with ``$ srpce ...`` is run from the repository
root and its printed output is compared with the block. A line consisting only of ``...`` is
a wildcard for deliberately truncated output.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from pathlib import Path

import pytest

from helpers import ROOT
from srpce.cli import main

FENCE = re.compile(r"^```(\w+)\n(.*?)^```$", re.DOTALL | re.MULTILINE)
LINK = re.compile(r"\]\(([^)\s]+)\)")
DOCUMENTS = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")), ROOT / "CONTRIBUTING.md"]


def blocks(language: str) -> Iterator[str]:
    """Bodies of the README's fenced code blocks of the given language."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for match in FENCE.finditer(text):
        if match.group(1) == language:
            yield match.group(2).rstrip("\n")


def matches(expected: str, actual: str) -> bool:
    """Exact comparison, except that a ``...`` line matches any number of lines."""
    want = expected.splitlines()
    got = actual.splitlines()
    if "..." not in want:
        return want == got
    parts: list[list[str]] = [[]]
    for line in want:
        if line == "...":
            parts.append([])
        else:
            parts[-1].append(line)
    head, *middle, tail = parts
    end = len(got) - len(tail)
    if got[: len(head)] != head or end < len(head):
        return False
    if tail and got[end:] != tail:
        return False
    position = len(head)
    for segment in middle:
        if not segment:
            continue
        for start in range(position, end - len(segment) + 1):
            if got[start : start + len(segment)] == segment:
                position = start + len(segment)
                break
        else:
            return False
    return True


def split_console(block: str) -> tuple[str, str]:
    """Split a console block into its ``$ command`` line and the expected output."""
    first, _, rest = block.partition("\n")
    return first, rest


COMMANDS = [
    (first[2:], rest)
    for first, rest in map(split_console, blocks("console"))
    if first.startswith("$ srpce ")
]


def test_matcher_semantics():
    assert matches("a\nb", "a\nb")
    assert not matches("a\nb", "a\nc")
    assert matches("a\n...", "a\nb\nc")
    assert matches("...\nc", "a\nb\nc")
    assert matches("a\n...\nc", "a\nb\nc")
    assert not matches("a\n...\nd", "a\nb\nc")
    assert matches("a\n...\nc\n...\ne", "a\nb\nc\nd\ne")
    assert not matches("a\n...\ne\n...\nc", "a\nb\nc\nd\ne")
    assert not matches("a\nb\n...", "a")


def test_the_readme_contains_executable_examples():
    assert len(COMMANDS) >= 10


@pytest.mark.parametrize(("command", "expected"), COMMANDS, ids=[c for c, _ in COMMANDS])
def test_console_blocks_match_real_output(command, expected, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    argv = shlex.split(command)
    assert argv[0] == "srpce"
    code = main(argv[1:])
    output = capsys.readouterr().out.rstrip("\n")
    assert code == 0
    assert matches(expected, output), f"README output for `{command}` is out of date"


def test_embedded_mermaid_matches_the_tool_export(capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    assert main(["show", "-t", "examples/backbone.yaml", "--format", "mermaid"]) == 0
    exported = capsys.readouterr().out.rstrip("\n")
    diagrams = list(blocks("mermaid"))
    assert [d for d in diagrams if d.startswith("graph LR")] == [exported]
    assert len([d for d in diagrams if d.startswith("flowchart")]) == 1


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda p: p.name)
def test_relative_links_resolve(document: Path):
    text = document.read_text(encoding="utf-8")
    for target in LINK.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            continue
        path = (document.parent / target.split("#", 1)[0]).resolve()
        assert path.exists(), f"{document.name}: broken link {target}"
