"""The distributed Basic Memory skills, served over MCP.

Each skill the wheel ships under ``basic_memory/data/skills`` is readable as
``skill://<name>/SKILL.md`` (plus its supporting files), so any client that reads
MCP resources can load it without installing anything. Clients that negotiate the
Skills extension (SEP-2640, ``io.modelcontextprotocol/skills``) can also call
``skills/list`` for each skill's description and a digest manifest of its files.

The skill set is the release set: pyproject's force-include list decides what lands
in ``basic_memory/data/skills``, and tests/test_skills_dist.py pins it.
"""

from fastmcp.skills.provider import SkillsDirectoryProvider

from basic_memory.distributed_skills import distributed_skills_root
from basic_memory.mcp.server import mcp

# The provider validates every SKILL.md at construction, so a malformed skill fails
# the server at import, and it registers the Skills extension (skills/list) itself.
skills_provider = SkillsDirectoryProvider(distributed_skills_root())
mcp.add_provider(skills_provider)
