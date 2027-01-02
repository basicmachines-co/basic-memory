"""Shared capability for dropping deleted note text retained by the search index."""

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.config import BasicMemoryConfig
from basic_memory.repository.sqlite_search_repository import purge_deleted_search_text


class DeletedTextPurger(Protocol):
    """Search capability that merges deleted text out of the full-text index (#2405).

    One call covers a whole delete batch: the SQLite implementation merges all
    FTS5 segments, so callers invoke it once after a batch of deletions rather
    than once per entity. Implementations no-op unless the secure-delete switch
    is on, so runtimes can call unconditionally.
    """

    async def purge_deleted_text(self) -> None: ...


@dataclass(frozen=True, slots=True)
class SQLiteDeletedTextPurger:
    """Purge deleted text through the config flag and any SQLite session factory."""

    session_maker: async_sessionmaker[AsyncSession]
    app_config: BasicMemoryConfig

    async def purge_deleted_text(self) -> None:
        await purge_deleted_search_text(
            self.session_maker,
            secure_delete_enabled=self.app_config.sqlite_secure_delete,
        )
