"""
Neo4j schema initialization and management.

Handles database schema setup including:
- Constraints (unique IDs, DOIs)
- Indexes (status, domain, year)
- Vector indexes for semantic search
- Schema versioning and migrations
"""

import logging
import os
from datetime import datetime, timezone
from typing import Optional

from neo4j import ManagedTransaction

from agentic_kg.knowledge_graph.repository import Neo4jRepository, get_repository

logger = logging.getLogger(__name__)

# Current schema version - increment when making schema changes
SCHEMA_VERSION = 9  # Added in-app user/access-request/audit constraints (ADR-0016)

# Schema definitions - fmt: off to allow long Cypher strings
CONSTRAINTS = [
    # Problem constraints
    (
        "problem_id_unique",
        "CREATE CONSTRAINT problem_id_unique IF NOT EXISTS "
        "FOR (p:Problem) REQUIRE p.id IS UNIQUE",
    ),
    # Paper constraints
    (
        "paper_doi_unique",
        "CREATE CONSTRAINT paper_doi_unique IF NOT EXISTS "
        "FOR (p:Paper) REQUIRE p.doi IS UNIQUE",
    ),
    # Author constraints
    (
        "author_id_unique",
        "CREATE CONSTRAINT author_id_unique IF NOT EXISTS "
        "FOR (a:Author) REQUIRE a.id IS UNIQUE",
    ),
    # ProblemMention constraints (canonical architecture)
    (
        "problem_mention_id_unique",
        "CREATE CONSTRAINT problem_mention_id_unique IF NOT EXISTS "
        "FOR (m:ProblemMention) REQUIRE m.id IS UNIQUE",
    ),
    # ProblemConcept constraints (canonical architecture)
    (
        "problem_concept_id_unique",
        "CREATE CONSTRAINT problem_concept_id_unique IF NOT EXISTS "
        "FOR (c:ProblemConcept) REQUIRE c.id IS UNIQUE",
    ),
    # Topic constraints (E-1)
    (
        "topic_id_unique",
        "CREATE CONSTRAINT topic_id_unique IF NOT EXISTS "
        "FOR (t:Topic) REQUIRE t.id IS UNIQUE",
    ),
    # ResearchConcept constraints (E-2)
    (
        "research_concept_id_unique",
        "CREATE CONSTRAINT research_concept_id_unique IF NOT EXISTS "
        "FOR (rc:ResearchConcept) REQUIRE rc.id IS UNIQUE",
    ),
    # Model constraints (E-3)
    (
        "model_id_unique",
        "CREATE CONSTRAINT model_id_unique IF NOT EXISTS "
        "FOR (m:Model) REQUIRE m.id IS UNIQUE",
    ),
    # Method constraints (E-4)
    (
        "method_id_unique",
        "CREATE CONSTRAINT method_id_unique IF NOT EXISTS "
        "FOR (m:Method) REQUIRE m.id IS UNIQUE",
    ),
    # Schema metadata
    (
        "schema_version_unique",
        "CREATE CONSTRAINT schema_version_unique IF NOT EXISTS "
        "FOR (s:SchemaVersion) REQUIRE s.version IS UNIQUE",
    ),
    # PipelineRun constraint (nightly reports; label is NOT under Canon__*)
    (
        "pipeline_run_id_unique",
        "CREATE CONSTRAINT pipeline_run_id_unique IF NOT EXISTS "
        "FOR (r:PipelineRun) REQUIRE r.run_id IS UNIQUE",
    ),
    # In-app users (ADR-0016). Application namespace, never canonical content.
    (
        "app_user_email_unique",
        "CREATE CONSTRAINT app_user_email_unique IF NOT EXISTS "
        "FOR (u:App__User) REQUIRE u.email IS UNIQUE",
    ),
    (
        "app_access_request_id_unique",
        "CREATE CONSTRAINT app_access_request_id_unique IF NOT EXISTS "
        "FOR (r:App__AccessRequest) REQUIRE r.id IS UNIQUE",
    ),
    (
        "app_user_audit_id_unique",
        "CREATE CONSTRAINT app_user_audit_id_unique IF NOT EXISTS "
        "FOR (a:App__UserAudit) REQUIRE a.id IS UNIQUE",
    ),
]

INDEXES = [
    # Problem indexes
    (
        "problem_status_idx",
        "CREATE INDEX problem_status_idx IF NOT EXISTS FOR (p:Problem) ON (p.status)",
    ),
    (
        "problem_created_idx",
        "CREATE INDEX problem_created_idx IF NOT EXISTS "
        "FOR (p:Problem) ON (p.created_at)",
    ),
    # Paper indexes
    (
        "paper_year_idx",
        "CREATE INDEX paper_year_idx IF NOT EXISTS FOR (p:Paper) ON (p.year)",
    ),
    (
        "paper_arxiv_idx",
        "CREATE INDEX paper_arxiv_idx IF NOT EXISTS FOR (p:Paper) ON (p.arxiv_id)",
    ),
    (
        "paper_openalex_idx",
        "CREATE INDEX paper_openalex_idx IF NOT EXISTS FOR (p:Paper) ON (p.openalex_id)",
    ),
    # Author indexes
    (
        "author_orcid_idx",
        "CREATE INDEX author_orcid_idx IF NOT EXISTS FOR (a:Author) ON (a.orcid)",
    ),
    (
        "author_name_idx",
        "CREATE INDEX author_name_idx IF NOT EXISTS FOR (a:Author) ON (a.name)",
    ),
    # ProblemMention indexes (canonical architecture)
    (
        "mention_paper_idx",
        "CREATE INDEX mention_paper_idx IF NOT EXISTS FOR (m:ProblemMention) ON (m.paper_doi)",
    ),
    (
        "mention_review_status_idx",
        "CREATE INDEX mention_review_status_idx IF NOT EXISTS "
        "FOR (m:ProblemMention) ON (m.review_status)",
    ),
    (
        "mention_concept_idx",
        "CREATE INDEX mention_concept_idx IF NOT EXISTS FOR (m:ProblemMention) ON (m.concept_id)",
    ),
    # ProblemConcept indexes (canonical architecture)
    (
        "concept_mention_count_idx",
        "CREATE INDEX concept_mention_count_idx IF NOT EXISTS "
        "FOR (c:ProblemConcept) ON (c.mention_count)",
    ),
    (
        "concept_status_idx",
        "CREATE INDEX concept_status_idx IF NOT EXISTS FOR (c:ProblemConcept) ON (c.status)",
    ),
    # Topic indexes (E-1)
    (
        "topic_name_idx",
        "CREATE INDEX topic_name_idx IF NOT EXISTS FOR (t:Topic) ON (t.name)",
    ),
    (
        "topic_level_idx",
        "CREATE INDEX topic_level_idx IF NOT EXISTS FOR (t:Topic) ON (t.level)",
    ),
    (
        "topic_source_idx",
        "CREATE INDEX topic_source_idx IF NOT EXISTS FOR (t:Topic) ON (t.source)",
    ),
    # ResearchConcept indexes (E-2)
    (
        "research_concept_name_idx",
        "CREATE INDEX research_concept_name_idx IF NOT EXISTS "
        "FOR (rc:ResearchConcept) ON (rc.name)",
    ),
    # Model indexes (E-3)
    (
        "model_name_idx",
        "CREATE INDEX model_name_idx IF NOT EXISTS "
        "FOR (m:Model) ON (m.name)",
    ),
    (
        "model_is_canonical_idx",
        "CREATE INDEX model_is_canonical_idx IF NOT EXISTS "
        "FOR (m:Model) ON (m.is_canonical)",
    ),
    # Method indexes (E-4)
    (
        "method_name_idx",
        "CREATE INDEX method_name_idx IF NOT EXISTS "
        "FOR (m:Method) ON (m.name)",
    ),
    # Paper.is_stub index (E-5) — filters stubs out of "list all real papers" queries
    (
        "paper_is_stub_idx",
        "CREATE INDEX paper_is_stub_idx IF NOT EXISTS "
        "FOR (p:Paper) ON (p.is_stub)",
    ),
    # PipelineRun index (nightly reports) — backs the newest-first list ordering
    (
        "pipeline_run_started_at_idx",
        "CREATE INDEX pipeline_run_started_at_idx IF NOT EXISTS "
        "FOR (r:PipelineRun) ON (r.started_at)",
    ),
    # In-app user management (ADR-0016).
    (
        "app_access_request_email_idx",
        "CREATE INDEX app_access_request_email_idx IF NOT EXISTS "
        "FOR (r:App__AccessRequest) ON (r.email)",
    ),
    (
        "app_access_request_status_idx",
        "CREATE INDEX app_access_request_status_idx IF NOT EXISTS "
        "FOR (r:App__AccessRequest) ON (r.status)",
    ),
]

# Vector indexes for semantic search (Neo4j 5.x)
VECTOR_INDEXES = [
    # Problem embedding index (original)
    (
        "problem_embedding_idx",
        """
        CREATE VECTOR INDEX problem_embedding_idx IF NOT EXISTS
        FOR (p:Problem)
        ON p.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
    # ProblemMention embedding index (canonical architecture)
    (
        "mention_embedding_idx",
        """
        CREATE VECTOR INDEX mention_embedding_idx IF NOT EXISTS
        FOR (m:ProblemMention)
        ON m.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
    # ProblemConcept embedding index (canonical architecture)
    (
        "concept_embedding_idx",
        """
        CREATE VECTOR INDEX concept_embedding_idx IF NOT EXISTS
        FOR (c:ProblemConcept)
        ON c.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
    # Topic embedding index (E-1)
    (
        "topic_embedding_idx",
        """
        CREATE VECTOR INDEX topic_embedding_idx IF NOT EXISTS
        FOR (t:Topic)
        ON t.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
    # ResearchConcept embedding index (E-2)
    (
        "research_concept_embedding_idx",
        """
        CREATE VECTOR INDEX research_concept_embedding_idx IF NOT EXISTS
        FOR (rc:ResearchConcept)
        ON rc.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
    # Model embedding index (E-3)
    (
        "model_embedding_idx",
        """
        CREATE VECTOR INDEX model_embedding_idx IF NOT EXISTS
        FOR (m:Model)
        ON m.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
    # Method embedding index (E-4)
    (
        "method_embedding_idx",
        """
        CREATE VECTOR INDEX method_embedding_idx IF NOT EXISTS
        FOR (m:Method)
        ON m.embedding
        OPTIONS {
            indexConfig: {
                `vector.dimensions`: 1536,
                `vector.similarity_function`: 'cosine'
            }
        }
        """
    ),
]


class DestructiveOperationRefused(RuntimeError):
    """Raised when a whole-database destructive operation is refused.

    Distinct from returning False: a destructive call that quietly does nothing
    is as dangerous as one that quietly succeeds, because the caller cannot tell
    which happened.
    """


class SchemaManager:
    """
    Manages Neo4j database schema initialization and migrations.

    Provides idempotent schema setup that can be run multiple times safely.
    """

    def __init__(self, repository: Optional[Neo4jRepository] = None):
        """
        Initialize schema manager.

        Args:
            repository: Neo4j repository. Uses global repository if not provided.
        """
        self._repo = repository or get_repository()

    def initialize(self, force: bool = False) -> bool:
        """
        Initialize database schema.

        Creates all constraints, indexes, and vector indexes if they don't exist.
        Tracks schema version for migrations.

        Args:
            force: If True, skip version check and run all migrations.

        Returns:
            True if schema was initialized/updated.
        """
        current_version = self._get_current_version()

        if current_version >= SCHEMA_VERSION and not force:
            logger.info(
                f"Schema is up to date (version {current_version})"
            )
            return False

        logger.info(
            f"Initializing schema (current: {current_version}, target: {SCHEMA_VERSION})"
        )

        # Create constraints
        self._create_constraints()

        # Create indexes
        self._create_indexes()

        # Create vector indexes
        self._create_vector_indexes()

        # Update schema version
        self._set_version(SCHEMA_VERSION)

        logger.info(f"Schema initialized to version {SCHEMA_VERSION}")
        return True

    def _get_current_version(self) -> int:
        """Get current schema version from database."""
        def _get(tx: ManagedTransaction) -> int:
            result = tx.run(
                """
                MATCH (s:SchemaVersion)
                RETURN s.version as version
                ORDER BY s.version DESC
                LIMIT 1
                """
            )
            record = result.single()
            return record["version"] if record else 0

        with self._repo.session() as session:
            return session.execute_read(_get)

    def _set_version(self, version: int) -> None:
        """Set schema version in database."""
        def _set(tx: ManagedTransaction, ver: int) -> None:
            tx.run(
                """
                MERGE (s:SchemaVersion {version: $version})
                SET s.applied_at = $applied_at
                """,
                version=ver,
                applied_at=datetime.now(timezone.utc).isoformat()
            )

        with self._repo.session() as session:
            session.execute_write(lambda tx: _set(tx, version))

    def _create_constraints(self) -> None:
        """Create all constraints."""
        with self._repo.session() as session:
            for name, query in CONSTRAINTS:
                try:
                    session.run(query)
                    logger.debug(f"Created constraint: {name}")
                except Exception as e:
                    # Constraint may already exist
                    logger.debug(f"Constraint {name}: {e}")

    def _create_indexes(self) -> None:
        """Create all indexes."""
        with self._repo.session() as session:
            for name, query in INDEXES:
                try:
                    session.run(query)
                    logger.debug(f"Created index: {name}")
                except Exception as e:
                    logger.debug(f"Index {name}: {e}")

    def _create_vector_indexes(self) -> None:
        """Create vector indexes for semantic search."""
        with self._repo.session() as session:
            for name, query in VECTOR_INDEXES:
                try:
                    session.run(query)
                    logger.info(f"Created vector index: {name}")
                except Exception as e:
                    # Vector index may not be supported or may already exist
                    logger.warning(f"Vector index {name}: {e}")

    def get_schema_info(self) -> dict:
        """
        Get information about current schema.

        Returns:
            Dict with version, constraints, and indexes.
        """
        def _get_constraints(tx: ManagedTransaction) -> list[str]:
            result = tx.run("SHOW CONSTRAINTS")
            return [record["name"] for record in result]

        def _get_indexes(tx: ManagedTransaction) -> list[dict]:
            result = tx.run("SHOW INDEXES")
            return [
                {"name": r["name"], "type": r["type"], "state": r["state"]}
                for r in result
            ]

        with self._repo.session() as session:
            constraints = session.execute_read(_get_constraints)
            indexes = session.execute_read(_get_indexes)

        return {
            "version": self._get_current_version(),
            "target_version": SCHEMA_VERSION,
            "constraints": constraints,
            "indexes": indexes,
        }

    def drop_all(self, confirm: bool = False, *, expect_database: str) -> bool:
        """
        Drop all data and schema (DANGEROUS - use only for testing).

        This ships in the wheel, so it is an importable total wipe available to
        anything that can build a ``SchemaManager``. Issue #78 flagged it as
        reachable from ``scripts/load_sample_problems.py --clear`` against a
        connection derived entirely from the environment, guarded by nothing but
        ``confirm=True``.

        It is kept rather than removed -- ``--clear`` is a legitimate developer
        workflow and deleting a public method is a wider break than the risk
        warrants -- but it is no longer possible to invoke it *by accident*, or
        against a deployed environment at all:

        * ``expect_database`` is required and must name the database actually
          connected. A caller has to state which database it means to destroy,
          so a misconfigured ``NEO4J_DATABASE`` aborts instead of wiping. That
          only holds if the value comes from *outside* the connection:
          ``load_sample_problems.py`` originally passed ``repo._config.database``,
          so both sides of the comparison were derived from the same artefact
          and it could not fail (review finding M2). It now requires
          ``--database NAME`` from the operator.
        * ``ENVIRONMENT=production`` / ``staging`` refuses outright, raising
          rather than returning False, because a silent no-op on a destructive
          call is its own hazard.

        Args:
            confirm: Must be True to execute.
            expect_database: Name of the database the caller intends to wipe.
                Must equal the connected database.

        Returns:
            True if dropped.

        Raises:
            DestructiveOperationRefused: in a deployed environment, or when
                ``expect_database`` does not match the connection.
        """
        if not confirm:
            logger.warning("drop_all requires confirm=True")
            return False

        # Read ENVIRONMENT directly rather than through get_config(): in
        # production get_config() validates the whole configuration and raises
        # if, say, OPENAI_API_KEY is missing. A refusal to wipe the database
        # must not depend on unrelated configuration being valid -- it has to
        # hold precisely when things are misconfigured.
        environment = os.getenv("ENVIRONMENT", "development").strip().lower()
        if environment in {"production", "staging"}:
            raise DestructiveOperationRefused(
                f"Refusing to drop all data: ENVIRONMENT={environment!r}. "
                "This deletes every node and relationship in the connected "
                "database and there is no undo."
            )

        connected = self._repo._config.database
        if expect_database != connected:
            raise DestructiveOperationRefused(
                f"Refusing to drop all data: caller expected to wipe "
                f"{expect_database!r} but the repository is connected to "
                f"{connected!r}. Check NEO4J_DATABASE / NEO4J_URI before retrying."
            )

        def _drop(tx: ManagedTransaction) -> None:
            # Drop all nodes and relationships
            tx.run("MATCH (n) DETACH DELETE n")

        logger.warning(
            "Dropping ALL data from database %r at %s",
            connected,
            self._repo._config.uri,
        )
        with self._repo.session() as session:
            session.execute_write(_drop)

        logger.warning("Dropped all data from database")
        return True


def initialize_schema(force: bool = False) -> bool:
    """
    Initialize database schema (convenience function).

    Args:
        force: If True, skip version check.

    Returns:
        True if schema was initialized/updated.
    """
    manager = SchemaManager()
    return manager.initialize(force=force)


def get_schema_info() -> dict:
    """Get schema information (convenience function)."""
    manager = SchemaManager()
    return manager.get_schema_info()
