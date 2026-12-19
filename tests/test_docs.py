from __future__ import annotations

from pathlib import Path

import pytest


def test_why_rst_headings_are_preceded_by_blank_lines() -> None:
    lines = (Path(__file__).parents[1] / "docs" / "why.rst").read_text().splitlines()
    errors = []
    for index in range(1, len(lines)):
        line = lines[index]
        if len(line) >= 3 and len(set(line)) == 1 and line[0] in "-+=":
            if index >= 2 and lines[index - 2].strip():
                errors.append(f"line {index}: {lines[index - 1]!r}")

    if errors:
        pytest.fail(
            "Section headings not preceded by a blank line: " + ", ".join(errors)
        )
