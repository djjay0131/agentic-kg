"""Every ``gcloud`` invocation in every workflow uses a flag gcloud accepts.

The 2026-12-09 broker-token rotation stored a new signing key and then failed at
the alias step with ``unrecognized arguments: --update-aliases`` — the flag is
``--update-version-aliases``. That failure only showed up on the runner, after
real work. This test makes it fail here instead.

It is deterministic and offline: it reads a committed snapshot of the flags each
used ``gcloud`` command documents in ``--help`` (plus a tiny, documented set of
recognised-but-hidden flags). Refresh the snapshot with
``python scripts/gcloud_flag_snapshot.py --refresh`` on a machine with the Cloud
SDK; the script prints the SDK version and refuses to write if a workflow uses an
unrecognised flag.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

# Load scripts/gcloud_flag_snapshot.py as a module without polluting sys.path
# with the whole scripts/ directory (mirrors tests/test_smoke_assert.py).
_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "gcloud_flag_snapshot.py"
_spec = importlib.util.spec_from_file_location(
    "gcloud_flag_snapshot", _SCRIPT_PATH,
)
gcloud_flags = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["gcloud_flag_snapshot"] = gcloud_flags
_spec.loader.exec_module(gcloud_flags)  # type: ignore[union-attr]


def test_every_workflow_flag_is_recognised() -> None:
    problems = gcloud_flags.validate(gcloud_flags.load_snapshot())
    assert not problems, "\n".join(problems)


def test_snapshot_records_the_gcloud_version() -> None:
    snapshot = gcloud_flags.load_snapshot()
    assert snapshot["gcloud_version"]
    assert snapshot["gcloud_version"] != "unknown"
    assert snapshot["commands"], "snapshot has no commands"


def test_snapshot_knows_the_version_alias_flag() -> None:
    """The fix: the alias step must use ``--update-version-aliases``."""
    commands = gcloud_flags.load_snapshot()["commands"]
    assert "--update-version-aliases" in commands["secrets update"]
    # ``--update-aliases`` was never a gcloud flag; it must not be in the set.
    assert "--update-aliases" not in commands["secrets update"]


def test_catches_the_2026_12_09_bad_flag(tmp_path: Path) -> None:
    """A workflow using ``--update-aliases`` must be reported, not pass."""
    workflow = tmp_path / "bad.yml"
    workflow.write_text(
        """\
name: bad
on: workflow_dispatch
jobs:
  x:
    runs-on: ubuntu-latest
    steps:
      - run: gcloud secrets update SECRET --update-aliases=previous=1
""",
        encoding="utf-8",
    )
    problems = gcloud_flags.validate(gcloud_flags.load_snapshot(), tmp_path)
    assert problems, "an unrecognised flag must be reported"
    joined = "\n".join(problems)
    assert "--update-aliases" in joined
    assert "secrets update" in joined


def test_accepts_a_hidden_but_recognised_flag(tmp_path: Path) -> None:
    """``--platform`` is hidden from ``--help`` yet accepted; it must not fail."""
    workflow = tmp_path / "deploy.yml"
    workflow.write_text(
        """\
name: deploy
on: workflow_dispatch
jobs:
  x:
    runs-on: ubuntu-latest
    steps:
      - run: gcloud run deploy agentic-kg-api --platform=managed --image=img
""",
        encoding="utf-8",
    )
    assert gcloud_flags.validate(gcloud_flags.load_snapshot(), tmp_path) == []
