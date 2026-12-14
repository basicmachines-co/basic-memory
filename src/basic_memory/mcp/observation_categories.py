"""Shared guidance for clients that expose only individual tool descriptions."""

NON_ASSERTION_CATEGORY_LIST = "idea, hypothesis, question, assumption and open-loop"

NON_ASSERTION_GUIDANCE = (
    f"Present {NON_ASSERTION_CATEGORY_LIST} observations as ideas or open questions, "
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
