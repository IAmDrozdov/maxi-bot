"""Version order of each ecosystem, so that a range from a database can be matched locally."""

from __future__ import annotations

import re
from itertools import zip_longest
from typing import Any

from packaging.version import InvalidVersion, Version


def semver(text: str) -> tuple[Any, ...]:
    text = text.removeprefix("v").removeprefix("go").split("+")[0]
    core, _, pre = text.partition("-")
    if not pre and (m := re.fullmatch(r"([0-9.]+)((?:rc|beta|alpha)[0-9]+)", core)):
        core, pre = m[1], m[2]  # Go's own `1.27rc1`
    numbers = [int(x) if x.isdigit() else 0 for x in core.split(".")]
    numbers += [0] * (4 - len(numbers))
    parts = tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in pre.split(".") if x)
    return (*numbers[:4], 0 if pre else 1, parts)


def pep440(text: str) -> tuple[Any, ...]:
    return (Version(text),)


def _dpkg_char(c: str) -> int:
    return -1 if c == "~" else ord(c) if c.isalpha() else ord(c) + 256


def _dpkg_part(text: str) -> tuple[Any, ...]:
    """dpkg's order as a key: `~` before the end of the string, letters before the rest."""
    out: list[Any] = []
    for word, number in re.findall(r"([^0-9]*)([0-9]*)", text):
        if word or number:
            out.append((*(_dpkg_char(c) for c in word), 0))
            out.append(int(number or 0))
    return tuple(out)


class Deb:
    def __init__(self, text: str) -> None:
        epoch, sep, rest = text.partition(":")
        if not sep:
            epoch, rest = "0", text
        upstream, _, revision = rest.rpartition("-")
        if not upstream:
            upstream, revision = rest, "0"
        self.parts = (int(epoch) if epoch.isdigit() else 0, upstream, revision)

    @staticmethod
    def _compare(a: str, b: str) -> int:
        pairs = zip_longest(_dpkg_part(a), _dpkg_part(b))
        for i, (x, y) in enumerate(pairs):
            nothing: Any = (0,) if i % 2 == 0 else 0
            x = nothing if x is None else x
            y = nothing if y is None else y
            if x != y:
                return -1 if x < y else 1
        return 0

    def __lt__(self, other: Deb) -> bool:
        if self.parts[0] != other.parts[0]:
            return self.parts[0] < other.parts[0]
        order = self._compare(self.parts[1], other.parts[1])
        return (order or self._compare(self.parts[2], other.parts[2])) < 0

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Deb) and not self < other and not other < self

    def __hash__(self) -> int:
        return hash(self.parts)


APK = re.compile(
    r"(?P<nums>[0-9]+(?:\.[0-9]+)*)(?P<letter>[a-z]?)(?P<suffixes>(?:_[a-z]+[0-9]*)*)(?:-r(?P<rev>[0-9]+))?"
)
APK_SUFFIX = {"alpha": -4, "beta": -3, "pre": -2, "rc": -1, "cvs": 1, "svn": 2, "git": 3, "p": 5}


def apk(text: str) -> tuple[Any, ...]:
    m = APK.match(text)
    if not m:
        raise InvalidVersion(text)
    suffixes = [
        (APK_SUFFIX.get(name, 0), int(number or 0))
        for name, number in re.findall(r"_([a-z]+)([0-9]*)", m["suffixes"])
    ]
    numbers = tuple(int(x) for x in m["nums"].split("."))
    return (numbers, m["letter"], (*suffixes, (0, 0)), int(m["rev"] or 0))


def key(ecosystem: str, text: str) -> Any:
    """A comparable key; raises InvalidVersion for text the ecosystem cannot order."""
    family = ecosystem.split(":")[0]
    try:
        if family == "PyPI":
            return pep440(text)
        if family in ("Debian", "Ubuntu"):
            return (Deb(text),)
        return apk(text) if family == "Alpine" else semver(text)
    except (ValueError, TypeError) as e:
        raise InvalidVersion(text) from e


def same_major(ecosystem: str, old: str, new: str) -> bool:
    if ecosystem == "PyPI":
        return Version(old).major == Version(new).major
    return semver(old)[0] == semver(new)[0]
