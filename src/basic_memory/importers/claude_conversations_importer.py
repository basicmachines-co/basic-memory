"""Claude conversations import service for Basic Memory."""

import logging
from datetime import datetime
from typing import override, Any, Dict, List, Optional

from basic_memory.markdown.schemas import EntityFrontmatter, EntityMarkdown
from basic_memory.importers.base import Importer
from basic_memory.schemas.importer import ChatImportResult
from basic_memory.importers.utils import claim_import_path, clean_filename, format_timestamp

logger = logging.getLogger(__name__)


class ClaudeConversationsImporter(Importer[ChatImportResult]):
    """Service for importing Claude conversations."""

    @override
    def handle_error(  # pragma: no cover
        self, message: str, error: Optional[Exception] = None
    ) -> ChatImportResult:
        """Return a failed ChatImportResult with an error message."""
        error_msg = f"{message}: {error}" if error else message
        return ChatImportResult(
            import_count={},
            success=False,
            error_message=error_msg,
            conversations=0,
            messages=0,
        )

    @override
    async def import_data(
        self, source_data, destination_folder: str, **kwargs: Any
    ) -> ChatImportResult:
        """Import conversations from Claude JSON export.

        Args:
            source_data: Path to the Claude conversations.json file.
            destination_folder: Destination folder within the project.
            **kwargs: Additional keyword arguments.

        Returns:
            ChatImportResult containing statistics and status of the import.
        """
        try:
            # Ensure the destination folder exists
            await self.ensure_folder_exists(destination_folder)

            conversations = self.write_order(source_data)

            # Process each conversation
            messages_imported = 0
            chats_imported = 0
            file_paths: list[str] = []
            claimed_paths: dict[str, str] = {}

            for chat in conversations:
                # Get name, providing default for unnamed conversations
                chat_name = chat.get("name") or f"Conversation {chat['uuid']}"
                date_prefix = datetime.fromisoformat(
                    chat["created_at"].replace("Z", "+00:00")
                ).strftime("%Y%m%d")
                clean_title = clean_filename(self.path_name(chat, chat_name))
                relative_path = (
                    f"{destination_folder}/{date_prefix}-{clean_title}"
                    if destination_folder
                    else f"{date_prefix}-{clean_title}"
                )
                relative_path = claim_import_path(relative_path, chat["uuid"], claimed_paths)
                permalink, file_path = self.build_import_paths(relative_path)

                # Convert to entity
                entity = self._format_chat_content(
                    name=chat_name,
                    messages=chat["chat_messages"],
                    created_at=chat["created_at"],
                    modified_at=chat["updated_at"],
                    permalink=permalink,
                )

                # Write file using relative path - FileService handles base_path
                await self.write_entity(entity, file_path)
                file_paths.append(file_path)

                chats_imported += 1
                messages_imported += len(chat["chat_messages"])

            return ChatImportResult(
                import_count={"conversations": chats_imported, "messages": messages_imported},
                success=True,
                conversations=chats_imported,
                messages=messages_imported,
                file_paths=file_paths,
            )

        except Exception as e:  # pragma: no cover
            logger.exception("Failed to import Claude conversations")
            return self.handle_error("Failed to import Claude conversations", e)

    def write_order(self, chats: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Return the conversations in the order their notes are written."""
        # Claim paths in creation order so the earliest conversation keeps the
        # plain date-and-title path whatever order the export lists them in.
        return sorted(
            chats,
            key=lambda chat: (
                datetime.fromisoformat(chat["created_at"].replace("Z", "+00:00")),
                chat["uuid"],
            ),
        )

    def path_name(self, chat: Dict[str, Any], chat_name: str) -> str:
        """Return the part of the note's path that follows the date."""
        return chat_name

    def _format_chat_content(
        self,
        name: str,
        messages: List[Dict[str, Any]],
        created_at: str,
        modified_at: str,
        permalink: str,
    ) -> EntityMarkdown:
        """Convert chat messages to Basic Memory entity format.

        Args:
            name: Chat name.
            messages: List of chat messages.
            created_at: Creation timestamp.
            modified_at: Modification timestamp.
            permalink: Permalink assigned to the conversation entity.

        Returns:
            EntityMarkdown instance representing the conversation.
        """
        # Format content
        content = self._format_chat_markdown(
            name=name,
            messages=messages,
            created_at=created_at,
            modified_at=modified_at,
            permalink=permalink,
        )

        # Create entity
        entity = EntityMarkdown(
            frontmatter=EntityFrontmatter(
                metadata={
                    "type": "conversation",
                    "title": name,
                    "created": created_at,
                    "modified": modified_at,
                    "permalink": permalink,
                }
            ),
            content=content,
        )

        return entity

    def _format_chat_markdown(
        self,
        name: str,
        messages: List[Dict[str, Any]],
        created_at: str,
        modified_at: str,
        permalink: str,
    ) -> str:
        """Format chat as clean markdown.

        Args:
            name: Chat name.
            messages: List of chat messages.
            created_at: Creation timestamp.
            modified_at: Modification timestamp.
            permalink: Permalink for the entity.

        Returns:
            Formatted markdown content.
        """
        # Start with frontmatter and title
        lines = [
            f"# {name}\n",
        ]

        # Add messages
        for msg in messages:
            # Format timestamp
            ts = format_timestamp(msg["created_at"])

            # Add message header
            lines.append(f"### {msg['sender'].title()} ({ts})")

            # Handle message content
            # Trigger: Claude exports can carry non-text content blocks (thinking,
            #          tool_use) alongside a populated top-level `text`, or set
            #          `text` to null with an empty or absent `content` list.
            # Why: unconditionally replacing `text` with joined `content` erases
            #      replies when no block has text, and appending None crashes join.
            # Outcome: prefer extracted text blocks when non-empty; otherwise fall
            #          back to `text` or an empty string.
            fallback_text = msg.get("text")
            content = fallback_text if isinstance(fallback_text, str) else ""
            raw_blocks = msg.get("content")
            if isinstance(raw_blocks, list):
                block_texts = [
                    str(block["text"])
                    for block in raw_blocks
                    if isinstance(block, dict) and block.get("text") is not None
                ]
                joined_blocks = " ".join(block_texts)
                if joined_blocks.strip():
                    content = joined_blocks
            lines.append(content)

            # Handle attachments
            attachments = msg.get("attachments")
            if isinstance(attachments, list):
                for attachment in attachments:
                    if not isinstance(attachment, dict):
                        continue
                    file_name = attachment.get("file_name")
                    if file_name:
                        lines.append(f"\n**Attachment: {file_name}**")
                        extracted_content = attachment.get("extracted_content")
                        if extracted_content is not None:
                            lines.append("```")
                            lines.append(str(extracted_content))
                            lines.append("```")

            # Add spacing between messages
            lines.append("")

        return "\n".join(lines)
