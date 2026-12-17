"""V2 router for schema operations.

Provides endpoints for schema validation, inference, and drift detection.
The schema system validates notes against Picoschema definitions without
introducing any new data model -- it works entirely with existing
observations and relations.

Flow: Entity loaded with eager observations/relations -> convert to tuples -> core functions.
"""

from dataclasses import dataclass
from pathlib import Path as FilePath

from fastapi import APIRouter, HTTPException, Path, Query, status
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.deps import (
    SchemaValidationObserverDep,
    EntityRepositoryV2ExternalDep,
    FileServiceV2ExternalDep,
    LinkResolverV2ExternalDep,
    NoteContentQueryServiceDep,
    ProjectExternalIdPathDep,
    SessionDep,
)
from basic_memory.models.knowledge import Entity
from basic_memory.schemas.base import normalize_note_type
from basic_memory.schemas.schema import (
    ValidationReport,
    InferenceReport,
    DriftReport,
    NoteValidationResponse,
    FieldResultResponse,
    FieldFrequencyResponse,
    DriftFieldResponse,
    TypeValidationSummary,
)
from basic_memory.picoschema.resolver import (
    ResolvedSchema,
    SchemaCandidate,
    SchemaSearchFn,
    resolve_schema,
    resolve_schema_with_source,
)
from basic_memory.picoschema.parser import SchemaDefinition
from basic_memory.picoschema.validator import validate_note
from basic_memory.services.schema_validation_hooks import (
    SchemaValidationObserver,
    ValidatedNoteOutcome,
)
from basic_memory.picoschema.inference import infer_schema, NoteData, ObservationData, RelationData
from basic_memory.picoschema.diff import diff_schema
from basic_memory.services.note_content_reads import NoteContentQueryService
from basic_memory.utils import generate_permalink
from basic_memory.file_utils import loads_post, remove_frontmatter
from basic_memory.yaml_policy import SimpleYamlHandler
from typing import Any

# Note: No prefix here -- it's added during registration as /v2/{project_id}/schema
router = APIRouter(tags=["schema"])


# --- ORM to core data conversion ---


def _entity_observations(entity: Entity) -> list[ObservationData]:
    """Extract ObservationData from an entity's observations."""
    return [ObservationData(obs.category, obs.content) for obs in entity.observations]


def _entity_relations(entity: Entity) -> list[RelationData]:
    """Extract RelationData from an entity's outgoing relations.

    Carries the target entity's type on each relation so the inference engine
    can suggest correct types (e.g. works_at -> Organization, not the source type).
    """
    return [
        RelationData(
            relation_type=rel.relation_type,
            target_name=rel.to_name,
            target_note_type=rel.to_entity.note_type if rel.to_entity else None,
        )
        for rel in entity.outgoing_relations
    ]


def _entity_to_note_data(entity: Entity) -> NoteData:
    """Convert an ORM Entity to a NoteData for inference/diff analysis."""
    return NoteData(
        identifier=entity.permalink or entity.file_path,
        observations=_entity_observations(entity),
        relations=_entity_relations(entity),
        frontmatter=_entity_frontmatter(entity),
    )


def _entity_frontmatter(entity: Entity) -> dict[str, Any]:
    """Build a frontmatter dict from an entity's database metadata.

    Used for the notes being validated — their type and schema ref are
    unlikely to change between syncs.
    """
    fm = dict(entity.entity_metadata) if entity.entity_metadata else {}
    if entity.note_type:
        fm.setdefault("type", entity.note_type)
    return fm


@dataclass(frozen=True, slots=True)
class NoteSnapshot:
    """What one validated note says, from the revision the report is about.

    `body` is what follows the closing frontmatter fence, with the whitespace it has
    there -- indentation included, so an indented code block stays code. It is None when
    the request could not read the note's content, which is the only case a schema's
    heading requirements go unchecked.
    """

    frontmatter: dict[str, Any]
    body: str | None = None


async def _schema_frontmatter_from_file(
    file_service: FileServiceV2ExternalDep,
    entity: Entity,
) -> dict[str, Any]:
    """Read a schema entity's frontmatter directly from its file.

    Schema definitions (field declarations, validation mode) are the source
    of truth for validation. Reading from the file ensures schema-validate
    always uses the latest settings, even when the file watcher hasn't
    synced changes to entity_metadata in the database.
    """
    try:
        content = await file_service.read_file_content(entity.file_path)
        post = loads_post(content, handler=SimpleYamlHandler())
        metadata = dict(post.metadata)

        # Trigger: file is mid-edit and missing required schema fields
        # Why: parse_schema_note() raises ValueError for missing entity/schema,
        #   which would turn validation into a 500 response
        # Outcome: fall back to last-known-good database metadata
        if not metadata.get("entity") or not isinstance(metadata.get("schema"), dict):
            logger.warning(
                "Schema file has incomplete frontmatter, falling back to database metadata",
                file_path=entity.file_path,
            )
            return _entity_frontmatter(entity)

        return metadata
    except Exception:
        # Trigger: file is missing, unreadable, or has malformed frontmatter
        # Why: fall back to database metadata rather than failing validation entirely
        # Outcome: behaves like before this change — uses potentially stale data
        logger.warning(
            "Failed to read schema file, falling back to database metadata",
            file_path=entity.file_path,
        )
        return _entity_frontmatter(entity)


async def _note_snapshots_under_validation(
    note_content_query_service: NoteContentQueryService,
    file_service: FileServiceV2ExternalDep,
    session: AsyncSession,
    db_project_id: int,
    entities: list[Entity],
) -> dict[int, NoteSnapshot]:
    """Accepted-revision frontmatter and body, keyed by entity id.

    Prefers the accepted note_content revision -- canonical, and possibly ahead of
    the materialized file -- then the file, then the entity's indexed metadata. The
    body keeps the whitespace it has after the closing fence.
    """
    # Trigger: entity_metadata is the indexed search projection, which stringifies
    #   every value, so `description: 123` and `tags: not-list` both look like text
    # Why: validation must see the author's YAML types and the note's headings, and the
    #   accepted revision is the authoritative copy -- the materialized file can still
    #   lag behind it
    # Outcome: one batched accepted-content read per entity list, then one file read
    #   per note that has no accepted row
    accepted = await note_content_query_service.get_accepted_note_content_batch(
        project_id=db_project_id,
        entity_external_ids=[entity.external_id for entity in entities],
        session=session,
    )
    # NoteContent.external_id mirrors Entity.external_id, which is why the accepted
    # batch is keyed by the entity's external id rather than its row id.
    content_by_external_id = {item.external_id: item.content for item in accepted}

    snapshots: dict[int, NoteSnapshot] = {}
    for entity in entities:
        try:
            content = content_by_external_id.get(entity.external_id)
            if content is None:
                content = await file_service.read_file_content(entity.file_path)
            post = loads_post(content, handler=SimpleYamlHandler())
            # Trigger: post.content is frontmatter.parse's body, which ends in
            #   content.strip(), so the first body line loses its indentation
            # Why: scan_sections needs that indentation to read an indented code block
            #   as code; `    # Code` arrives as `# Code` and counts as a heading
            # Outcome: the body is exactly what follows the closing fence, the same rule
            #   rewrite_frontmatter_fields and the section indexer use
            snapshots[entity.id] = NoteSnapshot(
                frontmatter=dict(post.metadata),
                body=remove_frontmatter(content, strip=False),
            )
        except Exception:
            # Trigger: no accepted content row and the file is missing, unreadable,
            #   or has malformed frontmatter
            # Why: the indexed metadata is a stringified fallback, but a report is
            #   still better than failing the whole validation request
            # Outcome: validates against last-known-good metadata, as before #2202. The
            #   body stays None, so heading checks are skipped rather than guessed at
            #   content the request could not read
            logger.warning(
                "Failed to read note frontmatter, falling back to database metadata",
                file_path=entity.file_path,
            )
            snapshots[entity.id] = NoteSnapshot(frontmatter=_entity_frontmatter(entity))

    return snapshots


# --- Validation ---


async def _resolve_schema_for_api(
    frontmatter: dict[str, Any],
    search_fn: SchemaSearchFn,
) -> SchemaDefinition | None:
    """Resolve a schema and expose authoring errors as client errors."""
    try:
        return await resolve_schema(frontmatter, search_fn)
    except ValueError as exc:
        # Trigger: user-authored schema frontmatter contains an invalid definition
        # Why: the configuration error is actionable by the caller, not a server failure
        # Outcome: API and MCP clients receive the parser's precise message as HTTP 400
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


async def _resolve_note_schema(
    session: AsyncSession,
    entity_repository: EntityRepositoryV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    entity: Entity,
    frontmatter: dict[str, Any],
) -> ResolvedSchema[Entity] | None:
    """Keep the selected schema entity attached to the definition we validate.

    Single-note and batch validation must report the same authoritative
    identity. Re-querying after validation can choose a different schema and
    cannot disambiguate multiple matches from the covered type alone.
    """
    schema_ref = frontmatter.get("schema")

    async def search_fn(query: str) -> list[SchemaCandidate[Entity]]:
        entities = await _find_schema_entities(
            session,
            entity_repository,
            query,
            allow_reference_match=isinstance(schema_ref, str) and query == schema_ref,
        )
        return [
            SchemaCandidate(await _schema_frontmatter_from_file(file_service, candidate), candidate)
            for candidate in entities
        ]

    try:
        return await resolve_schema_with_source(frontmatter, search_fn, inline_source=entity)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/schema/validate", response_model=ValidationReport)
async def validate_schema(
    entity_repository: EntityRepositoryV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    link_resolver: LinkResolverV2ExternalDep,
    session: SessionDep,
    validation_observer: SchemaValidationObserverDep,
    db_project_id: ProjectExternalIdPathDep,
    note_content_query_service: NoteContentQueryServiceDep,
    project_id: str = Path(..., description="Project external UUID"),
    note_type: str | None = Query(None, description="Note type to validate"),
    identifier: str | None = Query(None, description="Specific note identifier"),
):
    """Validate notes against their resolved schemas.

    Validates a specific note (by identifier), all notes of a given type, or —
    when neither is provided — all notes of every type that has a schema
    defined, with a per-type breakdown in type_summaries.
    Returns warnings/errors based on the schema's validation mode.

    Schema definitions are read directly from their files to ensure the
    latest settings (validation mode, field declarations) are always used,
    even when file changes haven't been synced to the database yet.
    """
    results: list[NoteValidationResponse] = []
    outcomes: list[ValidatedNoteOutcome] = []

    # --- Single note validation ---
    if identifier:
        # Resolve identifier flexibly (permalink, title, path, fuzzy)
        # to match how read_note and other tools resolve identifiers
        entity = await link_resolver.resolve_link(identifier, session=session)
        if not entity:
            # A request that resolved to nothing still validated nothing, which
            # is the same report the note-type branch produces for an empty
            # type. Returning it without telling the observer would make the
            # once-per-request contract depend on how the request was scoped.
            return await _observed(
                validation_observer,
                project_external_id=project_id,
                outcomes=outcomes,
                report=ValidationReport(note_type=note_type, total_notes=0, total_entities=0),
            )

        frontmatter = _entity_frontmatter(entity)
        schema_ref = frontmatter.get("schema")

        resolved = await _resolve_note_schema(
            session, entity_repository, file_service, entity, frontmatter
        )
        if resolved is not None:
            snapshots = await _note_snapshots_under_validation(
                note_content_query_service, file_service, session, db_project_id, [entity]
            )
            snapshot = snapshots[entity.id]
            result = validate_note(
                entity.title or entity.permalink or identifier,
                resolved.definition,
                _entity_observations(entity),
                _entity_relations(entity),
                frontmatter=snapshot.frontmatter,
                body=snapshot.body,
            )
            response = _to_note_validation_response(result)
            results.append(response)
            outcomes.append(
                ValidatedNoteOutcome(
                    note_external_id=entity.external_id,
                    schema_entity=response.schema_entity,
                    schema_reference=schema_ref if isinstance(schema_ref, str) else None,
                    passed=response.passed,
                    schema_external_id=resolved.source.external_id,
                    schema_kind=resolved.kind,
                )
            )

        return await _observed(
            validation_observer,
            project_external_id=project_id,
            outcomes=outcomes,
            report=ValidationReport(
                note_type=note_type or entity.note_type,
                total_notes=len(results),
                total_entities=1,
                valid_count=1 if (results and results[0].passed) else 0,
                warning_count=sum(len(r.warnings) for r in results),
                error_count=sum(len(r.errors) for r in results),
                results=results,
            ),
        )

    # --- Batch validation by note type ---
    if note_type:
        canonical_note_type = normalize_note_type(note_type)
        entities = await _find_by_note_type(session, entity_repository, canonical_note_type)
        results = await _validate_note_entities(
            session,
            entity_repository,
            file_service,
            entities,
            outcomes,
            db_project_id=db_project_id,
            note_content_query_service=note_content_query_service,
        )
        return await _observed(
            validation_observer,
            project_external_id=project_id,
            outcomes=outcomes,
            report=ValidationReport(
                note_type=canonical_note_type,
                total_notes=len(results),
                total_entities=len(entities),
                valid_count=sum(1 for r in results if r.passed),
                warning_count=sum(len(r.warnings) for r in results),
                error_count=sum(len(r.errors) for r in results),
                results=results,
            ),
        )

    # --- All-types validation ---
    # Trigger: neither identifier nor note_type was provided
    # Why: validate with no arguments should check every note type that
    #   has a schema defined instead of returning an empty report (#1013)
    # Outcome: aggregated report with a per-type breakdown in type_summaries
    covered_types = await _schema_covered_note_types(session, entity_repository)

    type_summaries: list[TypeValidationSummary] = []
    total_entities = 0
    for target_type in covered_types:
        entities = await _find_by_note_type(session, entity_repository, target_type)
        type_results = await _validate_note_entities(
            session,
            entity_repository,
            file_service,
            entities,
            outcomes,
            db_project_id=db_project_id,
            note_content_query_service=note_content_query_service,
        )
        type_summaries.append(
            TypeValidationSummary(
                note_type=target_type,
                total_notes=len(type_results),
                total_entities=len(entities),
                valid_count=sum(1 for r in type_results if r.passed),
                warning_count=sum(len(r.warnings) for r in type_results),
                error_count=sum(len(r.errors) for r in type_results),
            )
        )
        results.extend(type_results)
        total_entities += len(entities)

    return await _observed(
        validation_observer,
        project_external_id=project_id,
        outcomes=outcomes,
        report=ValidationReport(
            note_type=None,
            total_notes=len(results),
            total_entities=total_entities,
            valid_count=sum(1 for r in results if r.passed),
            warning_count=sum(len(r.warnings) for r in results),
            error_count=sum(len(r.errors) for r in results),
            results=results,
            type_summaries=type_summaries,
        ),
    )


async def _observed(
    observer: SchemaValidationObserver,
    *,
    project_external_id: str,
    outcomes: list[ValidatedNoteOutcome],
    report: ValidationReport,
) -> ValidationReport:
    """Tell the observer what was validated, then return the report unchanged.

    Every exit from `validate_schema` goes through here, so an observer sees a
    validation exactly once however the request was scoped -- one note, one
    type, or every schema-covered type.
    """
    await observer.on_notes_validated(
        project_external_id=project_external_id,
        outcomes=outcomes,
    )
    return report


# --- Inference ---


@router.post("/schema/infer", response_model=InferenceReport)
async def infer_schema_endpoint(
    entity_repository: EntityRepositoryV2ExternalDep,
    session: SessionDep,
    project_id: str = Path(..., description="Project external UUID"),
    note_type: str = Query(..., description="Note type to analyze"),
    threshold: float = Query(0.25, description="Minimum frequency for optional fields"),
):
    """Infer a schema from existing notes of a given type.

    Examines observation categories and relation types across all notes
    of the given type. Returns frequency analysis and suggested Picoschema.
    """
    canonical_note_type = normalize_note_type(note_type)
    entities = await _find_by_note_type(session, entity_repository, canonical_note_type)
    notes_data = [_entity_to_note_data(entity) for entity in entities]

    result = infer_schema(canonical_note_type, notes_data, optional_threshold=threshold)

    return InferenceReport(
        note_type=result.note_type,
        notes_analyzed=result.notes_analyzed,
        field_frequencies=[
            FieldFrequencyResponse(
                name=f.name,
                source=f.source,
                count=f.count,
                total=f.total,
                percentage=f.percentage,
                sample_values=f.sample_values,
                is_array=f.is_array,
                target_type=f.target_type,
            )
            for f in result.field_frequencies
        ],
        suggested_schema=result.suggested_schema,
        suggested_required=result.suggested_required,
        suggested_optional=result.suggested_optional,
        excluded=result.excluded,
    )


# --- Drift Detection ---


# Note types are free text and may contain "/" (e.g. "CI/CD"); the path converter
# keeps such a type in one parameter instead of failing the route match with a 404.
@router.get("/schema/diff/{note_type:path}", response_model=DriftReport)
async def diff_schema_endpoint(
    entity_repository: EntityRepositoryV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    session: SessionDep,
    note_type: str = Path(..., description="Note type to check for drift"),
    project_id: str = Path(..., description="Project external UUID"),
):
    """Show drift between a schema definition and actual note usage.

    Compares the existing schema for an entity type against how notes
    of that type are actually structured. Identifies new fields, dropped
    fields, and cardinality changes.
    """

    async def search_fn(query: str) -> list[dict[str, Any]]:
        entities = await _find_schema_entities(session, entity_repository, query)
        return [await _schema_frontmatter_from_file(file_service, e) for e in entities]

    # Resolve schema by note type
    canonical_note_type = normalize_note_type(note_type)
    schema_frontmatter = {"type": canonical_note_type}
    schema_def = await _resolve_schema_for_api(schema_frontmatter, search_fn)

    if not schema_def:
        return DriftReport(note_type=canonical_note_type, schema_found=False)

    # Collect all notes of this type
    entities = await _find_by_note_type(session, entity_repository, canonical_note_type)
    notes_data = [_entity_to_note_data(entity) for entity in entities]

    result = diff_schema(schema_def, notes_data)

    return DriftReport(
        note_type=note_type,
        new_fields=[
            DriftFieldResponse(
                name=f.name,
                source=f.source,
                count=f.count,
                total=f.total,
                percentage=f.percentage,
            )
            for f in result.new_fields
        ],
        dropped_fields=[
            DriftFieldResponse(
                name=f.name,
                source=f.source,
                count=f.count,
                total=f.total,
                percentage=f.percentage,
            )
            for f in result.dropped_fields
        ],
        cardinality_changes=result.cardinality_changes,
        notes_compared=len(notes_data),
    )


# --- Helpers ---


async def _validate_note_entities(
    session: AsyncSession,
    entity_repository: EntityRepositoryV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    entities: list[Entity],
    outcomes: list[ValidatedNoteOutcome] | None = None,
    *,
    db_project_id: int,
    note_content_query_service: NoteContentQueryService,
) -> list[NoteValidationResponse]:
    """Validate a batch of note entities against their resolved schemas.

    Entities whose frontmatter resolves to no schema are skipped, which is why
    a report's total_notes can be lower than its total_entities.
    """
    results: list[NoteValidationResponse] = []

    # One accepted-content batch for the whole list, so all-types validation does
    # not turn into a query per note.
    snapshots = await _note_snapshots_under_validation(
        note_content_query_service, file_service, session, db_project_id, entities
    )

    for entity in entities:
        # Schema resolution keeps reading indexed metadata: what schema a note
        # points at does not depend on the YAML types of its other keys.
        frontmatter = _entity_frontmatter(entity)
        schema_ref = frontmatter.get("schema")

        resolved = await _resolve_note_schema(
            session, entity_repository, file_service, entity, frontmatter
        )
        if resolved is not None:
            snapshot = snapshots[entity.id]
            result = validate_note(
                entity.title or entity.permalink or entity.file_path,
                resolved.definition,
                _entity_observations(entity),
                _entity_relations(entity),
                frontmatter=snapshot.frontmatter,
                body=snapshot.body,
            )
            response = _to_note_validation_response(result)
            results.append(response)
            if outcomes is not None:
                outcomes.append(
                    ValidatedNoteOutcome(
                        note_external_id=entity.external_id,
                        schema_entity=response.schema_entity,
                        schema_reference=schema_ref if isinstance(schema_ref, str) else None,
                        passed=response.passed,
                        schema_external_id=resolved.source.external_id,
                        schema_kind=resolved.kind,
                    )
                )

    return results


async def _schema_covered_note_types(
    session: AsyncSession,
    entity_repository: EntityRepositoryV2ExternalDep,
) -> dict[str, list[str]]:
    """Map each schema-covered target type to the stored note_type values it covers.

    Coverage comes from both standalone schema notes and notes that carry inline
    schemas or explicit schema references. Schema authors and legacy database rows
    may use different spellings, so both sides use the same note-type canonicalizer
    as the write boundary. Standalone targets with no matching notes map to an empty
    list so they still appear in the report.
    """
    # Ordered so the first-label-wins rule below does not depend on row order.
    schema_query = (
        entity_repository.select().where(Entity.note_type == "schema").order_by(Entity.id)
    )
    schema_result = await entity_repository.execute_query(session, schema_query)

    # normalized target -> (display label, stored note types); first label wins
    targets: dict[str, tuple[str, set[str]]] = {}
    for schema_entity in schema_result.scalars().all():
        target = (schema_entity.entity_metadata or {}).get("entity")
        if isinstance(target, str) and target:
            targets.setdefault(normalize_note_type(target), (target, set()))

    # Column-only select: skip eager-load options, which apply only to full entities.
    # Reading metadata here also discovers inline schemas and explicit references;
    # those notes are covered even when their type differs from a schema's entity.
    note_query = entity_repository.select(Entity.note_type, Entity.entity_metadata).where(
        Entity.note_type != "schema"
    )
    note_result = await entity_repository.execute_query(
        session, note_query, use_query_options=False
    )
    for stored_type, metadata in note_result.all():
        if not stored_type:
            continue

        normalized_type = normalize_note_type(stored_type)
        if normalized_type in targets:
            targets[normalized_type][1].add(stored_type)

        schema_value = (metadata or {}).get("schema")
        has_direct_schema = isinstance(schema_value, dict) or (
            isinstance(schema_value, str) and bool(schema_value)
        )
        if has_direct_schema:
            _, stored_types = targets.setdefault(normalized_type, (stored_type, set()))
            stored_types.add(stored_type)

    return {
        display_label: sorted(stored_types)
        for _, (display_label, stored_types) in sorted(targets.items())
    }


async def _find_by_note_type(
    session: AsyncSession,
    entity_repository: EntityRepositoryV2ExternalDep,
    note_type: str,
) -> list[Entity]:
    """Find canonical and legacy spellings that represent one logical note type."""
    canonical_note_type = normalize_note_type(note_type)

    # Legacy databases may contain values written before note types were canonicalized.
    # Resolve their exact stored spellings in Python, where the shared normalizer can
    # handle camel-case as well as case and punctuation without backend-specific SQL.
    stored_types_query = entity_repository.select(Entity.note_type).distinct()
    stored_types_result = await entity_repository.execute_query(
        session,
        stored_types_query,
        use_query_options=False,
    )
    stored_types = {
        stored_type
        for stored_type in stored_types_result.scalars().all()
        if stored_type and normalize_note_type(stored_type) == canonical_note_type
    }
    if not stored_types:
        return []

    query = entity_repository.select().where(Entity.note_type.in_(stored_types))
    result = await entity_repository.execute_query(session, query)
    return list(result.scalars().all())


async def _find_schema_entities(
    session: AsyncSession,
    entity_repository: EntityRepositoryV2ExternalDep,
    target_note_type: str,
    *,
    allow_reference_match: bool = False,
) -> list[Entity]:
    """Find schema entities for resolver lookups.

    Resolution strategy:
    1) Always try exact entity_metadata['entity'] match (for implicit type lookup
       and explicit references that use entity names)
    2) Only when allow_reference_match=True and no entity match was found, try
       exact reference matching by title/permalink (explicit schema references)
    """
    # The resolver takes the first candidate, so the oldest schema for a type wins.
    # Without an ORDER BY the winner would follow physical row order, which changes
    # when a row is updated (Postgres) or the planner picks a different index.
    query = entity_repository.select().where(Entity.note_type == "schema").order_by(Entity.id)
    result = await entity_repository.execute_query(session, query)
    entities = list(result.scalars().all())

    normalized_target_type = normalize_note_type(target_note_type)

    entity_matches = [
        e
        for e in entities
        if e.entity_metadata
        and isinstance(e.entity_metadata.get("entity"), str)
        and normalize_note_type(e.entity_metadata["entity"]) == normalized_target_type
    ]
    if entity_matches:
        return entity_matches

    if not allow_reference_match:
        return []

    normalized_target_reference = generate_permalink(target_note_type)
    reference_matches: list[Entity] = []
    for entity in entities:
        candidate_refs: list[str] = []
        if entity.title:
            candidate_refs.append(entity.title)
        if entity.permalink:
            candidate_refs.append(entity.permalink)
            candidate_refs.append(FilePath(entity.permalink).name)

        if any(generate_permalink(ref) == normalized_target_reference for ref in candidate_refs):
            reference_matches.append(entity)

    return reference_matches


def _to_note_validation_response(result) -> NoteValidationResponse:
    """Convert a core ValidationResult to a Pydantic response model."""
    return NoteValidationResponse(
        note_identifier=result.note_identifier,
        schema_entity=result.schema_entity,
        passed=result.passed,
        field_results=[
            FieldResultResponse(
                field_name=fr.field.name,
                field_type=fr.field.type,
                required=fr.field.required,
                status=fr.status,
                values=fr.values,
                message=fr.message,
            )
            for fr in result.field_results
        ],
        unmatched_observations=result.unmatched_observations,
        unmatched_relations=result.unmatched_relations,
        warnings=result.warnings,
        errors=result.errors,
    )
