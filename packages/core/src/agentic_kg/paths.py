"""Resolve directory slots from the governance delta's *Repository Layout*.

Design decision D-0.3 of the research-workflow patterns note: new scripts read
directory slots from the governance delta through one small resolver, locate
package data with :mod:`importlib.resources`, and take fixture locations as
arguments.  This module is that resolver.

Only the governance delta's own location is fixed here.  The governance canon
declares it, so it is the single anchor every other slot resolves against; every
other directory is read from the delta and never transcribed.  A slot this
module does not know about is still returned by :func:`load_layout`; the typed
properties are conveniences, not a whitelist.

The resolver walks up from a start directory looking for the anchor, so it works
from the repository root, from a package directory under it, or from a test that
passes its own ``start``.  It never assumes the current working directory is the
repository root and it never accepts a machine-specific absolute path.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

#: The one repository-relative path this module names.  The governance canon
#: fixes it, which is what makes it the anchor D-0.3 calls for; everything else
#: is read from the delta.
GOVERNANCE_DELTA = Path("llm") / "governance" / "governance-delta.md"

_LAYOUT_HEADING = re.compile(r"^##\s+Repository Layout\s*$")
_ANY_H2 = re.compile(r"^##\s+")
_SLOT_LINE = re.compile(r"^-\s+(?P<label>[^:]+):\s*`(?P<path>[^`]+)`\s*$")
_PARENTHETICAL = re.compile(r"\([^)]*\)")
_WHITESPACE = re.compile(r"\s+")


def find_repo_root(start: Path | str | None = None) -> Path:
    """The nearest ancestor of ``start`` that holds the governance delta.

    ``start`` defaults to the current working directory.  Walking up rather than
    importing a repository constant is what lets an installed package resolve
    slots without knowing where the checkout is.
    """
    anchor = Path.cwd() if start is None else Path(start)
    anchor = anchor.resolve()
    for candidate in (anchor, *anchor.parents):
        if (candidate / GOVERNANCE_DELTA).is_file():
            return candidate
    raise FileNotFoundError(
        f"no governance delta at {GOVERNANCE_DELTA!s} in {anchor} or any parent; "
        "run from a repository that adopts agentic-governance"
    )


def governance_delta_path(start: Path | str | None = None) -> Path:
    """The governance delta this repository binds, resolved from ``start``."""
    return find_repo_root(start) / GOVERNANCE_DELTA


def _normalise_label(label: str) -> str:
    """Fold a slot label to the key used by :class:`Layout`.

    Parentheticals are descriptive ("Artifacts directory (the data plane)"), so
    they are dropped; case and whitespace are folded so a delta that spells a
    label differently still resolves.
    """
    stripped = _PARENTHETICAL.sub(" ", label)
    return _WHITESPACE.sub(" ", stripped).strip().casefold()


@dataclass(frozen=True)
class Layout:
    """The directory slots a governance delta declares.

    ``root`` is the repository root the relative paths resolved against.
    ``slots`` is keyed by the normalised label (see :func:`_normalise_label`).
    """

    root: Path
    slots: Mapping[str, Path]

    def slot(self, label: str) -> Path:
        """The path for one declared slot, by its delta label."""
        key = _normalise_label(label)
        try:
            return self.slots[key]
        except KeyError:
            declared = ", ".join(sorted(self.slots))
            raise KeyError(
                f"no {label!r} slot in the governance delta; declared: {declared}"
            ) from None

    @property
    def governance(self) -> Path:
        return self.slot("Governance directory")

    @property
    def adr(self) -> Path:
        return self.slot("ADR directory")

    @property
    def features(self) -> Path:
        return self.slot("Features directory")

    @property
    def sprints(self) -> Path:
        return self.slot("Sprints directory")

    @property
    def plans(self) -> Path:
        return self.slot("Plans directory")

    @property
    def memory_bank(self) -> Path:
        return self.slot("Memory-bank path")

    @property
    def artifacts(self) -> Path:
        return self.slot("Artifacts directory")


def read_layout(delta_path: Path | str) -> Layout:
    """Parse the *Repository Layout* section of one governance delta."""
    path = Path(delta_path)
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    start: int | None = None
    for index, line in enumerate(lines):
        if _LAYOUT_HEADING.match(line):
            start = index + 1
            break
    if start is None:
        raise ValueError(f"{path} has no '## Repository Layout' section")

    root = path.resolve().parent
    while not (root / GOVERNANCE_DELTA).is_file() and root != root.parent:
        root = root.parent
    root = root if (root / GOVERNANCE_DELTA).is_file() else path.resolve().parent

    slots: dict[str, Path] = {}
    for line in lines[start:]:
        if _ANY_H2.match(line):
            break
        match = _SLOT_LINE.match(line)
        if match is None:
            continue
        declared = Path(match.group("path").strip())
        slots[_normalise_label(match.group("label"))] = (
            declared if declared.is_absolute() else (root / declared)
        ).resolve()
    if not slots:
        raise ValueError(f"{path} declares no repository layout slots")
    return Layout(root=root, slots=slots)


def load_layout(
    *, delta_path: Path | str | None = None, start: Path | str | None = None
) -> Layout:
    """The layout of this repository, or of an explicit delta.

    ``delta_path`` is for a caller holding the delta already (the tests); the
    default resolves the anchor from ``start`` (the current directory by
    default).
    """
    path = Path(delta_path) if delta_path is not None else governance_delta_path(start)
    return read_layout(path)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentic_kg.paths", description=__doc__)
    parser.add_argument("--delta", help="governance delta to read (default: resolve the anchor)")
    parser.add_argument("--start", help="directory to resolve the anchor from")
    parser.add_argument("--slot", help="print only this declared slot")
    args = parser.parse_args(argv)

    try:
        layout = load_layout(delta_path=args.delta, start=args.start)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.slot:
        try:
            print(layout.slot(args.slot))
        except KeyError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return 0

    payload = {
        "repo_root": str(layout.root),
        "slots": {label: str(path) for label, path in sorted(layout.slots.items())},
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(_main())


__all__ = [
    "GOVERNANCE_DELTA",
    "Layout",
    "find_repo_root",
    "governance_delta_path",
    "load_layout",
    "read_layout",
]
