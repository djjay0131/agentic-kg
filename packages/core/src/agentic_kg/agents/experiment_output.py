"""Tolerant reading side of the experiment output contract.

Nothing a generated script prints may crash a workflow run. A script can print
valid JSON, a JSON object surrounded by other text, several JSON lines, no JSON
at all, truncated JSON, ``NaN``/``Infinity``, non-UTF-8 bytes, or a couple of
megabytes of log output. This module turns any of those into an
:class:`ExperimentOutput` with:

* ``metrics`` -- finite numeric metrics only (``name -> float``);
* ``text_metrics`` -- values the script supplied that are not numbers
  (``name -> printable text``), preserved rather than dropped;
* ``observations`` -- free-text metrics, ``notes`` from the script, and parse
  notes, ready for the review gate;
* ``verdict`` -- an optional script-supplied label;
* ``parse_notes`` -- what was coerced, ignored or truncated.

The parser never raises. The writer side of the same contract is
:mod:`agentic_kg.agents.experiment_io`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

from agentic_kg.agents.experiment_io import _short_repr, coerce_metric_value

logger = logging.getLogger(__name__)

__all__ = ["ExperimentOutput", "parse_experiment_output"]

#: Never scan more than this many characters of stdout. A script that prints
#: megabytes of logs is still interpreted from its tail (where the result
#: usually is); the prefix is summarised in ``parse_notes``.
_MAX_SCAN_CHARS = 2_000_000
#: Bound work for a pathological stream full of ``{`` characters.
_MAX_OBJECTS = 50
_MAX_ATTEMPTS = 1000
#: Do not attempt ``json.loads`` on a candidate larger than this.
_MAX_OBJECT_CHARS = 1_000_000
#: Keys that mark a wrapper object rather than a bare ``{name: value}`` map.
_WRAPPER_KEYS = frozenset({"metrics", "verdict", "notes", "artifacts", "success"})
#: Recognised verdicts (kept in sync with ``EvaluationResult.validate_verdict``).
_VERDICTS = frozenset(
    {"promising", "inconclusive", "not_viable", "infrastructure_failed"}
)


@dataclass
class ExperimentOutput:
    """A tolerant view of one experiment's printed output."""

    metrics: dict[str, float] = field(default_factory=dict)
    text_metrics: dict[str, str] = field(default_factory=dict)
    observations: list[str] = field(default_factory=list)
    parse_notes: list[str] = field(default_factory=list)
    verdict: str | None = None
    notes: list[str] = field(default_factory=list)
    artifacts: Any = None
    raw: dict[str, Any] = field(default_factory=dict)
    found: bool = False

    @property
    def has_metrics(self) -> bool:
        return bool(self.metrics or self.text_metrics)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _iter_json_objects(text: str) -> Iterator[tuple[str, str]]:
    """Yield ``(candidate, error)`` for each top-level ``{...}`` run in ``text``.

    A candidate is yielded only when braces balance outside strings. The caller
    tries ``json.loads`` on it, so surprising input becomes a parse note instead
    of an exception. ``error`` is non-empty when a run was unterminated.
    """
    index = 0
    length = len(text)
    produced = 0
    attempts = 0
    while index < length and produced < _MAX_OBJECTS:
        start = text.find("{", index)
        if start == -1:
            return
        attempts += 1
        if attempts > _MAX_ATTEMPTS:
            return
        depth = 0
        in_string = False
        escaped = False
        end = -1
        for position in range(start, length):
            char = text[position]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = position + 1
                    break
        if end == -1:
            # Try a later ``{``: logs often contain a stray brace before the
            # real result on the next line.
            yield text[start:start + 200], "unterminated JSON object ignored"
            index = start + 1
            continue
        candidate = text[start:end]
        if len(candidate) <= _MAX_OBJECT_CHARS:
            yield candidate, ""
            produced += 1
        else:
            yield "", "JSON object too large to parse; ignored"
        index = end


def _looks_like_metrics_map(obj: Mapping[Any, Any]) -> bool:
    if not obj:
        return False
    if any(key in _WRAPPER_KEYS for key in obj):
        return False
    # A metrics map holds scalars (or values we will route to text). A nested
    # result object such as result.json has top-level metadata keys instead.
    return all(not isinstance(value, Mapping) for value in obj.values())


def _add_metadata(
    output: ExperimentOutput, obj: Mapping[Any, Any]
) -> None:
    """Fold one wrapper/base object into ``output``."""
    if "metrics" in obj and isinstance(obj.get("metrics"), Mapping):
        _add_metrics(output, obj["metrics"])
    elif "metrics" in obj and obj.get("metrics") is not None:
        output.parse_notes.append(
            "'metrics' was not an object; treated the whole object as metrics"
        )
        _add_metrics(output, obj)
    elif _looks_like_metrics_map(obj):
        _add_metrics(output, obj)

    verdict = obj.get("verdict")
    if isinstance(verdict, str) and verdict.strip():
        normalized = verdict.strip().lower().replace(" ", "_")
        if normalized in _VERDICTS:
            output.verdict = normalized
        else:
            output.parse_notes.append(
                f"unrecognised verdict {_short_repr(verdict)} ignored"
            )

    notes = obj.get("notes")
    if isinstance(notes, (list, tuple)):
        for item in notes:
            output.notes.append(_as_text(item))
    elif isinstance(notes, str) and notes.strip():
        output.notes.append(notes)

    if "artifacts" in obj:
        output.artifacts = obj.get("artifacts")


def _add_metrics(output: ExperimentOutput, metrics: Mapping[Any, Any]) -> None:
    output.found = True
    for raw_name, value in metrics.items():
        name = str(raw_name)
        number, note = coerce_metric_value(value)
        if number is None:
            output.text_metrics[name] = _short_repr(value)
            output.parse_notes.append(
                f"metric {name!r} is not numeric ({note}); shown as text"
            )
            continue
        output.metrics[name] = number
        if note:
            output.parse_notes.append(f"metric {name!r}: {note}")


def _collect_from_text(output: ExperimentOutput, text: str) -> None:
    if len(text) > _MAX_SCAN_CHARS:
        output.parse_notes.append(
            f"stdout was {len(text)} chars; scanned only the last "
            f"{_MAX_SCAN_CHARS}"
        )
        text = text[-_MAX_SCAN_CHARS:]
    parsed_any = False
    for candidate, error in _iter_json_objects(text):
        if error:
            output.parse_notes.append(error)
            continue
        try:
            obj = json.loads(candidate)
        except (json.JSONDecodeError, ValueError, RecursionError):
            output.parse_notes.append("a JSON-like fragment was not valid JSON")
            continue
        if not isinstance(obj, Mapping):
            continue
        parsed_any = True
        output.raw.update(obj)
        _add_metadata(output, obj)
    if not parsed_any and text.strip():
        output.parse_notes.append("no complete JSON object found in output")


def parse_experiment_output(
    stdout: Any = "",
    metrics: Any = None,
    *,
    stderr: Any = "",
) -> ExperimentOutput:
    """Interpret a sandbox result's output without ever raising.

    ``metrics`` is the backend's parsed ``metrics.json`` payload when it has
    one; ``stdout`` is always inspected as well. ``stderr`` is only used to
    note that the script wrote to stderr when no metrics were found.
    """
    output = ExperimentOutput()
    try:
        if isinstance(metrics, Mapping):
            output.raw.update(dict(metrics))
            _add_metadata(output, metrics)
        elif metrics not in (None, {}, ""):
            output.parse_notes.append(
                f"metrics payload was {type(metrics).__name__}, not an object"
            )

        _collect_from_text(output, _as_text(stdout))

        # A script may set ``success`` explicitly; keep it as an observation
        # rather than a metric so it is visible but never treated as a number.
        success = output.raw.get("success") if isinstance(output.raw, dict) else None
        if isinstance(success, bool):
            output.observations.append(f"script reported success={success}")

        output.observations.extend(output.notes)
        if not output.has_metrics and not output.parse_notes:
            output.parse_notes.append("no metrics found in experiment output")
        elif not output.has_metrics and _as_text(stderr).strip():
            output.parse_notes.append(
                "no metrics found; the script wrote to stderr"
            )
    except Exception as exc:  # noqa: BLE001 - parsing may never crash a run
        logger.warning("could not fully interpret experiment output: %s", exc)
        output.parse_notes.append(
            f"output interpretation stopped early: {type(exc).__name__}: {exc}"
        )
    output.observations = _dedupe(output.observations)
    output.parse_notes = _dedupe(output.parse_notes)
    return output


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
