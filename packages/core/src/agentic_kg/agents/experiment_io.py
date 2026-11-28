"""Writing side of the experiment output contract.

A generated evaluation script should end by calling :func:`report`, which
validates the payload and prints exactly one machine-readable JSON object. The
helper is deliberately dependency-free (standard library only): the experiment
image copies this file beside the runner, so a script can

    from experiment_io import report

    report(
        metrics={"accuracy": 0.62, "f1": 0.58},
        verdict="promising",
        notes=["toy simulation, not a full benchmark"],
        artifacts={"rows": 1000},
    )

If a script puts a non-numeric value where a metric belongs, ``report`` does not
raise: it moves that value into ``notes`` and prints only the numeric metrics.
The reading side (:mod:`agentic_kg.agents.experiment_output`) is tolerant too,
so a script that ignores this helper still cannot crash a run.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any, Mapping, Sequence, TextIO

__all__ = ["coerce_metric_value", "coerce_metrics", "report"]

_MAX_TEXT_CHARS = 500


def _short_repr(value: Any) -> str:
    """A bounded, printable representation of a non-numeric value."""
    try:
        text = repr(value)
    except Exception:  # noqa: BLE001 - a repr must never break the report
        text = f"<unrepresentable {type(value).__name__}>"
    text = " ".join(str(text).split())
    if len(text) > _MAX_TEXT_CHARS:
        return text[:_MAX_TEXT_CHARS].rstrip() + "…"
    return text


def coerce_metric_value(value: Any) -> tuple[float | None, str]:
    """Return ``(number, note)`` for one script-provided metric value.

    ``number`` is ``None`` when the value cannot be a finite float. ``note``
    explains a coercion (numeric string, bool) or why the value was routed to
    notes (non-numeric text, NaN/Infinity, list/dict/null/bytes).
    """
    if value is None:
        return None, "null"
    if isinstance(value, bool):
        return (1.0 if value else 0.0), "bool coerced to 0/1"
    if isinstance(value, int):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None, "integer too large for a float"
        return number, ""
    if isinstance(value, float):
        if math.isnan(value):
            return None, "NaN"
        if math.isinf(value):
            return None, "Infinity"
        return value, ""
    if isinstance(value, str):
        text = value.strip()
        try:
            number = float(text)
        except ValueError:
            return None, f"non-numeric string {_short_repr(value)}"
        if math.isnan(number):
            return None, "NaN (string)"
        if math.isinf(number):
            return None, "Infinity (string)"
        return number, "numeric string coerced to float"
    return None, f"{type(value).__name__} value {_short_repr(value)}"


def coerce_metrics(
    metrics: Mapping[Any, Any] | None,
) -> tuple[dict[str, float], list[str], dict[str, str]]:
    """Split a metric mapping into numeric metrics, notes and text observations.

    Returns ``(numeric, notes, text_metrics)``. Every input entry appears in
    exactly one of the three outputs; nothing is dropped silently.
    """
    numeric: dict[str, float] = {}
    notes: list[str] = []
    text_metrics: dict[str, str] = {}
    for raw_name, value in (metrics or {}).items():
        name = str(raw_name)
        number, note = coerce_metric_value(value)
        if number is None:
            text_metrics[name] = _short_repr(value)
            notes.append(f"metric {name!r} is not numeric ({note}); shown as text")
        else:
            numeric[name] = number
            if note:
                notes.append(f"metric {name!r}: {note}")
    return numeric, notes, text_metrics


def report(
    metrics: Mapping[Any, Any] | None = None,
    *,
    verdict: str | None = None,
    notes: Sequence[Any] | None = None,
    artifacts: Any = None,
    success: bool = True,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    """Validate and print the final experiment JSON object.

    ``metrics`` is ``{name: number}``. Anything that is not a finite number is
    moved into ``notes`` instead of raising, so a generated script cannot fail
    merely because it wrote a word where a metric was expected. ``verdict`` is
    an optional human-readable label; ``notes`` is a list of strings;
    ``artifacts`` is any JSON-serialisable extra. Returns the emitted payload.
    """
    numeric, metric_notes, text_metrics = coerce_metrics(metrics)
    out_notes: list[str] = []
    for item in notes or []:
        out_notes.append(str(item))
    out_notes.extend(metric_notes)
    for name, text in text_metrics.items():
        out_notes.append(f"text metric {name!r} = {text}")

    payload: dict[str, Any] = {
        "metrics": numeric,
        "success": bool(success),
    }
    if verdict is not None:
        payload["verdict"] = str(verdict)
    if out_notes:
        payload["notes"] = out_notes
    if artifacts is not None:
        payload["artifacts"] = artifacts

    # ``allow_nan=False`` keeps the output valid JSON. Non-finite numbers were
    # already routed to notes, so this only guards an artifact payload.
    line = json.dumps(payload, default=_short_repr, allow_nan=False, sort_keys=True)
    print(line, file=stream or sys.stdout, flush=True)
    return payload
