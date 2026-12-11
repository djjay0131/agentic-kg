"""The path resolver reads the real governance delta's Repository Layout.

The point of D-0.3 is that scripts stop transcribing directory paths.  A test
that loaded a synthetic delta would prove the parser works but not that this
repository's slots resolve, so this one reads the committed delta and asserts the
declared slots are real directories on disk.
"""

from __future__ import annotations

from pathlib import Path

from agentic_kg.paths import GOVERNANCE_DELTA, find_repo_root, load_layout

TEST_FILE = Path(__file__).resolve()


def _layout():
    return load_layout(start=TEST_FILE)


def test_anchor_resolves_from_a_file_under_the_repository() -> None:
    root = find_repo_root(TEST_FILE)
    assert (root / GOVERNANCE_DELTA).is_file()
    assert root == Path(__file__).resolve().parents[4]


def test_every_declared_slot_is_a_real_directory() -> None:
    layout = _layout()
    assert layout.slots, "the governance delta declared no slots"
    for label, path in layout.slots.items():
        assert path.is_dir(), f"{label} -> {path} is not a directory"


def test_the_two_planes_resolve_to_different_directories() -> None:
    layout = _layout()
    assert layout.features != layout.artifacts
    assert layout.features.is_relative_to(layout.root)
    assert layout.artifacts.is_relative_to(layout.root)
    assert layout.governance.is_relative_to(layout.root)
    assert layout.memory_bank.is_relative_to(layout.root)


def test_named_slots_resolve_through_their_labels() -> None:
    layout = _layout()
    assert layout.slot("Features directory") == layout.features
    assert layout.slot("Artifacts directory (the data plane)") == layout.artifacts
    assert layout.slot("Plans directory") == layout.plans
    assert layout.slot("Sprints directory") == layout.sprints
    assert layout.slot("ADR directory") == layout.adr
