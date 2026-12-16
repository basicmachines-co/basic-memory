"""How the wiki projector marks the files it owns.

The projector writes these values into the frontmatter of its index.md and log.md.
They live here so the repository layer can recognise those files without importing
the indexing workflow that writes them.
"""

from __future__ import annotations

WIKI_PROFILE = "wiki/1"
WIKI_PROJECTOR_NAME = "Basic Memory Wiki Projector"
RESERVED_WIKI_FILENAMES = frozenset({"index.md", "log.md"})
