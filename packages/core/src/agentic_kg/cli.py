#!/usr/bin/env python3
"""
CLI for the Agentic Knowledge Graph extraction pipeline.

Usage:
    # Extract problems from a local PDF
    python -m agentic_kg.cli extract --file paper.pdf

    # Extract from a PDF URL
    python -m agentic_kg.cli extract --url https://arxiv.org/pdf/2401.12345.pdf

    # Extract with metadata
    python -m agentic_kg.cli extract --file paper.pdf --title "My Paper" --doi "10.1234/test"

    # Batch extract from a JSON/CSV file
    python -m agentic_kg.cli extract --batch papers.json

    # Extract with JSON output
    python -m agentic_kg.cli extract --file paper.pdf --json
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional

from agentic_kg.extraction.batch import BatchConfig
from agentic_kg.extraction.pipeline import (
    PaperProcessingResult,
    PipelineConfig,
    get_pipeline,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def print_result(result: PaperProcessingResult, as_json: bool = False) -> None:
    """Print extraction result to stdout."""
    if as_json:
        output = {
            "success": result.success,
            "paper_title": result.paper_title,
            "paper_doi": result.paper_doi,
            "sections": result.section_count,
            "problems": result.problem_count,
            "relations": result.relation_count,
            "duration_ms": round(result.total_duration_ms, 1),
            "stages": [
                {
                    "stage": s.stage,
                    "success": s.success,
                    "duration_ms": round(s.duration_ms, 1),
                    "error": s.error,
                }
                for s in result.stages
            ],
            "extracted_problems": [
                {
                    "statement": p.statement,
                    "domain": p.domain,
                    "confidence": p.confidence,
                    "quoted_text": p.quoted_text[:200],
                }
                for p in result.get_problems()
            ],
        }
        print(json.dumps(output, indent=2))
        return

    # Human-readable output
    status = "SUCCESS" if result.success else "FAILED"
    print(f"\n{'='*60}")
    print(f"Extraction Result: {status}")
    print(f"{'='*60}")

    if result.paper_title:
        print(f"  Paper: {result.paper_title}")
    if result.paper_doi:
        print(f"  DOI:   {result.paper_doi}")

    print(f"\n  Sections identified: {result.section_count}")
    print(f"  Problems extracted:  {result.problem_count}")
    print(f"  Relations found:     {result.relation_count}")
    print(f"  Total time:          {result.total_duration_ms:.0f}ms")

    # Stage details
    print("\n  Pipeline Stages:")
    for stage in result.stages:
        icon = "+" if stage.success else "x"
        print(f"    [{icon}] {stage.stage} ({stage.duration_ms:.0f}ms)")
        if stage.error:
            print(f"        Error: {stage.error}")

    # Problems
    problems = result.get_problems()
    if problems:
        print("\n  Extracted Problems:")
        for i, p in enumerate(problems, 1):
            conf_bar = "#" * int(p.confidence * 10)
            print(f"\n    {i}. [{p.confidence:.2f}] {conf_bar}")
            print(f"       {p.statement[:120]}{'...' if len(p.statement) > 120 else ''}")
            if p.domain:
                print(f"       Domain: {p.domain}")

    print()


async def extract_from_file(
    file_path: str,
    title: Optional[str],
    doi: Optional[str],
    authors: Optional[list[str]],
    config: PipelineConfig,
    as_json: bool,
) -> None:
    """Extract problems from a local PDF file."""
    path = Path(file_path)
    if not path.exists():
        print(f"Error: File not found: {file_path}", file=sys.stderr)
        sys.exit(1)

    if not as_json:
        print(f"Extracting from: {path.name}")

    pipeline = get_pipeline(config=config)
    result = await pipeline.process_pdf_file(
        file_path=path,
        paper_title=title or path.stem,
        paper_doi=doi,
        authors=authors or [],
    )
    print_result(result, as_json=as_json)


async def extract_from_url(
    url: str,
    title: Optional[str],
    doi: Optional[str],
    authors: Optional[list[str]],
    config: PipelineConfig,
    as_json: bool,
) -> None:
    """Extract problems from a PDF URL."""
    if not as_json:
        print(f"Extracting from URL: {url}")

    pipeline = get_pipeline(config=config)
    result = await pipeline.process_pdf_url(
        url=url,
        paper_title=title,
        paper_doi=doi,
        authors=authors or [],
    )
    print_result(result, as_json=as_json)


async def extract_from_text(
    text: str,
    title: Optional[str],
    doi: Optional[str],
    config: PipelineConfig,
    as_json: bool,
) -> None:
    """Extract problems from raw text (read from stdin or argument)."""
    if not as_json:
        print(f"Extracting from text ({len(text)} chars)")

    pipeline = get_pipeline(config=config)
    result = await pipeline.process_text(
        text=text,
        paper_title=title or "Direct text input",
        paper_doi=doi,
    )
    print_result(result, as_json=as_json)


async def extract_batch(
    file_path: str,
    config: PipelineConfig,
    batch_config: BatchConfig,
    as_json: bool,
) -> None:
    """Extract problems from multiple papers listed in a file."""
    path = Path(file_path)
    if not path.exists():
        print(f"Error: File not found: {file_path}", file=sys.stderr)
        sys.exit(1)

    # Parse batch file
    papers = []
    if path.suffix == ".json":
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                papers = data
            elif isinstance(data, dict) and "papers" in data:
                papers = data["papers"]
            else:
                print("Error: JSON must be a list or have a 'papers' key", file=sys.stderr)
                sys.exit(1)
    elif path.suffix == ".csv":
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    parts = line.split(",")
                    if len(parts) >= 1:
                        entry = parts[0].strip().strip('"')
                        if entry.lower() not in ("url", "path", "doi", "file"):
                            papers.append(
                                {"url": entry}
                                if entry.startswith("http")
                                else {"path": entry}
                            )
    elif path.suffix == ".txt":
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    papers.append({"url": line} if line.startswith("http") else {"path": line})
    else:
        print(f"Error: Unsupported file format: {path.suffix}", file=sys.stderr)
        sys.exit(1)

    if not papers:
        print("No papers found in file", file=sys.stderr)
        sys.exit(1)

    if not as_json:
        print(f"Found {len(papers)} papers to process")

    # Process each paper
    pipeline = get_pipeline(config=config)
    results = []
    for i, paper in enumerate(papers, 1):
        paper_url = paper.get("url")
        paper_path = paper.get("path")
        paper_title = paper.get("title")
        paper_doi = paper.get("doi")
        paper_authors = paper.get("authors", [])

        if not as_json:
            source = paper_url or paper_path or "unknown"
            print(f"\n[{i}/{len(papers)}] Processing: {source}")

        if paper_url:
            result = await pipeline.process_pdf_url(
                url=paper_url,
                paper_title=paper_title,
                paper_doi=paper_doi,
                authors=paper_authors,
            )
        elif paper_path:
            result = await pipeline.process_pdf_file(
                file_path=paper_path,
                paper_title=paper_title or Path(paper_path).stem,
                paper_doi=paper_doi,
                authors=paper_authors,
            )
        else:
            if not as_json:
                print("  Skipped: no url or path")
            continue

        results.append(result)

        if not as_json:
            status = "OK" if result.success else "FAILED"
            print(f"  [{status}] {result.problem_count} problems extracted")

    # Summary
    total = len(results)
    succeeded = sum(1 for r in results if r.success)
    total_problems = sum(r.problem_count for r in results)

    if as_json:
        output = {
            "total": total,
            "succeeded": succeeded,
            "failed": total - succeeded,
            "total_problems": total_problems,
            "results": [
                {
                    "paper_title": r.paper_title,
                    "success": r.success,
                    "problems": r.problem_count,
                }
                for r in results
            ],
        }
        print(json.dumps(output, indent=2))
    else:
        print(f"\n{'='*60}")
        print("Batch Complete")
        print(f"{'='*60}")
        print(f"  Total:    {total}")
        print(f"  Succeeded: {succeeded}")
        print(f"  Failed:    {total - succeeded}")
        print(f"  Problems:  {total_problems}")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="agentic-kg",
        description="Agentic Knowledge Graph - Research Problem Extraction",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Extract command
    extract = subparsers.add_parser(
        "extract",
        help="Extract research problems from papers",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Input options (mutually exclusive)
    input_group = extract.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--file", help="Path to a local PDF file")
    input_group.add_argument("--url", help="URL to a PDF file")
    input_group.add_argument("--text", help="Raw text to extract from (use - for stdin)")
    input_group.add_argument("--batch", help="Batch file (JSON, CSV, or TXT) with paper list")

    # Paper metadata
    extract.add_argument("--title", help="Paper title")
    extract.add_argument("--doi", help="Paper DOI")
    extract.add_argument("--authors", nargs="+", help="Paper authors")

    # Pipeline configuration
    extract.add_argument(
        "--min-confidence", type=float, default=0.0,
        help="Minimum confidence threshold for reported problems (default: 0.0)",
    )
    extract.add_argument(
        "--skip-relations", action="store_true",
        help="Skip relation extraction between problems",
    )
    extract.add_argument(
        "--min-section-length", type=int, default=100,
        help="Minimum section length in characters (default: 100)",
    )

    # Batch options
    extract.add_argument(
        "--max-concurrent", type=int, default=3,
        help="Maximum concurrent extractions for batch (default: 3)",
    )

    # Output options
    extract.add_argument(
        "--json", action="store_true", dest="json_output",
        help="Output results as JSON",
    )
    extract.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable verbose logging",
    )

    # Ingest command
    ingest = subparsers.add_parser(
        "ingest",
        help="Search for papers and ingest into knowledge graph",
    )
    ingest.add_argument(
        "--query", help="Search query for paper discovery",
    )
    ingest.add_argument(
        "--dois", nargs="+", metavar="DOI",
        help="SM-10: ingest specific papers by DOI (space-separated), resolved "
             "via the by-DOI path. Mutually exclusive with --query.",
    )
    ingest.add_argument(
        "--dois-file",
        help="SM-10: path to a file of DOIs (one per line; '#' comments and "
             "blank lines ignored). Mutually exclusive with --query.",
    )
    ingest.add_argument(
        "--limit", type=int, default=20,
        help="Maximum papers to fetch (default: 20). Ignored with --dois.",
    )
    ingest.add_argument(
        "--sources", nargs="+",
        help="API sources to search (e.g., semantic_scholar arxiv openalex)",
    )
    ingest.add_argument(
        "--dry-run", action="store_true",
        help="Search only — don't extract or write to KG",
    )
    ingest.add_argument(
        "--no-agent-workflow", action="store_true",
        help="Disable agent workflows for MEDIUM/LOW confidence matches",
    )
    ingest.add_argument(
        "--sanity-check-only", action="store_true",
        help="Run sanity checks against existing graph (no ingestion)",
    )
    ingest.add_argument(
        "--min-confidence", type=float, default=0.5,
        help="Minimum extraction confidence to integrate (default: 0.5)",
    )
    ingest.add_argument(
        "--json", action="store_true", dest="json_output",
        help="Output results as JSON",
    )
    ingest.add_argument(
        "--force-rewrite", action="store_true", dest="force_rewrite",
        help=(
            "Re-ingest papers that already exist in the graph: purge each "
            "paper's extraction footprint before extracting again. Required "
            "to override the guardrail that prevents collateral loss of "
            "non-extraction edges (manual SOLVED_BY, human-curated tags). "
            "See E-8 AC-13."
        ),
    )
    ingest.add_argument(
        "--no-populate-citations",
        action="store_false", dest="populate_citations", default=True,
        help=(
            "Skip citation graph population during paper import. "
            "Without this flag, PaperImporter fetches the paper's "
            "Semantic Scholar references and creates CITES edges + "
            "stub Paper nodes (E-8 V2 default). Pass to disable "
            "during bulk runs when S2 is rate-limiting."
        ),
    )
    ingest.add_argument(
        "--no-extract-entities",
        action="store_false", dest="extract_entities", default=True,
        help=(
            "Skip the 4 entity extractors (Topic, ResearchConcept, "
            "Model, Method) AND the cross-entity normalizer. Falls back "
            "to V1 problem-only behavior. Adds zero LLM calls vs ~5-6 "
            "per paper with extraction on. Entity-pipeline-orchestration "
            "AC-13."
        ),
    )
    ingest.add_argument(
        "--no-normalize-cross-entity",
        action="store_false",
        dest="normalize_cross_entity_collisions",
        default=True,
        help=(
            "Run the 4 entity extractors but skip the cross-entity "
            "routing LLM (E-7). Concept <-> Method double-edges may land "
            "in the graph; trade quality for cost ceiling."
        ),
    )
    ingest.add_argument(
        "--force-reextract",
        action="store_true", dest="force_reextract", default=False,
        help=(
            "Bypass the per-paper skip check that avoids re-running "
            "entity extraction on previously-complete papers under the "
            "current taxonomy. Use after prompt reworks or extractor "
            "changes when you want all papers re-extracted without "
            "going through the AC-13 purge path. Default off."
        ),
    )
    ingest.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable verbose logging",
    )

    # load-taxonomy command (E-1)
    load_taxonomy_cmd = subparsers.add_parser(
        "load-taxonomy",
        help="Load seed taxonomy YAML into the knowledge graph",
    )
    load_taxonomy_cmd.add_argument(
        "--file",
        help="Path to a taxonomy YAML file (defaults to bundled seed_taxonomy.yml)",
    )
    load_taxonomy_cmd.add_argument(
        "--skip-embeddings", action="store_true",
        help="Skip embedding generation (faster, useful for tests)",
    )
    load_taxonomy_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # export-taxonomy command (E-1)
    export_taxonomy_cmd = subparsers.add_parser(
        "export-taxonomy",
        help="Export current taxonomy from the KG to YAML",
    )
    export_taxonomy_cmd.add_argument(
        "--file", required=True, help="Output YAML file path",
    )
    export_taxonomy_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # assign-topic command (E-1)
    assign_topic_cmd = subparsers.add_parser(
        "assign-topic",
        help="Assign a Problem/ProblemMention/ProblemConcept/Paper to a Topic",
    )
    assign_topic_cmd.add_argument(
        "--entity-id", required=True,
        help="Entity identifier (Paper uses its DOI)",
    )
    assign_topic_cmd.add_argument(
        "--topic-id", required=True, help="Target Topic id",
    )
    assign_topic_cmd.add_argument(
        "--entity-label", default="Problem",
        choices=["Problem", "ProblemMention", "ProblemConcept", "Paper"],
        help="Source node label (default: Problem)",
    )
    assign_topic_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # create-concept command (E-2)
    create_concept_cmd = subparsers.add_parser(
        "create-concept",
        help="Create a ResearchConcept (with embedding-based dedup)",
    )
    create_concept_cmd.add_argument(
        "--name", required=True, help="Concept name (>=2 chars)",
    )
    create_concept_cmd.add_argument(
        "--description", default=None,
        help="Optional description for richer embeddings",
    )
    create_concept_cmd.add_argument(
        "--aliases", default=None,
        help="Comma-separated list of alternative names",
    )
    create_concept_cmd.add_argument(
        "--threshold", type=float, default=None,
        help="Override the cosine dedup threshold (default 0.90)",
    )
    create_concept_cmd.add_argument(
        "--no-generate-description",
        action="store_false", dest="generate_description", default=True,
        help=(
            "Skip LLM-generated descriptions when --description is omitted. "
            "Without this flag the CLI calls an LLM to generate a description "
            "(E-6); requires OPENAI_API_KEY."
        ),
    )
    create_concept_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # calibrate-concepts command (E-2 AC-12)
    calibrate_concepts_cmd = subparsers.add_parser(
        "calibrate-concepts",
        help=(
            "Run the ResearchConcept dedup threshold calibration study "
            "against a labeled pair fixture"
        ),
    )
    calibrate_concepts_cmd.add_argument(
        "--pairs",
        default=None,
        help="Path to a YAML pair fixture (defaults to bundled fixture)",
    )
    calibrate_concepts_cmd.add_argument(
        "--thresholds",
        default=None,
        help=(
            "Comma-separated list of thresholds to sweep (defaults to a "
            "reasonable 0.70-0.96 sweep)"
        ),
    )
    calibrate_concepts_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # link-concept command (E-2)
    link_concept_cmd = subparsers.add_parser(
        "link-concept",
        help="Link a ProblemConcept or Paper to a ResearchConcept",
    )
    link_concept_cmd.add_argument(
        "--concept-id", required=True, help="Target ResearchConcept id",
    )
    link_concept_cmd.add_argument(
        "--entity-id", required=True,
        help="ProblemConcept id for INVOLVES_CONCEPT, Paper DOI for DISCUSSES",
    )
    link_concept_cmd.add_argument(
        "--rel-type", default="INVOLVES_CONCEPT",
        choices=["INVOLVES_CONCEPT", "DISCUSSES"],
        help="Relationship type (default: INVOLVES_CONCEPT)",
    )
    link_concept_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # load-models command (E-3)
    load_models_cmd = subparsers.add_parser(
        "load-models",
        help="Load canonical Model seed YAML into the knowledge graph",
    )
    load_models_cmd.add_argument(
        "--file", default=None,
        help="Path to a Model seed YAML (defaults to the bundled seed_models.yml)",
    )
    load_models_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # create-model command (E-3)
    create_model_cmd = subparsers.add_parser(
        "create-model",
        help="Create a Model (with embedding-based dedup + canonical protection)",
    )
    create_model_cmd.add_argument(
        "--name", required=True, help="Model name (>=2 chars)",
    )
    create_model_cmd.add_argument(
        "--description", default=None,
        help="Optional description for richer embeddings",
    )
    create_model_cmd.add_argument(
        "--aliases", default=None,
        help="Comma-separated list of alternative names",
    )
    create_model_cmd.add_argument(
        "--architecture", default=None,
        help="Architecture family (e.g., transformer, cnn, gnn)",
    )
    create_model_cmd.add_argument(
        "--model-type", default=None, dest="model_type",
        help="Model type (e.g., language_model, vision_model, multimodal)",
    )
    create_model_cmd.add_argument(
        "--year-introduced", default=None, type=int, dest="year_introduced",
        help="Year the model was first introduced",
    )
    create_model_cmd.add_argument(
        "--canonical", action="store_true", dest="is_canonical",
        help="Mark this as a canonical Model (write-protected during dedup)",
    )
    create_model_cmd.add_argument(
        "--threshold", type=float, default=None,
        help="Override the cosine dedup threshold (default 0.95)",
    )
    create_model_cmd.add_argument(
        "--no-generate-description",
        action="store_false", dest="generate_description", default=True,
        help=(
            "Skip LLM-generated descriptions when --description is omitted. "
            "Without this flag the CLI calls an LLM to generate a description "
            "(E-6); requires OPENAI_API_KEY."
        ),
    )
    create_model_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # link-model command (E-3)
    link_model_cmd = subparsers.add_parser(
        "link-model",
        help="Link a Paper to a Model via USES_MODEL",
    )
    link_model_cmd.add_argument(
        "--paper-doi", required=True, dest="paper_doi",
        help="Source Paper DOI",
    )
    link_model_cmd.add_argument(
        "--model-id", required=True, dest="model_id",
        help="Target Model id",
    )
    link_model_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # create-method command (E-4)
    create_method_cmd = subparsers.add_parser(
        "create-method",
        help="Create a Method (with embedding-based dedup; E-2-shape, no canonical)",
    )
    create_method_cmd.add_argument(
        "--name", required=True, help="Method name (>=2 chars)",
    )
    create_method_cmd.add_argument(
        "--description", default=None,
        help="Optional description for richer embeddings",
    )
    create_method_cmd.add_argument(
        "--aliases", default=None,
        help="Comma-separated list of alternative names",
    )
    create_method_cmd.add_argument(
        "--method-type", default=None, dest="method_type",
        help="Method type (e.g., training, evaluation, data_processing)",
    )
    create_method_cmd.add_argument(
        "--threshold", type=float, default=None,
        help=(
            "Override the cosine dedup threshold (default 0.90). "
            "Pass --threshold 1.01 to bypass dedup and force a distinct "
            "node (operator escape valve, E-4 QA Q2)."
        ),
    )
    create_method_cmd.add_argument(
        "--no-generate-description",
        action="store_false", dest="generate_description", default=True,
        help=(
            "Skip LLM-generated descriptions when --description is omitted. "
            "Without this flag the CLI calls an LLM to generate a description "
            "(E-6); requires OPENAI_API_KEY."
        ),
    )
    create_method_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # link-method command (E-4)
    link_method_cmd = subparsers.add_parser(
        "link-method",
        help="Link a Paper to a Method via APPLIES_METHOD",
    )
    link_method_cmd.add_argument(
        "--paper-doi", required=True, dest="paper_doi",
        help="Source Paper DOI",
    )
    link_method_cmd.add_argument(
        "--method-id", required=True, dest="method_id",
        help="Target Method id",
    )
    link_method_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # citation-graph command (E-5)
    citation_graph_cmd = subparsers.add_parser(
        "citation-graph",
        help="Traverse the citation graph around a Paper to a given depth",
    )
    citation_graph_cmd.add_argument(
        "--paper-doi", required=True, dest="paper_doi",
        help="Anchor Paper DOI",
    )
    citation_graph_cmd.add_argument(
        "--depth", type=int, default=1,
        help="Traversal depth (default 1). Larger depths can grow fast.",
    )
    citation_graph_cmd.add_argument(
        "--direction", default="out", choices=["in", "out", "both"],
        help="`out` = papers cited by the anchor; `in` = papers that cite "
             "the anchor; `both` = both edge directions (default: out)",
    )
    citation_graph_cmd.add_argument(
        "--limit", type=int, default=20,
        help="Max neighbors to print per node (default 20)",
    )
    citation_graph_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # backfill-embeddings command
    backfill_cmd = subparsers.add_parser(
        "backfill-embeddings",
        help="Generate embeddings for Problem/ProblemConcept nodes that lack one",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    backfill_cmd.add_argument(
        "--limit", type=int, default=500,
        help="Max nodes per label to process in this run (default 500).",
    )
    backfill_cmd.add_argument(
        "--dry-run", action="store_true",
        help="Report how many nodes need an embedding without calling the provider.",
    )
    backfill_cmd.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Print the report as JSON (for scheduled jobs).",
    )
    backfill_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # migrate command (Phase 8 first slice)
    migrate_cmd = subparsers.add_parser(
        "migrate",
        help="Run the opt-in KGIS/KGCS migration path (requires the migration extra)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    migrate_sub = migrate_cmd.add_subparsers(
        dest="migrate_command", help="Migration action",
    )
    migrate_run = migrate_sub.add_parser(
        "run",
        help=(
            "acquisition -> KGIS shadow ingestion -> KGCS curation -> isolated "
            "canonical store -> publish epoch; prints a JSON summary"
        ),
    )
    migrate_run.add_argument(
        "--dois", nargs="+", metavar="DOI",
        help="Run only these corpus papers, selected by DOI (case-insensitive).",
    )
    migrate_run.add_argument(
        "--dois-file",
        help="Path to a file of DOIs (one per line; '#' comments ignored).",
    )
    migrate_run.add_argument(
        "--slugs", nargs="+", metavar="SLUG",
        help="Run only these corpus papers, by slug (see migration/ingestion/corpus.py).",
    )
    migrate_run.add_argument(
        "--namespace", default=None,
        help=(
            "Canonical namespace to read/write (default: KGCS_CANONICAL_NAMESPACE "
            "or 'canon'). Isolation lives here; use a distinct value per graph."
        ),
    )
    migrate_run.add_argument(
        "--ledger-dir", default=None,
        help=(
            "Directory for the KGIS ledger/evidence SQLite files (default: "
            "KGIS_LEDGER_DIR, else in-memory). Ephemeral on Cloud Run."
        ),
    )
    migrate_run.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # autonomy command (read-only evidence status; ADR-0013)
    autonomy_cmd = subparsers.add_parser(
        "autonomy",
        help="Inspect the research-gate autonomy policy and its evidence",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    autonomy_sub = autonomy_cmd.add_subparsers(
        dest="autonomy_command", help="Autonomy action",
    )
    autonomy_status = autonomy_sub.add_parser(
        "status",
        help=(
            "Per gate: decisions, agreement rate, Wilson lower bound and "
            "whether the promotion criteria are met. Read-only."
        ),
    )
    autonomy_status.add_argument(
        "--gate", default=None,
        help="Only report this gate (select_problem | approve_proposal | review_evaluation).",
    )
    autonomy_status.add_argument(
        "--since", default=None,
        help="Only decisions at or after this ISO-8601 timestamp.",
    )
    autonomy_status.add_argument(
        "--limit", type=int, default=1000,
        help="Max cycles to scan (default 1000).",
    )
    autonomy_status.add_argument(
        "--namespace", default=None,
        help="Canonical namespace (default: KGCS_CANONICAL_NAMESPACE or 'canon').",
    )
    autonomy_status.add_argument(
        "--policy", default=None,
        help="Path to a versioned autonomy policy (default: config/research-autonomy.yaml).",
    )
    autonomy_status.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Print the report as JSON.",
    )
    autonomy_status.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # llm-check command: prove the configured models answer before deploying.
    llm_check_cmd = subparsers.add_parser(
        "llm-check",
        help="Make one tiny real call per configured model; exit non-zero on failure",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Reads LLM_PROVIDER, LLM_MODEL, LLM_MAX_OUTPUT_TOKENS and "
            "EMBEDDING_MODEL (the same surface the app uses), makes one "
            "structured chat call, one bounded ranking-batch call, one "
            "evaluation code-generation call and one embedding call, and exits "
            "non-zero with the provider's message. Keys are never printed."
        ),
    )
    llm_check_cmd.add_argument(
        "--provider", default=None, help="Override LLM_PROVIDER.",
    )
    llm_check_cmd.add_argument(
        "--model", default=None, help="Override LLM_MODEL.",
    )
    llm_check_cmd.add_argument(
        "--embedding-model", default=None, help="Override EMBEDDING_MODEL.",
    )
    llm_check_cmd.add_argument(
        "--skip-embedding", action="store_true",
        help="Do not check the embedding model.",
    )
    llm_check_cmd.add_argument(
        "--skip-ranking", action="store_true",
        help="Do not run the ranking-batch truncation probe.",
    )
    llm_check_cmd.add_argument(
        "--skip-codegen", action="store_true",
        help="Do not run the evaluation code-generation probe.",
    )
    llm_check_cmd.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Print the check results as JSON.",
    )
    llm_check_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # sandbox-check command: prove the experiment sandbox works from this
    # process (run in deploy via the ingest Job's execution-time args override).
    sandbox_check_cmd = subparsers.add_parser(
        "sandbox-check",
        help="Upload, run and read back a tiny experiment; exit non-zero on failure",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Resolve the sandbox coordinates for this runtime, upload a tiny "
            "script to the experiment bucket, execute the experiment Cloud Run "
            "Job on it, poll, read the result back and clean up. A failure is "
            "reported as connectivity, permission, not_found, job_timeout or "
            "job_failed so a broken worker Job fails the deploy, not a run."
        ),
    )
    sandbox_check_cmd.add_argument(
        "--backend", default=None,
        help="Override EXPERIMENT_BACKEND (default: env; docker is skipped).",
    )
    sandbox_check_cmd.add_argument(
        "--bucket", default=None, help="Override EXPERIMENT_GCS_BUCKET.",
    )
    sandbox_check_cmd.add_argument(
        "--prefix", default=None, help="Override EXPERIMENT_GCS_PREFIX.",
    )
    sandbox_check_cmd.add_argument(
        "--job", default=None, help="Override EXPERIMENT_JOB_NAME.",
    )
    sandbox_check_cmd.add_argument(
        "--project", default=None, help="Override GCP_PROJECT.",
    )
    sandbox_check_cmd.add_argument(
        "--region", default=None, help="Override GCP_REGION.",
    )
    sandbox_check_cmd.add_argument(
        "--timeout", type=int, default=None,
        help="Per-run budget in seconds (default: SANDBOX_TIMEOUT).",
    )
    sandbox_check_cmd.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Print the check report as JSON.",
    )
    sandbox_check_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # latency-check command: measure the deployed API's cold TTFB and warm read
    # latency. Run from the staging Job (private API, ADR-0012) after a deploy.
    latency_check_cmd = subparsers.add_parser(
        "latency-check",
        help="Measure API cold TTFB and warm read latency; exit non-zero on slow p95",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Call the deployed API as the Job's runtime identity (mints a Cloud "
            "Run ID token). Reports the cold-start time-to-first-byte of the "
            "first /health request and the median/p95 of warm requests to the "
            "main read endpoints (stats, problems, workflows, graph). Only a "
            "warm p95 above --threshold-ms fails; cold start is reported, not "
            "gated."
        ),
    )
    latency_check_cmd.add_argument(
        "--url", default=None,
        help="API base URL (default: API_URL env).",
    )
    latency_check_cmd.add_argument(
        "--requests", type=int, default=20,
        help="Timed warm requests per endpoint (default: 20).",
    )
    latency_check_cmd.add_argument(
        "--threshold-ms", type=float, default=2000.0,
        help="Warm p95 (per endpoint and overall) above which to exit non-zero.",
    )
    latency_check_cmd.add_argument(
        "--timeout", type=float, default=30.0,
        help="Per-request timeout in seconds (default: 30).",
    )
    latency_check_cmd.add_argument(
        "--ready-timeout", type=float, default=120.0,
        help="Seconds to wait for /ready before measuring (default: 120).",
    )
    latency_check_cmd.add_argument(
        "--endpoint", action="append", dest="endpoints", default=None,
        help="Read endpoint path to probe (repeatable; default: the main four).",
    )
    latency_check_cmd.add_argument(
        "--id-token", default=None,
        help="Explicit Cloud Run ID token (default: metadata server / LATENCY_ID_TOKEN).",
    )
    latency_check_cmd.add_argument(
        "--json", dest="json_output", action="store_true",
        help="Print the full report as JSON.",
    )
    latency_check_cmd.add_argument(
        "--markdown", action="store_true",
        help="Print a GitHub job-summary markdown table.",
    )
    latency_check_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    # workflow command: run one asynchronous step (used by the Cloud Run Job).
    workflow_cmd = subparsers.add_parser(
        "workflow",
        help="Advance one workflow run to its next gate (Job entrypoint)",
        description=(
            "Read the durable checkpoint and run metadata for a workflow run, "
            "then advance it to its next human gate or terminal state. The API "
            "starts this on the job image after a gate decision."
        ),
    )
    workflow_cmd.add_argument(
        "phase",
        choices=["start", "resume", "advance", "selfcheck"],
        help=(
            "start a new run, resume a decided gate, just advance, or run the "
            "deploy self-check"
        ),
    )
    workflow_cmd.add_argument(
        "run_id", nargs="?", default="", help="Workflow run id (not used by selfcheck)"
    )
    workflow_cmd.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose logging",
    )

    return parser


def print_ingestion_result(result, as_json: bool = False) -> None:
    """Print ingestion result to stdout."""

    if as_json:
        output = result.model_dump(
            exclude={"dry_run_papers"} if not result.dry_run_papers else set()
        )
        print(json.dumps(output, indent=2, default=str))
        return

    status = result.status.upper()
    print(f"\n{'='*60}")
    print(f"Ingestion Result: {status}")
    print(f"{'='*60}")
    print(f"  Query:   {result.query}")
    print(f"  Trace:   {result.trace_id}")

    if result.status == "dry_run":
        print(f"\n  Papers found: {result.papers_found}")
        print("\n  Papers that would be ingested:")
        for p in result.dry_run_papers:
            pdf = "PDF available" if p.get("pdf_url") else "No PDF"
            print(f"    - {p.get('doi', 'no-doi')}: {p.get('title', 'Untitled')} ({pdf})")
    else:
        print("\n  Phase 1 - Search & Import:")
        print(f"    Papers found:    {result.papers_found}")
        print(f"    Papers imported: {result.papers_imported}")
        print("\n  Phase 2 - Extraction:")
        print(f"    Papers extracted:     {result.papers_extracted}")
        print(f"    Papers skipped (no PDF): {result.papers_skipped_no_pdf}")
        if result.extraction_errors:
            print(f"    Extraction errors:    {len(result.extraction_errors)}")
            for doi, err in result.extraction_errors.items():
                print(f"      {doi}: {err}")
        # I-58: citation population reports itself. A run where every
        # attempt failed must not look like a run with no citations.
        if result.citation_population_attempted:
            print("\n  Phase 1c - Citations:")
            print(f"    Attempted:  {result.citation_population_attempted}")
            print(f"    Succeeded:  {result.citation_population_succeeded}")
            print(f"    Failed:     {result.citation_population_failed}")
            print(f"    CITES edges written: {result.citation_edges_created}")
            if result.citation_failures:
                reasons = ", ".join(
                    f"{k}={v}" for k, v in sorted(result.citation_failures.items())
                )
                print(f"    Failure reasons: {reasons}")
            print(f"    References seen:     {result.citation_references_seen}")
            print(
                "    References with DOI: "
                f"{result.citation_references_with_doi}"
            )
            if result.citation_population_succeeded == 0:
                print(
                    "    !! NOT MEASURED: citation population failed for "
                    "every paper. Zero CITES edges is not evidence that "
                    "these papers cite nothing."
                )
            elif result.citation_population_failed:
                print(
                    "    !! PARTIAL COVERAGE: "
                    f"{result.citation_population_failed} paper(s) were not "
                    "measured; the counts above cover only "
                    f"{result.citation_population_succeeded} paper(s)."
                )
        print("\n  Phase 3 - Integration:")
        print(f"    Total problems:    {result.total_problems}")
        print(f"    Concepts created:  {result.concepts_created}")
        print(f"    Concepts linked:   {result.concepts_linked}")

    if result.sanity_checks:
        print("\n  Phase 4 - Sanity Checks:")
        for check in result.sanity_checks:
            icon = "+" if check.passed else "x"
            print(f"    [{icon}] {check.name}: {check.description}")

    if result.error:
        print(f"\n  ERROR: {result.error}")

    print()


def print_sanity_checks(checks, as_json: bool = False) -> None:
    """Print sanity check results to stdout."""
    if as_json:
        output = [c.model_dump() for c in checks]
        print(json.dumps(output, indent=2))
        return

    print(f"\n{'='*60}")
    print("Sanity Checks")
    print(f"{'='*60}")
    all_passed = True
    for check in checks:
        icon = "+" if check.passed else "x"
        print(f"  [{icon}] {check.name}: {check.description}")
        if not check.passed:
            all_passed = False
            print(f"       Violations: {check.count}")

    status = "ALL PASSED" if all_passed else "FAILURES DETECTED"
    print(f"\n  Result: {status}")
    print()


async def run_ingest(args) -> None:
    """Run the ingest command."""
    from agentic_kg.ingestion import ingest_papers, run_sanity_checks

    if args.sanity_check_only:
        checks = run_sanity_checks()
        print_sanity_checks(checks, as_json=args.json_output)
        all_passed = all(c.passed for c in checks)
        sys.exit(0 if all_passed else 1)

    # SM-10: DOI-targeted ingestion inputs (mutually exclusive with --query).
    dois = None
    if getattr(args, "dois", None):
        dois = list(args.dois)
    elif getattr(args, "dois_file", None):
        try:
            with open(args.dois_file, encoding="utf-8") as f:
                dois = [
                    ln.strip() for ln in f
                    if ln.strip() and not ln.lstrip().startswith("#")
                ]
        except OSError as e:
            print(f"Error: cannot read --dois-file {args.dois_file!r}: {e}", file=sys.stderr)
            sys.exit(1)
        if not dois:
            print(f"Error: --dois-file {args.dois_file!r} contained no DOIs", file=sys.stderr)
            sys.exit(1)

    if args.query and dois:
        print("Error: --query and --dois/--dois-file are mutually exclusive", file=sys.stderr)
        sys.exit(1)
    if not args.query and not dois:
        print(
            "Error: one of --query, --dois, or --dois-file is required "
            "(unless using --sanity-check-only)",
            file=sys.stderr,
        )
        sys.exit(1)

    def on_progress(phase, doi, detail):
        if not args.json_output:
            if doi:
                print(f"  [{phase}] {doi}: {detail}")
            else:
                print(f"  [{phase}] {detail}")

    result = await ingest_papers(
        query=args.query,
        dois=dois,
        limit=args.limit,
        sources=args.sources,
        dry_run=args.dry_run,
        enable_agent_workflow=not args.no_agent_workflow,
        min_extraction_confidence=args.min_confidence,
        on_progress=on_progress,
        force_rewrite=args.force_rewrite,
        populate_citations=args.populate_citations,
        extract_entities=args.extract_entities,
        normalize_cross_entity_collisions=(
            args.normalize_cross_entity_collisions
        ),
        force_reextract=args.force_reextract,
    )

    print_ingestion_result(result, as_json=args.json_output)
    # I-58 R4 (MAJOR-4): a run that prints "NOT MEASURED" must not also
    # report success to its shell. The smoke workflow recognizes this
    # status and skips its retry rather than burning a second LLM pass;
    # its `Assert graph shape` step runs with `if: always()`.
    if result.status in ("failed", "completed_with_errors"):
        sys.exit(1)


def run_load_taxonomy(args) -> None:
    """Load a taxonomy YAML into Neo4j via the repository."""
    from agentic_kg.knowledge_graph.repository import get_repository
    from agentic_kg.knowledge_graph.taxonomy import (
        DEFAULT_TAXONOMY_PATH,
        load_taxonomy,
    )

    source = args.file or DEFAULT_TAXONOMY_PATH
    repo = get_repository()
    stats = load_taxonomy(
        repo=repo,
        source=source,
        generate_embeddings=not args.skip_embeddings,
    )
    print(
        f"Loaded taxonomy from {source}: "
        f"{stats['created']} created, {stats['matched']} matched"
    )


def run_export_taxonomy(args) -> None:
    """Export the KG taxonomy to a YAML file."""
    from agentic_kg.knowledge_graph.repository import get_repository
    from agentic_kg.knowledge_graph.taxonomy import (
        dump_taxonomy_to_yaml,
        export_taxonomy,
    )

    repo = get_repository()
    taxonomy = export_taxonomy(repo)
    dump_taxonomy_to_yaml(taxonomy, args.file)
    print(f"Exported {_count_nodes(taxonomy)} topic(s) to {args.file}")


def _count_nodes(nodes: list) -> int:
    return sum(1 + _count_nodes(n.get("children", []) or []) for n in nodes)


def run_assign_topic(args) -> None:
    """Assign a single entity to a Topic."""
    from agentic_kg.knowledge_graph.repository import (
        NotFoundError,
        get_repository,
    )

    repo = get_repository()
    try:
        created = repo.assign_entity_to_topic(
            entity_id=args.entity_id,
            topic_id=args.topic_id,
            entity_label=args.entity_label,
        )
    except NotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)

    verb = "Created" if created else "Already present"
    print(
        f"{verb} edge: {args.entity_label} {args.entity_id} → Topic {args.topic_id}"
    )


def _llm_client_for_description(*, requested: bool):
    """Build an OpenAI LLM client for description generation, with silent fallback.

    Returns None (and logs WARN once) when:
      * generation was requested but OPENAI_API_KEY is unset (AC-12), or
      * the openai/instructor packages aren't importable.

    The async description helper handles ``llm_client=None`` by skipping
    generation and persisting ``description=None``, so the CLI never crashes
    on missing credentials.
    """
    import os

    if not requested:
        return None
    if not os.environ.get("OPENAI_API_KEY"):
        logger.warning(
            "OPENAI_API_KEY not set; skipping LLM description generation. "
            "Pass --no-generate-description to silence this warning."
        )
        return None
    try:
        from agentic_kg.extraction.llm_client import (
            LLMProvider,
            create_llm_client,
        )
    except Exception as e:  # pragma: no cover - import-time safety
        logger.warning(
            "Cannot import LLM client (%s); skipping description generation.",
            e,
        )
        return None
    return create_llm_client(provider=LLMProvider.OPENAI)


def run_create_concept(args) -> None:
    """Create or dedup-merge a ResearchConcept."""
    from agentic_kg.knowledge_graph.repository import get_repository

    aliases: list[str] = []
    if args.aliases:
        aliases = [a.strip() for a in args.aliases.split(",") if a.strip()]

    repo = get_repository()
    llm = _llm_client_for_description(requested=args.generate_description)
    if args.generate_description and llm is not None:
        concept, created = asyncio.run(
            repo.acreate_or_merge_research_concept(
                name=args.name,
                description=args.description,
                aliases=aliases,
                threshold=args.threshold,
                generate_description=True,
                llm_client=llm,
            )
        )
    else:
        concept, created = repo.create_or_merge_research_concept(
            name=args.name,
            description=args.description,
            aliases=aliases,
            threshold=args.threshold,
        )
    verb = "Created" if created else "Merged into existing concept"
    print(f"{verb}: {concept.name} (id={concept.id})")
    if concept.aliases:
        print(f"  Aliases: {', '.join(concept.aliases)}")


def run_calibrate_concepts(args) -> None:
    """Run the dedup threshold calibration study (E-2 AC-12)."""
    from agentic_kg.knowledge_graph.calibration import (
        DEFAULT_PAIR_FIXTURE,
        format_report,
        run_calibration,
    )

    thresholds: Optional[list[float]] = None
    if args.thresholds:
        try:
            thresholds = [
                float(t.strip()) for t in args.thresholds.split(",") if t.strip()
            ]
        except ValueError as e:
            print(f"Error: invalid --thresholds list: {e}", file=sys.stderr)
            sys.exit(2)

    pairs_source = args.pairs or DEFAULT_PAIR_FIXTURE
    try:
        report = run_calibration(pairs_source=pairs_source, thresholds=thresholds)
    except Exception as e:
        print(f"Error: calibration failed: {e}", file=sys.stderr)
        sys.exit(1)

    print(format_report(report))


def run_link_concept(args) -> None:
    """Link a ProblemConcept or Paper to a ResearchConcept."""
    from agentic_kg.knowledge_graph.repository import (
        NotFoundError,
        get_repository,
    )

    repo = get_repository()
    try:
        if args.rel_type == "INVOLVES_CONCEPT":
            created = repo.link_problem_to_concept(
                problem_concept_id=args.entity_id,
                research_concept_id=args.concept_id,
            )
        else:  # DISCUSSES
            created = repo.link_paper_to_concept(
                paper_doi=args.entity_id,
                research_concept_id=args.concept_id,
            )
    except NotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)

    verb = "Created" if created else "Already present"
    print(
        f"{verb} edge: {args.entity_id} -{args.rel_type}-> "
        f"Concept {args.concept_id}"
    )


def run_load_models(args) -> None:
    """Load the canonical Model seed YAML (E-3)."""
    from pathlib import Path

    from agentic_kg.knowledge_graph.repository import get_repository
    from agentic_kg.knowledge_graph.seed_models import (
        DEFAULT_SEED_PATH,
        load_seed_models,
    )

    repo = get_repository()
    path = Path(args.file) if args.file else DEFAULT_SEED_PATH
    try:
        stats = load_seed_models(repo, path=path)
    except (ValueError, FileNotFoundError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    print(
        f"Loaded {stats['created']} new + {stats['merged']} merged "
        f"canonical Models from {path}"
    )


def run_create_model(args) -> None:
    """Create a Model via the embedding-dedup'd create_or_merge path (E-3)."""
    from agentic_kg.knowledge_graph.repository import get_repository

    aliases: list[str] = []
    if args.aliases:
        aliases = [a.strip() for a in args.aliases.split(",") if a.strip()]

    repo = get_repository()
    llm = _llm_client_for_description(requested=args.generate_description)
    if args.generate_description and llm is not None:
        model, created = asyncio.run(
            repo.acreate_or_merge_model(
                name=args.name,
                description=args.description,
                aliases=aliases,
                architecture=args.architecture,
                model_type=args.model_type,
                year_introduced=args.year_introduced,
                is_canonical=args.is_canonical,
                threshold=args.threshold,
                generate_description=True,
                llm_client=llm,
            )
        )
    else:
        model, created = repo.create_or_merge_model(
            name=args.name,
            description=args.description,
            aliases=aliases,
            architecture=args.architecture,
            model_type=args.model_type,
            year_introduced=args.year_introduced,
            is_canonical=args.is_canonical,
            threshold=args.threshold,
        )
    verb = "Created" if created else "Merged into existing model"
    canon = " (canonical)" if model.is_canonical else ""
    print(f"{verb}: {model.name}{canon} (id={model.id})")
    if model.aliases:
        print(f"  Aliases: {', '.join(model.aliases)}")


def run_link_model(args) -> None:
    """Link a Paper to a Model via USES_MODEL (E-3)."""
    from agentic_kg.knowledge_graph.repository import (
        NotFoundError,
        get_repository,
    )

    repo = get_repository()
    try:
        created = repo.link_paper_to_model(
            paper_doi=args.paper_doi, model_id=args.model_id,
        )
    except NotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    verb = "Created" if created else "Already present"
    print(
        f"{verb} edge: Paper {args.paper_doi} -USES_MODEL-> Model {args.model_id}"
    )


def run_create_method(args) -> None:
    """Create a Method via embedding-dedup'd create_or_merge (E-4)."""
    from agentic_kg.knowledge_graph.repository import get_repository

    aliases: list[str] = []
    if args.aliases:
        aliases = [a.strip() for a in args.aliases.split(",") if a.strip()]

    repo = get_repository()
    llm = _llm_client_for_description(requested=args.generate_description)
    if args.generate_description and llm is not None:
        method, created = asyncio.run(
            repo.acreate_or_merge_method(
                name=args.name,
                description=args.description,
                aliases=aliases,
                method_type=args.method_type,
                threshold=args.threshold,
                generate_description=True,
                llm_client=llm,
            )
        )
    else:
        method, created = repo.create_or_merge_method(
            name=args.name,
            description=args.description,
            aliases=aliases,
            method_type=args.method_type,
            threshold=args.threshold,
        )
    verb = "Created" if created else "Merged into existing method"
    print(f"{verb}: {method.name} (id={method.id})")
    if method.aliases:
        print(f"  Aliases: {', '.join(method.aliases)}")


def run_link_method(args) -> None:
    """Link a Paper to a Method via APPLIES_METHOD (E-4)."""
    from agentic_kg.knowledge_graph.repository import (
        NotFoundError,
        get_repository,
    )

    repo = get_repository()
    try:
        created = repo.link_paper_to_method(
            paper_doi=args.paper_doi, method_id=args.method_id,
        )
    except NotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    verb = "Created" if created else "Already present"
    print(
        f"{verb} edge: Paper {args.paper_doi} -APPLIES_METHOD-> "
        f"Method {args.method_id}"
    )


def run_citation_graph(args) -> None:
    """Traverse the citation graph around a Paper (E-5)."""
    from agentic_kg.knowledge_graph.repository import (
        NotFoundError,
        get_repository,
    )

    repo = get_repository()
    try:
        anchor = repo.get_paper(args.paper_doi)
    except NotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    anchor_tag = "[stub]" if anchor.is_stub else ""
    print(
        f"Anchor: {anchor.doi} {anchor_tag} \"{anchor.title}\" "
        f"(citation_count={anchor.citation_count}, "
        f"reference_count={anchor.reference_count})"
    )

    visited: set[str] = {args.paper_doi}
    frontier: list[tuple[str, int]] = [(args.paper_doi, 0)]

    while frontier:
        doi, depth = frontier.pop(0)
        if depth >= args.depth:
            continue

        if args.direction in ("out", "both"):
            refs = repo.get_references(doi, limit=args.limit)
            for row in refs:
                child_doi = row.get("doi")
                if not child_doi or child_doi in visited:
                    continue
                visited.add(child_doi)
                stub_tag = "[stub]" if row.get("is_stub") else ""
                print(
                    "  " * (depth + 1)
                    + f"-> {child_doi} {stub_tag} \"{row.get('title')}\""
                )
                frontier.append((child_doi, depth + 1))

        if args.direction in ("in", "both"):
            citing = repo.get_citing_papers(doi, limit=args.limit)
            for row in citing:
                child_doi = row.get("doi")
                if not child_doi or child_doi in visited:
                    continue
                visited.add(child_doi)
                stub_tag = "[stub]" if row.get("is_stub") else ""
                print(
                    "  " * (depth + 1)
                    + f"<- {child_doi} {stub_tag} \"{row.get('title')}\""
                )
                frontier.append((child_doi, depth + 1))


def run_backfill_embeddings(args) -> None:
    """Generate embeddings for nodes written while the provider was absent."""
    from agentic_kg.knowledge_graph.embedding_backfill import (
        backfill_problem_embeddings,
    )

    report = backfill_problem_embeddings(
        limit=args.limit,
        dry_run=args.dry_run,
    )
    payload = report.to_dict()
    if args.json_output:
        print(json.dumps(payload, indent=2))
    else:
        mode = "DRY RUN — would update" if args.dry_run else "Updated"
        print(f"\n{'='*60}")
        print("Embedding backfill")
        print(f"{'='*60}")
        print(
            f"  {mode} {report.updated} of {report.seen} nodes "
            f"({report.concepts_updated}/{report.concepts_seen} concepts, "
            f"{report.problems_updated}/{report.problems_seen} problems)"
        )
        if report.failures:
            print(f"  Failures: {len(report.failures)}")
            for failure in report.failures[:20]:
                print(f"    - {failure}")
        print()
    if report.failures:
        sys.exit(1)


def run_migrate(args) -> None:
    """Run the opt-in KGIS/KGCS migration path (Phase 8 first slice).

    Refuses loudly — before importing the optional pipeline — when either opt-in
    flag is off, and names the install command when the ``migration`` extra is
    absent. On success prints a JSON summary to stdout (the Cloud Run Job's
    observability surface) and exits 0 even on an idempotent re-run that commits
    nothing.
    """
    from agentic_kg.migration.config import get_migration_config

    if getattr(args, "migrate_command", None) != "run":
        print(
            "Error: `agentic-kg migrate` needs a subcommand; the only one is "
            "`run`.",
            file=sys.stderr,
        )
        sys.exit(2)

    config = get_migration_config()
    missing = [
        name
        for name, enabled in (
            ("KGIS_INGESTION_ENABLED", config.use_kgis_ingestion),
            ("KGCS_RESOLUTION_ENABLED", config.use_kgcs_resolution),
        )
        if not enabled
    ]
    if missing:
        print(
            "Error: the KGIS/KGCS migration path is off. Set "
            + " and ".join(f"{name}=1" for name in missing)
            + " and install the extra: "
            "uv pip install -e './packages/core[migration]'",
            file=sys.stderr,
        )
        sys.exit(2)

    dois: Optional[list[str]] = None
    if getattr(args, "dois", None):
        dois = list(args.dois)
    elif getattr(args, "dois_file", None):
        try:
            with open(args.dois_file, encoding="utf-8") as f:
                dois = [
                    ln.strip()
                    for ln in f
                    if ln.strip() and not ln.lstrip().startswith("#")
                ]
        except OSError as e:
            print(
                f"Error: cannot read --dois-file {args.dois_file!r}: {e}",
                file=sys.stderr,
            )
            sys.exit(1)
        if not dois:
            print(
                f"Error: --dois-file {args.dois_file!r} contained no DOIs",
                file=sys.stderr,
            )
            sys.exit(1)

    try:
        from agentic_kg.migration.run import execute_migration
    except Exception as e:  # noqa: BLE001 - the failure is the actionable message
        print(
            f"Error: could not import the migration pipeline ({e}). Install the "
            "opt-in extra: uv pip install -e './packages/core[migration]'",
            file=sys.stderr,
        )
        sys.exit(3)

    try:
        summary = execute_migration(
            config=config,
            slugs=getattr(args, "slugs", None) or None,
            dois=dois,
            namespace=getattr(args, "namespace", None),
            ledger_dir=getattr(args, "ledger_dir", None),
        )
    except Exception as e:  # noqa: BLE001 - surfaced as a non-zero exit
        print(f"Error: migration run failed: {e}", file=sys.stderr)
        sys.exit(1)

    print(json.dumps(summary.to_dict(), indent=2, default=str))


def _percent(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def run_autonomy(args) -> None:
    """Print the read-only autonomy evidence status (ADR-0013).

    This never edits the policy. It reports, per gate, what agreement has been
    measured and whether that clears the promotion criteria a human wrote into
    the versioned file.
    """
    if getattr(args, "autonomy_command", None) != "status":
        print(
            "Error: `agentic-kg autonomy` needs a subcommand; the only one is "
            "`status`.",
            file=sys.stderr,
        )
        sys.exit(2)

    from agentic_kg.agents.autonomy import load_policy
    from agentic_kg.agents.gate_agreement import GATE_NAMES, build_agreement_report
    from agentic_kg.knowledge_graph.repository import get_repository
    from agentic_kg.knowledge_graph.research_cycles import ResearchCycleRepository

    if args.gate is not None and args.gate not in GATE_NAMES:
        print(
            f"Error: unknown gate {args.gate!r}; choose from {', '.join(GATE_NAMES)}",
            file=sys.stderr,
        )
        sys.exit(2)

    policy = load_policy(args.policy or None)
    namespace = args.namespace or os.getenv("KGCS_CANONICAL_NAMESPACE", "canon")
    cycles = ResearchCycleRepository(get_repository(), namespace=namespace).list(
        limit=args.limit
    )
    report = build_agreement_report(
        cycles,
        policy=policy,
        gate=args.gate,
        since=args.since,
    )

    if args.json_output:
        print(json.dumps(report.as_dict(), indent=2))
        return

    print(f"Autonomy policy v{policy.version} (read-only evidence report)")
    if report.since:
        print(f"Since: {report.since}")
    print()
    headers = (
        "gate",
        "mode",
        "decisions",
        "agreed",
        "rate",
        "lower95",
        "bar",
        "status",
    )
    rows = []
    for gate in report.gates:
        bar = (
            "none"
            if gate.min_decisions is None
            else f"n>={gate.min_decisions}, lb>={gate.min_agreement_lower_bound:.2f}"
        )
        rows.append(
            (
                gate.gate,
                gate.mode,
                str(gate.decisions),
                str(gate.agreed),
                _percent(gate.agreement_rate),
                _percent(gate.lower_bound),
                bar,
                "criteria met (review for promotion)" if gate.promotion_met else "hold",
            )
        )
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    for row in rows:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))
    print()
    print("Promotion is a human edit of the versioned policy file in a PR.")


def run_workflow(args) -> None:
    """Advance one workflow run (the asynchronous Job entrypoint)."""
    from agentic_kg.agents.workflow_job import (
        run_selfcheck_sync,
        run_sync,
    )

    if args.phase == "selfcheck":
        raise SystemExit(run_selfcheck_sync())
    raise SystemExit(run_sync(args.phase, args.run_id))


def run_llm_check(args) -> None:
    """Prove the configured models answer; fail the process if they do not."""
    from agentic_kg.extraction.llm_check import (
        LLMCheckError,
        results_as_dicts,
        run_llm_check_sync,
    )

    try:
        results = run_llm_check_sync(
            provider=args.provider,
            model=args.model,
            embedding_model=args.embedding_model,
            check_embedding=not args.skip_embedding,
            check_ranking=not args.skip_ranking,
            check_code_generation=not args.skip_codegen,
        )
    except LLMCheckError as exc:
        print(f"LLM check failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if args.json_output:
        print(json.dumps(results_as_dicts(results), indent=2, sort_keys=True))
        return
    for result in results:
        print(f"OK  {result.kind}: {result.provider} / {result.model}")


def run_latency_check(args) -> None:
    """Measure the deployed API's cold TTFB and warm read latency."""
    from agentic_kg.latency_check import DEFAULT_ENDPOINTS
    from agentic_kg.latency_check import main as latency_main

    api_url = args.url or os.environ.get("API_URL", "")
    if not api_url:
        print("latency-check: no API URL (set --url or API_URL)", file=sys.stderr)
        raise SystemExit(2)

    identity_token = args.id_token or os.environ.get("LATENCY_ID_TOKEN") or None
    endpoints = tuple(args.endpoints) if args.endpoints else DEFAULT_ENDPOINTS
    raise SystemExit(
        latency_main(
            api_url=api_url,
            endpoints=endpoints,
            requests=args.requests,
            threshold_ms=args.threshold_ms,
            timeout=args.timeout,
            ready_timeout=args.ready_timeout,
            identity_token=identity_token,
            as_json=args.json_output,
            as_markdown=args.markdown,
        )
    )


def run_sandbox_check(args) -> None:
    """Prove this process can use the experiment sandbox end to end.

    Invoked by ``deploy-master`` through the ingest Job's execution-time args
    override. Uses the *worker's* runtime configuration, so it exercises the
    same endpoint resolution and identity a real evaluation step uses.

    Every exit path prints one ``SANDBOX_CHECK_VERDICT {...}`` line as the last
    stdout line. #172's timeout path printed only the human message, so the
    deploy step reported "no SANDBOX_CHECK_VERDICT line" even though the check
    had reached its report.
    """
    import logging

    from agentic_kg.agents.config import SandboxConfig
    from agentic_kg.agents.sandbox import run_sandbox_check as _run_check

    # The poll loop issues ~160 GETs; at INFO each becomes its own log line and
    # buries the verdict and the diagnosis.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    config = SandboxConfig()
    if args.backend is not None:
        config.backend = args.backend
    if args.bucket is not None:
        config.gcs_bucket = args.bucket
    if args.prefix is not None:
        config.gcs_prefix = args.prefix
    if args.job is not None:
        config.job_name = args.job
    if args.project is not None:
        config.project_id = args.project
    if args.region is not None:
        config.region = args.region

    def emit_verdict(
        payload: dict,
        *,
        details: list[str] | None = None,
        error: str | None = None,
    ) -> None:
        for line in details or []:
            print(line)
        if error:
            print(error, file=sys.stderr)
        print(
            "SANDBOX_CHECK_VERDICT " + json.dumps(payload, sort_keys=True),
            flush=True,
        )

    backend = (config.backend or "docker").strip().lower()
    if backend not in {"cloudrun_job", "cloudrun-job", "cloudrun"}:
        message = (
            f"sandbox-check skipped: EXPERIMENT_BACKEND={config.backend!r} is "
            "not the cloudrun_job backend"
        )
        emit_verdict(
            {"ok": True, "category": "skipped", "message": message},
            details=[message],
        )
        return

    if not config.project_id:
        try:
            import google.auth

            _, detected = google.auth.default()
            config.project_id = detected or ""
        except Exception:  # noqa: BLE001 - a missing project is reported below
            config.project_id = ""
    if not config.project_id:
        message = "no GCP project (set GCP_PROJECT or pass --project)"
        emit_verdict(
            {"ok": False, "category": "error", "message": message},
            error=f"sandbox-check failed: {message}",
        )
        raise SystemExit(1)
    if not config.gcs_bucket:
        message = "EXPERIMENT_GCS_BUCKET is not configured (pass --bucket)"
        emit_verdict(
            {"ok": False, "category": "error", "message": message},
            error=f"sandbox-check failed: {message}",
        )
        raise SystemExit(1)

    try:
        report = _run_check(config, timeout_s=args.timeout)
    except Exception as exc:  # noqa: BLE001 - the verdict is the contract
        message = (
            "sandbox-check crashed before it could report: "
            f"{type(exc).__name__}: {exc}"
        )
        emit_verdict(
            {
                "ok": False,
                "category": "error",
                "message": message,
                "endpoint": config.gcs_endpoint or "",
                "job": config.job_name or "",
            },
            error=message,
        )
        raise SystemExit(1)

    # A single machine-readable line the deploy step greps from the execution
    # logs and echoes as a GitHub ``::error::``/``::notice::``. It is
    # intentionally stable, compact and on one line: the full stdout/stderr is
    # already in the execution logs.
    verdict = {
        key: value
        for key, value in report.as_dict().items()
        if key not in {"stdout", "stderr"}
    }

    # Tier 1/2 probes (ADR-0014). Each is skipped with a notice until its
    # infrastructure exists, so deploy is never green on a capability it did not
    # exercise. A configured-but-broken tier fails the check.
    tier_failures: list[str] = []
    try:
        from agentic_kg.agents.sandbox import (
            run_tier1_check,
            run_tier2_check,
        )

        tier_reports = {
            "tier1": run_tier1_check(config),
            "tier2": run_tier2_check(config),
        }
    except Exception as exc:  # noqa: BLE001 - a probe must not crash the check
        tier_reports = {}
        tier_failures.append(
            f"tier probes crashed: {type(exc).__name__}: {exc}"
        )
    if tier_reports:
        verdict["tiers"] = {
            name: item.as_dict() for name, item in tier_reports.items()
        }
        for name, item in tier_reports.items():
            if not item.ok and not item.skipped:
                tier_failures.append(f"{name}: [{item.category}] {item.message}")

    details: list[str] = []
    if args.json_output:
        details.append(json.dumps(report.as_dict(), indent=2, sort_keys=True))
    else:
        endpoint = report.endpoint + (
            " (fallback)" if report.used_fallback else ""
        )
        details.extend(
            [
                f"sandbox-check endpoint: {endpoint}",
                f"sandbox-check job: {report.job}",
                f"sandbox-check result_uri: {report.result_uri}",
                f"sandbox-check cleanup: {report.cleanup}",
            ]
        )
    error = None
    if not report.ok:
        error = f"sandbox-check failed [{report.category}]: {report.message}"
    else:
        details.append(
            "sandbox-check OK: upload, experiment Job execution, poll and "
            "read-back succeeded"
        )
    for name, item in tier_reports.items():
        if item.skipped:
            details.append(f"sandbox-check {name} skipped: {item.message}")
        elif item.ok:
            details.append(f"sandbox-check {name} OK: {item.message}")
    if tier_failures:
        extra = "; ".join(tier_failures)
        error = f"{error}; {extra}" if error else f"sandbox-check failed: {extra}"
    emit_verdict(verdict, details=details, error=error)
    if not report.ok or tier_failures:
        raise SystemExit(1)


def main(argv: Optional[list[str]] = None) -> None:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if getattr(args, "verbose", False):
        logging.getLogger().setLevel(logging.DEBUG)

    if args.command == "ingest":
        asyncio.run(run_ingest(args))
    elif args.command == "load-taxonomy":
        run_load_taxonomy(args)
    elif args.command == "export-taxonomy":
        run_export_taxonomy(args)
    elif args.command == "assign-topic":
        run_assign_topic(args)
    elif args.command == "create-concept":
        run_create_concept(args)
    elif args.command == "link-concept":
        run_link_concept(args)
    elif args.command == "calibrate-concepts":
        run_calibrate_concepts(args)
    elif args.command == "load-models":
        run_load_models(args)
    elif args.command == "create-model":
        run_create_model(args)
    elif args.command == "link-model":
        run_link_model(args)
    elif args.command == "create-method":
        run_create_method(args)
    elif args.command == "link-method":
        run_link_method(args)
    elif args.command == "citation-graph":
        run_citation_graph(args)
    elif args.command == "backfill-embeddings":
        run_backfill_embeddings(args)
    elif args.command == "migrate":
        run_migrate(args)
    elif args.command == "autonomy":
        run_autonomy(args)
    elif args.command == "llm-check":
        run_llm_check(args)
    elif args.command == "latency-check":
        run_latency_check(args)
    elif args.command == "sandbox-check":
        run_sandbox_check(args)
    elif args.command == "workflow":
        run_workflow(args)
    elif args.command == "extract":
        # Build pipeline config
        config = PipelineConfig(
            min_section_length=args.min_section_length,
            extract_relations=not args.skip_relations,
        )

        if args.file:
            asyncio.run(extract_from_file(
                args.file, args.title, args.doi, args.authors, config, args.json_output,
            ))
        elif args.url:
            asyncio.run(extract_from_url(
                args.url, args.title, args.doi, args.authors, config, args.json_output,
            ))
        elif args.text:
            text = sys.stdin.read() if args.text == "-" else args.text
            asyncio.run(extract_from_text(
                text, args.title, args.doi, config, args.json_output,
            ))
        elif args.batch:
            batch_config = BatchConfig(max_concurrent=args.max_concurrent)
            asyncio.run(extract_batch(
                args.batch, config, batch_config, args.json_output,
            ))


if __name__ == "__main__":
    main()
