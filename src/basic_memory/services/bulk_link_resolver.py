"""Bulk exact link resolution for project relation repair."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol
import uuid as uuid_mod

from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.config import BasicMemoryConfig
from basic_memory.indexing.models import RelationTargetRequest
from basic_memory.markdown.note_fragments import split_heading_fragment
from basic_memory.markdown.path_links import is_path_target, resolve_project_path
from basic_memory.models import Project
from basic_memory.repository.entity_repository import EntityRepository, LinkIdentityKeys
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.services.link_resolver import normalize_link_text
from basic_memory.utils import (
    build_permalink_resolution_candidates,
    file_path_alias,
    generate_permalink,
    own_project_remainder,
    normalize_project_reference,
    permalink_comes_from_file_name,
)
from basic_memory.workspace_context import current_workspace_permalink_context


# --- Target parsing ---


@dataclass(frozen=True, slots=True)
class RelationTargetReference:
    """One original relation target and its normalized routing form."""

    original: str
    identifier: str
    explicitly_qualified: bool
    # The note a path target is relative to; identity targets carry none.
    source_path: str | None = None

    @classmethod
    def parse(cls, link_text: str, source_path: str | None = None) -> "RelationTargetReference":
        """Normalize wikilink syntax once for the whole bulk-resolution pass."""
        clean_text, _ = normalize_link_text(link_text)
        if is_path_target(clean_text):
            return cls(
                original=link_text,
                identifier=clean_text,
                explicitly_qualified=False,
                source_path=source_path,
            )
        # Trigger: the target may carry a `#Heading` fragment (#135) whose text has `::`.
        # Why: `::` is the cross-project marker, and `[[Plan#std::vector]]` carries one
        #   only inside its heading. Reading the marker from the whole spelling marks the
        #   target qualified with a project named 'Plan#std', so the relation is dropped.
        # Outcome: only the note part may qualify a lookup; an unqualified note part keeps
        #   the spelling intact for the literal lookup the snapshot tries first.
        note_text, heading = split_heading_fragment(clean_text)
        explicitly_qualified = "::" in (note_text if heading is not None else clean_text)
        return cls(
            original=link_text,
            identifier=normalize_project_reference(clean_text)
            if explicitly_qualified
            else clean_text,
            explicitly_qualified=explicitly_qualified,
        )

    @classmethod
    def from_request(cls, request: RelationTargetRequest) -> "RelationTargetReference":
        return cls.parse(request.link_text, request.source_path)

    @property
    def is_path(self) -> bool:
        return is_path_target(self.identifier)

    def project_path(self) -> tuple[str | None, str]:
        """Return a possible project prefix and its remaining target path."""
        if self.is_path or "/" not in self.identifier:
            return None, self.identifier

        project_prefix, remainder = self.identifier.split("/", 1)
        if not project_prefix or not remainder:
            return None, self.identifier
        return project_prefix, remainder

    def without_heading_fragment(self) -> "RelationTargetReference | None":
        """The same target with its ``#Heading`` fragment dropped, or None when it has none.

        The fragment is authored navigation; the note part is the identity an edge
        points at (#135). Everything routing reads -- the original spelling, the
        explicitness mark, the source path -- stays as the author's.
        """
        note, heading = split_heading_fragment(self.identifier)
        if heading is None:
            return None
        return replace(self, identifier=note)


# --- Snapshot indexes ---


class LinkTargetIdentity(Protocol):
    """The fields a link can name a note by.

    Snapshots load `EntityLinkIdentity` rows; a full `Entity` also satisfies this.
    """

    @property
    def id(self) -> int: ...

    @property
    def external_id(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def permalink(self) -> str | None: ...

    @property
    def file_path(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ProjectReferenceIndex:
    """Project registry snapshot with the regular resolver's lookup precedence."""

    projects_by_id: Mapping[int, Project]
    projects_by_name: Mapping[str, Project]
    projects_by_casefolded_name: Mapping[str, Project]
    projects_by_permalink: Mapping[str, Project]

    @classmethod
    def from_projects(cls, projects: Sequence[Project]) -> "ProjectReferenceIndex":
        """Index one stable project-registry read for repeated target routing."""
        return cls(
            projects_by_id={project.id: project for project in projects},
            projects_by_name={project.name: project for project in projects},
            projects_by_casefolded_name={project.name.casefold(): project for project in projects},
            projects_by_permalink={project.permalink: project for project in projects},
        )

    def find(self, identifier: str) -> Project | None:
        """Resolve a project name or permalink using the single-link precedence."""
        return (
            self.projects_by_name.get(identifier)
            or self.projects_by_casefolded_name.get(identifier.casefold())
            or self.projects_by_permalink.get(generate_permalink(identifier))
        )


@dataclass(frozen=True, slots=True)
class StrictProjectLinkMatch:
    """Exact project-local match, including ambiguity that blocks fallback routing."""

    entity: LinkTargetIdentity | None
    ambiguous: bool = False


@dataclass(frozen=True, slots=True)
class ProjectEntityIdentityIndex:
    """Lightweight project entity identities used by one bulk-resolution pass."""

    project: Project
    by_external_id: Mapping[str, LinkTargetIdentity]
    by_permalink: Mapping[str, LinkTargetIdentity]
    by_title: Mapping[str, tuple[LinkTargetIdentity, ...]]
    by_file_path: Mapping[str, LinkTargetIdentity]
    by_file_path_alias: Mapping[str, LinkTargetIdentity]

    @classmethod
    def from_entities(
        cls,
        project: Project,
        entities: Sequence[LinkTargetIdentity],
    ) -> "ProjectEntityIdentityIndex":
        """Build deterministic exact-match indexes without graph relationships."""
        title_matches: dict[str, list[LinkTargetIdentity]] = {}
        by_external_id: dict[str, LinkTargetIdentity] = {}
        by_permalink: dict[str, LinkTargetIdentity] = {}
        by_file_path: dict[str, LinkTargetIdentity] = {}
        file_path_alias_matches: dict[str, list[LinkTargetIdentity]] = {}

        for entity in entities:
            by_external_id[entity.external_id] = entity
            if entity.permalink is not None:
                by_permalink[entity.permalink] = entity
            title_matches.setdefault(entity.title, []).append(entity)
            by_file_path[entity.file_path] = entity
            file_path_alias_matches.setdefault(file_path_alias(entity.file_path), []).append(entity)

        return cls(
            project=project,
            by_external_id=by_external_id,
            by_permalink=by_permalink,
            by_title={
                title: tuple(
                    sorted(matches, key=lambda entity: (len(entity.file_path), entity.file_path))
                )
                for title, matches in title_matches.items()
            },
            by_file_path=by_file_path,
            by_file_path_alias={
                alias: matches[0]
                for alias, matches in file_path_alias_matches.items()
                if len(matches) == 1
            },
        )

    def resolve_strict(
        self,
        identifier: str,
        *,
        include_project_permalinks: bool,
        workspace_permalink: str | None,
    ) -> StrictProjectLinkMatch:
        """Apply exact permalink, title, and normalized path precedence in memory."""
        permalink_candidates = build_permalink_resolution_candidates(
            identifier,
            self.project.permalink,
            include_project=include_project_permalinks,
            workspace_permalink=workspace_permalink,
        )
        title_matches = self.by_title.get(identifier, ())
        ambiguous_title = len(title_matches) > 1
        exact_identifier = normalize_project_reference(identifier).strip("/")
        # Trigger: the target carries an authored `#Heading` fragment (#135).
        # Why: `generate_permalink('Plan#Budget')` is `plan-budget`, the permalink of an
        #   unrelated `Plan Budget`, so any derived candidate would let the fragment
        #   steal that note.
        # Outcome: only the caller's verbatim spelling may match in the permalink step;
        #   the title and file-path steps below still compare the spelling exactly.
        heading_fragment = split_heading_fragment(identifier)[1] is not None

        for candidate_permalink in permalink_candidates:
            entity = self.by_permalink.get(candidate_permalink)
            if entity is None:
                continue
            if heading_fragment and candidate_permalink != exact_identifier:
                break
            if ambiguous_title and candidate_permalink != exact_identifier:
                break
            # Same rule as LinkResolver: a `.md` file path whose slug is another note's
            # permalink only by collision leaves the permalink step to the title and path steps.
            if candidate_permalink != exact_identifier and self._is_slug_collision(
                identifier,
                candidate_permalink,
                entity,
                include_project_permalinks=include_project_permalinks,
                workspace_permalink=workspace_permalink,
            ):
                break
            return StrictProjectLinkMatch(entity)

        if len(title_matches) == 1:
            return StrictProjectLinkMatch(title_matches[0])

        normalized_path = Path(identifier).as_posix()
        path_match = self.by_file_path.get(normalized_path)
        if path_match is not None:
            return StrictProjectLinkMatch(path_match)

        path_with_md = normalized_path
        can_use_stem_path = "/" in normalized_path or not ambiguous_title
        has_markdown_extension = normalized_path.casefold().endswith(".md")
        if not has_markdown_extension and can_use_stem_path:
            path_with_md = f"{normalized_path}.md"
            path_match = self.by_file_path.get(path_with_md)
            if path_match is not None:
                return StrictProjectLinkMatch(path_match)

        if has_markdown_extension or can_use_stem_path:
            alias_match = self.by_file_path_alias.get(file_path_alias(path_with_md))
            if alias_match is not None:
                return StrictProjectLinkMatch(alias_match)

        return StrictProjectLinkMatch(entity=None, ambiguous=ambiguous_title)

    def _is_slug_collision(
        self,
        identifier: str,
        candidate_permalink: str,
        holder: LinkTargetIdentity,
        *,
        include_project_permalinks: bool,
        workspace_permalink: str | None,
    ) -> bool:
        """Whether a permalink match for a `.md` path is another file's name slugging alike.

        See `LinkResolver._is_slug_collision`: the caller named a stored file, and `holder`
        holds the slug only because of its own file name, not by a frontmatter claim.
        """
        if not identifier.casefold().endswith(".md"):
            return False
        exact_path = Path(identifier).as_posix()
        return (
            holder.file_path != exact_path
            and exact_path in self.by_file_path
            and permalink_comes_from_file_name(
                candidate_permalink,
                holder.file_path,
                self.project.permalink,
                include_project=include_project_permalinks,
                workspace_permalink=workspace_permalink,
            )
        )


@dataclass(frozen=True, slots=True)
class BulkLinkResolutionSnapshot:
    """All project and entity identity state used by one bulk-resolution pass."""

    current_project_id: int
    projects: ProjectReferenceIndex
    entity_indexes: Mapping[int, ProjectEntityIdentityIndex]
    include_project_permalinks: bool
    workspace_permalink: str | None

    def resolve(self, target: RelationTargetReference) -> LinkTargetIdentity | None:
        """Resolve one parsed target without additional I/O.

        The literal spelling goes first, so a note genuinely named ``C# Notes``
        wins; only a true miss falls back to the note part of a ``#Heading``
        fragment (#135), which is the identity the edge points at.
        """
        literal = self._resolve_identity(target)
        # Trigger: the literal spelling matches more than one note (two `C# Notes`).
        # Why: ambiguity is not a miss. Retrying the note part would bind the relation
        #   to `C`, while bm_read re-raises AMBIGUOUS for the same spelling, so relation
        #   repair would silently disagree with the read surface.
        # Outcome: only a true miss falls back; an ambiguous literal stays unresolved.
        if literal.entity is not None or literal.ambiguous:
            return literal.entity
        note_target = target.without_heading_fragment()
        return self._resolve_identity(note_target).entity if note_target is not None else None

    def _resolve_identity(self, target: RelationTargetReference) -> StrictProjectLinkMatch:
        """Resolve one parsed target's own spelling against the snapshot indexes."""
        current_index = self.entity_indexes[self.current_project_id]

        # Path targets are file identities relative to their source note, never
        # title, permalink or cross-project guesses, including while absent.
        if target.is_path:
            project_path = resolve_project_path(target.identifier, target.source_path)
            return StrictProjectLinkMatch(
                current_index.by_file_path.get(project_path[1:]) if project_path else None
            )

        try:
            external_id = str(uuid_mod.UUID(target.identifier))
        except ValueError:
            external_id = None
        if external_id is not None:
            external_id_match = current_index.by_external_id.get(external_id)
            if external_id_match is not None:
                return StrictProjectLinkMatch(external_id_match)

        project_prefix, remainder = target.project_path()
        referenced_project = (
            self.projects.find(project_prefix) if project_prefix is not None else None
        )

        if target.explicitly_qualified:
            if referenced_project is None:
                return StrictProjectLinkMatch(None)
            return self.entity_indexes[referenced_project.id].resolve_strict(
                remainder,
                include_project_permalinks=self.include_project_permalinks,
                workspace_permalink=self.workspace_permalink,
            )

        current_match = current_index.resolve_strict(
            target.identifier,
            include_project_permalinks=self.include_project_permalinks,
            workspace_permalink=self.workspace_permalink,
        )
        if current_match.entity is not None or current_match.ambiguous:
            return current_match

        # Trigger: the target is qualified with this project's own routing prefix
        #   (`[[main/assets/a.txt]]`, `[[team-paul/main/Some Title]]`).
        # Why: permalink candidates strip that prefix, but title and file-path
        #   lookups saw the qualified text; a resource (permalink NULL) or a title
        #   could never match, and every reindex repeated the miss.
        # Outcome: the same strict lookups run on the project-relative remainder,
        #   using the helper LinkResolver uses for its own-project retry.
        own_remainder = own_project_remainder(
            target.identifier,
            current_index.project.permalink,
            workspace_permalink=self.workspace_permalink,
        )
        if own_remainder:
            own_match = current_index.resolve_strict(
                own_remainder,
                include_project_permalinks=self.include_project_permalinks,
                workspace_permalink=self.workspace_permalink,
            )
            if own_match.entity is not None or own_match.ambiguous:
                return own_match

        if referenced_project is None or referenced_project.id == self.current_project_id:
            return StrictProjectLinkMatch(None)
        return self.entity_indexes[referenced_project.id].resolve_strict(
            remainder,
            include_project_permalinks=self.include_project_permalinks,
            workspace_permalink=self.workspace_permalink,
        )


# --- Lookup keys ---


def _add_strict_keys(
    keys: LinkIdentityKeys,
    identifier: str,
    project: Project,
    *,
    include_project_permalinks: bool,
    workspace_permalink: str | None,
) -> None:
    """Add every key `ProjectEntityIdentityIndex.resolve_strict` can look ``identifier`` up by."""
    keys.permalinks.update(
        build_permalink_resolution_candidates(
            identifier,
            project.permalink,
            include_project=include_project_permalinks,
            workspace_permalink=workspace_permalink,
        )
    )
    keys.titles.add(identifier)
    path = Path(identifier).as_posix()
    keys.file_path_aliases.update((file_path_alias(path), file_path_alias(f"{path}.md")))


def link_identity_keys_by_project(
    targets: Sequence[RelationTargetReference],
    *,
    current_project: Project,
    projects: ProjectReferenceIndex,
    include_project_permalinks: bool,
    workspace_permalink: str | None,
) -> dict[int, LinkIdentityKeys]:
    """Return the keys these targets can match, per project they can match in.

    `BulkLinkResolutionSnapshot.resolve` tries these lookups in order and stops at the
    first match. Which one wins depends on the notes, so this collects all of them. A
    lookup added there must be added here, or the notes it needs are never read.
    """
    keys_by_project = {current_project.id: LinkIdentityKeys()}
    current_keys = keys_by_project[current_project.id]

    def add_strict(project: Project, identifier: str) -> None:
        _add_strict_keys(
            keys_by_project.setdefault(project.id, LinkIdentityKeys()),
            identifier,
            project,
            include_project_permalinks=include_project_permalinks,
            workspace_permalink=workspace_permalink,
        )

    for original in targets:
        for target in (original, original.without_heading_fragment()):
            if target is None:
                continue
            if target.is_path:
                project_path = resolve_project_path(target.identifier, target.source_path)
                if project_path:
                    current_keys.file_path_aliases.add(file_path_alias(project_path[1:]))
                continue

            try:
                current_keys.external_ids.add(str(uuid_mod.UUID(target.identifier)))
            except ValueError:
                pass

            project_prefix, remainder = target.project_path()
            referenced_project = (
                projects.find(project_prefix) if project_prefix is not None else None
            )
            if referenced_project is not None:
                add_strict(referenced_project, remainder)
            if target.explicitly_qualified:
                continue

            add_strict(current_project, target.identifier)
            own_remainder = own_project_remainder(
                target.identifier,
                current_project.permalink,
                workspace_permalink=workspace_permalink,
            )
            if own_remainder:
                add_strict(current_project, own_remainder)
    return keys_by_project


# --- Snapshot loading ---


async def load_bulk_link_resolution_snapshot(
    targets: Sequence[RelationTargetReference],
    *,
    entity_repository: EntityRepository,
    project_repository: ProjectRepository,
    app_config: BasicMemoryConfig,
    session: AsyncSession,
    only_entities: Sequence[LinkTargetIdentity] | None = None,
) -> BulkLinkResolutionSnapshot:
    """Load the notes these targets can name, indexed by project.

    ``only_entities`` replaces the project's notes with just those notes, and
    leaves other projects empty. Resolving against it answers "could one of these
    notes be this link's target?" without reading any other note.
    """
    current_project_id = entity_repository.project_id
    if current_project_id is None:  # pragma: no cover
        raise RuntimeError("Bulk link resolution requires a project-scoped repository")

    projects = list(await project_repository.find_all(session, use_load_options=False))
    project_index = ProjectReferenceIndex.from_projects(projects)
    if current_project_id not in project_index.projects_by_id:
        raise RuntimeError(f"Current project {current_project_id} does not exist")

    workspace_context = current_workspace_permalink_context()
    workspace_permalink = (
        workspace_context.workspace_slug
        if workspace_context and workspace_context.should_prefix_permalinks
        else None
    )
    keys_by_project = link_identity_keys_by_project(
        targets,
        current_project=project_index.projects_by_id[current_project_id],
        projects=project_index,
        include_project_permalinks=app_config.permalinks_include_project,
        workspace_permalink=workspace_permalink,
    )

    entity_indexes: dict[int, ProjectEntityIdentityIndex] = {}
    for project_id, keys in sorted(keys_by_project.items()):
        project = project_index.projects_by_id[project_id]
        if only_entities is not None:
            # A narrowed snapshot never matches another project's notes. Relation
            # writes only accept targets in the source note's own project.
            narrowed = only_entities if project_id == current_project_id else ()
            entity_indexes[project_id] = ProjectEntityIdentityIndex.from_entities(project, narrowed)
            continue
        project_entity_repository = (
            entity_repository
            if project_id == current_project_id
            else EntityRepository(project_id=project_id)
        )
        identities = await project_entity_repository.find_link_identities(session, keys)
        entity_indexes[project_id] = ProjectEntityIdentityIndex.from_entities(project, identities)

    return BulkLinkResolutionSnapshot(
        current_project_id=current_project_id,
        projects=project_index,
        entity_indexes=entity_indexes,
        include_project_permalinks=app_config.permalinks_include_project,
        workspace_permalink=workspace_permalink,
    )


# --- Resolver service ---


@dataclass(frozen=True, slots=True)
class BulkLinkResolver:
    """Resolve strict relation targets from one bounded identity snapshot."""

    entity_repository: EntityRepository
    app_config: BasicMemoryConfig
    project_repository: ProjectRepository = field(default_factory=ProjectRepository)

    async def resolve_relation_targets(
        self,
        requests: Sequence[RelationTargetRequest],
        *,
        session: AsyncSession,
    ) -> dict[RelationTargetRequest, LinkTargetIdentity | None]:
        """Resolve unique relation targets, reading only the notes they can name."""
        return await self._resolve(requests, session=session, only_entities=None)

    async def resolve_relation_targets_among(
        self,
        requests: Sequence[RelationTargetRequest],
        entities: Sequence[LinkTargetIdentity],
        *,
        session: AsyncSession,
    ) -> dict[RelationTargetRequest, LinkTargetIdentity | None]:
        """Resolve targets as if ``entities`` were the project's only notes.

        More notes can only add title ties and slug collisions, never remove them.
        So a link that the full project resolves to one of these notes also
        resolves among these notes alone. A link that matches none of them here
        was not made resolvable by them.
        """
        return await self._resolve(requests, session=session, only_entities=entities)

    async def _resolve(
        self,
        requests: Sequence[RelationTargetRequest],
        *,
        session: AsyncSession,
        only_entities: Sequence[LinkTargetIdentity] | None,
    ) -> dict[RelationTargetRequest, LinkTargetIdentity | None]:
        unique_requests = tuple(dict.fromkeys(requests))
        targets = tuple(
            RelationTargetReference.from_request(request) for request in unique_requests
        )
        if not targets:
            return {}

        snapshot = await load_bulk_link_resolution_snapshot(
            targets,
            entity_repository=self.entity_repository,
            project_repository=self.project_repository,
            app_config=self.app_config,
            session=session,
            only_entities=only_entities,
        )
        return {
            request: snapshot.resolve(target)
            for request, target in zip(unique_requests, targets, strict=True)
        }
