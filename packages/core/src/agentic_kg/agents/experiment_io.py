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

import csv
import hashlib
import io
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence, TextIO

__all__ = [
    "BrokerError",
    "Dataset",
    "DatasetError",
    "coerce_metric_value",
    "coerce_metrics",
    "datasets",
    "llm",
    "report",
]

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


# =============================================================================
# Brokered model access (Tier 1)
# =============================================================================
#
# The sandbox has no provider key. It holds a short-lived run token minted by the
# worker for this one experiment, and calls the internal broker. The broker
# enforces the caps server-side; this helper only makes the call convenient and
# turns an over-cap rejection into a clear error.


class BrokerError(RuntimeError):
    """A brokered model call failed (auth, cap, provider or transport)."""


def _broker_env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _metadata_id_token(audience: str) -> str | None:
    """Best-effort metadata identity token for the broker audience."""
    query = urllib.parse.urlencode({"audience": audience, "format": "full"})
    url = (
        "http://metadata.google.internal/computeMetadata/v1/instance/"
        f"service-accounts/default/identity?{query}"
    )
    try:
        request = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.read().decode("utf-8")
    except Exception:  # noqa: BLE001 - no metadata server locally
        return None


def _run_id_from_token(token: str) -> str:
    try:
        _, payload, _ = token.split(".", 2)
        padding = "=" * (-len(payload) % 4)
        data = json.loads(
            __import__("base64").urlsafe_b64decode(payload + padding)
        )
        return str(data.get("run_id") or "")
    except Exception:  # noqa: BLE001 - only used to build a URL
        return ""


def _broker_call(path: str, payload: dict[str, Any] | None, *, method: str = "POST"):
    base = _broker_env("EXPERIMENT_BROKER_URL")
    token = _broker_env("EXPERIMENT_RUN_TOKEN")
    if not base or not token:
        raise BrokerError(
            "brokered model access is not configured for this experiment "
            "(EXPERIMENT_BROKER_URL / EXPERIMENT_RUN_TOKEN missing)"
        )
    headers = {
        "Content-Type": "application/json",
        "X-Experiment-Run-Token": token,
    }
    audience = _broker_env("EXPERIMENT_BROKER_AUDIENCE")
    if audience:
        identity = _metadata_id_token(audience)
        if identity:
            headers["Authorization"] = f"Bearer {identity}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        base.rstrip("/") + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - the status is the fact
            body = ""
        detail = body
        try:
            parsed = json.loads(body)
            detail = str(parsed.get("detail") or parsed.get("message") or body)
            code = str(parsed.get("code") or "")
        except (ValueError, AttributeError):
            code = ""
        label = f"{code}: " if code else ""
        raise BrokerError(
            f"broker rejected the call ({exc.code}): {label}{detail}"[:1000]
        ) from exc
    except urllib.error.URLError as exc:
        raise BrokerError(f"could not reach the broker: {exc.reason}") from exc


class _LLM:
    """Chat and embeddings through the metered broker.

    ``llm.chat(model=..., messages=[...])`` returns the assistant text.
    ``llm.embed(model=..., input=[...])`` returns a list of vectors.
    ``llm.usage()`` returns the server-side usage/cost summary.
    """

    def chat(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> str:
        result = _broker_call(
            "/internal/experiments/broker/chat",
            {
                "model": model,
                "messages": list(messages),
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
        )
        return str(result.get("content") or "")

    def completion(
        self,
        *,
        model: str,
        prompt: str,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        system: str | None = None,
    ) -> str:
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return self.chat(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )

    def embed(self, *, model: str, input: str | Sequence[str]) -> list[list[float]]:
        result = _broker_call(
            "/internal/experiments/broker/embed",
            {"model": model, "input": input},
        )
        return [list(vector) for vector in result.get("embeddings") or []]

    def usage(self) -> dict[str, Any]:
        token = _broker_env("EXPERIMENT_RUN_TOKEN")
        run_id = _run_id_from_token(token)
        if not run_id:
            raise BrokerError("EXPERIMENT_RUN_TOKEN is missing or malformed")
        return _broker_call(
            f"/internal/experiments/broker/usage/{run_id}", None, method="GET"
        )


llm = _LLM()


# =============================================================================
# Curated datasets (Tier 2)
# =============================================================================


class DatasetError(RuntimeError):
    """A requested dataset is unknown, unavailable or failed its hash check."""


class Dataset:
    """One loaded, manifest-verified dataset subset."""

    def __init__(
        self,
        *,
        name: str,
        rows: list[dict[str, Any]],
        task: str,
        version: str,
        licence: str,
        source: str,
        path: str = "",
    ) -> None:
        self.name = name
        self.rows = rows
        self.task = task
        self.version = version
        self.licence = licence
        self.source = source
        self.path = path

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def __getitem__(self, index):
        return self.rows[index]

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "task": self.task,
            "version": self.version,
            "licence": self.licence,
            "source": self.source,
            "rows": len(self.rows),
        }


def _manifest_candidates() -> list[Path]:
    candidates: list[Path] = []
    explicit = _broker_env("EXPERIMENT_DATASETS_MANIFEST")
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path(__file__).resolve().with_name("experiment_datasets.json"))
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "config" / "experiment_datasets.json"
        if candidate.is_file():
            candidates.append(candidate)
            break
    # CI installs the package into site-packages but runs from the checkout.
    candidates.append(Path.cwd() / "config" / "experiment_datasets.json")
    return candidates


def _load_manifest() -> dict[str, Any]:
    for candidate in _manifest_candidates():
        if not candidate.is_file():
            continue
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        datasets_map = parsed.get("datasets") if isinstance(parsed, dict) else None
        if isinstance(datasets_map, dict):
            return datasets_map
    raise DatasetError(
        "dataset manifest is not present in this experiment image"
    )


def _dataset_dirs() -> list[Path]:
    dirs: list[Path] = []
    configured = _broker_env("EXPERIMENT_DATASETS_DIR")
    if configured:
        dirs.append(Path(configured))
    # The image copies the repo's config/datasets to /app/datasets.
    dirs.append(Path("/app/datasets"))
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "config" / "datasets"
        if candidate.is_dir():
            dirs.append(candidate)
            break
    # CI installs the package into site-packages but runs from the checkout.
    dirs.append(Path.cwd() / "config" / "datasets")
    return dirs


def _download_from_bucket(entry: Mapping[str, Any], name: str) -> bytes | None:
    """Download a dataset object from the read-only datasets bucket.

    Uses the experiment runtime's metadata credentials and the image's Google
    client. Returns ``None`` when no bucket is configured; raises
    ``DatasetError`` when a configured bucket cannot serve the object.
    """
    bucket = _broker_env("EXPERIMENT_DATASETS_BUCKET")
    if not bucket:
        return None
    key = _broker_env("EXPERIMENT_DATASETS_PREFIX").strip("/")
    key = f"{key}/{entry.get('file') or name}" if key else str(entry.get("file") or name)
    try:
        from google.cloud import storage  # type: ignore
    except Exception as exc:  # noqa: BLE001 - image without the client
        raise DatasetError(
            "dataset bucket is configured but the image has no GCS client"
        ) from exc
    try:
        client = storage.Client()
        blob = client.bucket(bucket).blob(key)
        return blob.download_as_bytes(timeout=60)
    except Exception as exc:  # noqa: BLE001 - report a clean reason
        raise DatasetError(
            f"could not download dataset {name!r} from gs://{bucket}/{key}: "
            f"{type(exc).__name__}"
        ) from exc


def _parse_dataset(raw: bytes, fmt: str, name: str) -> list[dict[str, Any]]:
    text = raw.decode("utf-8", errors="replace")
    try:
        if fmt == "jsonl":
            return [
                json.loads(line)
                for line in text.splitlines()
                if line.strip()
            ]
        if fmt == "json":
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [row for row in parsed if isinstance(row, dict)]
            if isinstance(parsed, dict):
                return [parsed]
            return [{"value": parsed}]
        if fmt == "csv":
            return [dict(row) for row in csv.DictReader(io.StringIO(text))]
    except (ValueError, csv.Error) as exc:
        raise DatasetError(f"dataset {name!r} is not valid {fmt}: {exc}") from exc
    raise DatasetError(f"dataset {name!r} has unsupported format {fmt!r}")


def _verify_hash(raw: bytes, expected: str | None, name: str) -> None:
    if not expected:
        return
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected:
        raise DatasetError(
            f"dataset {name!r} hash mismatch (expected {expected[:12]}…, "
            f"got {digest[:12]}…)"
        )


class _Datasets:
    """Load a manifest-verified dataset subset by name."""

    def list(self) -> list[dict[str, Any]]:
        manifest = _load_manifest()
        return [
            {
                "name": name,
                "task": str(entry.get("task") or ""),
                "version": str(entry.get("version") or ""),
                "licence": str(entry.get("licence") or ""),
            }
            for name, entry in sorted(manifest.items())
            if isinstance(entry, dict)
        ]

    def load(self, name: str) -> Dataset:
        manifest = _load_manifest()
        entry = manifest.get(name)
        if not isinstance(entry, dict):
            raise DatasetError(
                f"dataset {name!r} is not in the curated manifest "
                f"({sorted(manifest)})"
            )
        filename = str(entry.get("file") or f"{name}.jsonl")
        raw: bytes | None = None
        path = ""
        for directory in _dataset_dirs():
            candidate = directory / filename
            if candidate.is_file():
                raw = candidate.read_bytes()
                path = str(candidate)
                break
        if raw is None:
            raw = _download_from_bucket(entry, name)
        if raw is None:
            raise DatasetError(
                f"dataset {name!r} is in the manifest but its file is not "
                "available (no EXPERIMENT_DATASETS_DIR and no read-only bucket)"
            )
        _verify_hash(raw, entry.get("sha256"), name)
        rows = _parse_dataset(raw, str(entry.get("format") or "jsonl"), name)
        return Dataset(
            name=name,
            rows=rows,
            task=str(entry.get("task") or ""),
            version=str(entry.get("version") or ""),
            licence=str(entry.get("licence") or ""),
            source=str(entry.get("source") or ""),
            path=path,
        )


datasets = _Datasets()
