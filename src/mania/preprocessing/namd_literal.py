"""Recognize comment boundaries in single-statement literal NAMD profiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class LiteralLine:
    number: int
    before_hash: str
    comment: Literal["plain", "terminal"] | None
    continued: bool

    @property
    def statement(self) -> str:
        if self.comment == "terminal":
            return self.before_hash.removesuffix(";").rstrip()
        return self.before_hash

    @property
    def nonliteral(self) -> bool:
        return self.continued or any(c in self.statement for c in "$[];{}\\\"'")


def literal_line(number: int, raw: str) -> LiteralLine:
    prefix, marker, _ = raw.partition("#")
    comment: Literal["plain", "terminal"] | None = None
    if marker:
        comment = "plain"
        if prefix.endswith(";") and not prefix.endswith("\\;"):
            comment = "terminal"
    return LiteralLine(number, prefix.strip(), comment, raw.rstrip().endswith("\\"))
