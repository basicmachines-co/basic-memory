"""Which observation categories are proposals rather than assertions.

A note holds observations as bullets with a free-form category the user chose, such as
``- [decision] ...`` or ``- [idea] ...``. Some categories name a proposal or an open
question instead of a settled fact, so an assistant that repeats one as a decision
misreports the user's memory.

The server instructions and the ``bm_search`` and ``bm_context`` tool descriptions all
carry this guidance, and all three build their text from the list below so they cannot
drift apart: MCP clients that hide server instructions still show tool descriptions.

This module imports nothing from Basic Memory, because both ``server.py`` and the tools
import it.
"""

# Categories that state a proposal, an open question or a working assumption. `lesson`
# is not here: a lesson states what the user learned, so it is an assertion.
NON_ASSERTION_CATEGORIES: tuple[str, ...] = (
    "idea",
    "hypothesis",
    "question",
    "assumption",
    "open-loop",
)

NON_ASSERTION_CATEGORY_LIST = (
    ", ".join(NON_ASSERTION_CATEGORIES[:-1]) + " and " + NON_ASSERTION_CATEGORIES[-1]
)

NON_ASSERTION_GUIDANCE = (
    "An observation's category says what kind of claim it is. Present "
    f"{NON_ASSERTION_CATEGORY_LIST} observations as ideas or open questions, "
    "not as facts or decisions."
)

NON_ASSERTION_SEARCH_CLAUSE = (
    f"Observation hits carry a `category`; treat {NON_ASSERTION_CATEGORY_LIST} "
    "observations as unconfirmed, not as facts."
)

NON_ASSERTION_CONTEXT_CLAUSE = (
    "Text output prints each observation as `- [<category>] ...`; treat "
    f"{NON_ASSERTION_CATEGORY_LIST} observations as unconfirmed, not as facts."
)
