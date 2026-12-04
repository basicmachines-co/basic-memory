"""Utility functions for import services."""

import re
from datetime import datetime
from typing import Any


def clean_filename(name: str | None) -> str:  # pragma: no cover
    """Clean a string to be used as a filename.

    Args:
        name: The string to clean (can be None).

    Returns:
        A cleaned string suitable for use as a filename.
    """
    # Handle None or empty input
    if not name:
        return "untitled"
    # Replace common punctuation and whitespace with underscores
    name = re.sub(r"[\s\-,.:/\\\[\]\(\)]+", "_", name)
    # Remove any non-alphanumeric or underscore characters
    name = re.sub(r"[^\w]+", "", name)
    # Ensure the name isn't too long
    if len(name) > 100:  # pragma: no cover
        name = name[:100]
    # Ensure the name isn't empty
    if not name:  # pragma: no cover
        name = "untitled"
    return name


def claim_import_path(relative_path: str, conversation_id: str, claimed: dict[str, str]) -> str:
    """Return a path for this conversation that no other conversation in the import uses.

    Import paths are built from the date and title, so two conversations with the
    same title on the same day resolve to one file, and the second write replaced
    the first (#2140). The first conversation keeps the plain path; a later,
    different conversation gets its id appended, then a counter if that path is
    taken too. The same conversation always maps back to its path, so
    re-importing it updates its file. Callers claim in creation order, so which
    conversation keeps the plain path does not depend on export order.

    Paths are compared case-insensitively: macOS and Windows filesystems treat
    "New Chat" and "new chat" as one file.

    Args:
        relative_path: The date-and-title path, without extension.
        conversation_id: A stable id for the conversation.
        claimed: Casefolded paths already used in this import, mapped to their
            conversation id.
    """
    suffixed_path = f"{relative_path}-{clean_filename(conversation_id)}"
    candidate = relative_path
    collisions = 0
    while claimed.setdefault(candidate.casefold(), conversation_id) != conversation_id:
        collisions += 1
        candidate = suffixed_path if collisions == 1 else f"{suffixed_path}-{collisions}"
    return candidate


def format_timestamp(timestamp: Any) -> str:  # pragma: no cover
    """Format a timestamp for use in a filename or title.

    Args:
        timestamp: A timestamp in various formats.

    Returns:
        A formatted string representation of the timestamp.
    """
    parsed_timestamp = timestamp
    if isinstance(timestamp, str):
        try:
            # Try ISO format
            parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            try:
                # Try unix timestamp as string
                parsed_timestamp = datetime.fromtimestamp(float(timestamp)).astimezone()
            except ValueError:
                # Return as is if we can't parse it
                return timestamp
    elif isinstance(timestamp, (int, float)):
        # Unix timestamp
        parsed_timestamp = datetime.fromtimestamp(timestamp).astimezone()

    if isinstance(parsed_timestamp, datetime):
        return parsed_timestamp.strftime("%Y-%m-%d %H:%M:%S")

    # Return as is if we can't format it
    return str(parsed_timestamp)  # pragma: no cover
