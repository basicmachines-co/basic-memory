"""Token-measured chunk budget for embedding models with a short input window."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable, TYPE_CHECKING

if TYPE_CHECKING:
    from tokenizers import Tokenizer  # pragma: no cover


@dataclass(frozen=True, slots=True)
class TokenBudget:
    """The text one embedding call can read, measured by the model's own tokenizer.

    ``tokenizer`` is the runtime's own truncating instance, so it is only read here.
    ``document_prefix`` is the literal text the provider puts in front of each chunk,
    which spends the same tokens.
    """

    tokenizer: Tokenizer
    max_tokens: int
    document_prefix: str = ""

    def fits(self, text: str) -> bool:
        """Return whether the model reads all of this text, special tokens included."""
        return self._count_tokens(text) <= self._text_tokens

    def windows(self, text: str) -> list[str]:
        """Cut one unbroken line into overlapping windows that each fit the model.

        Windows start and end at a space when there is one near the cut, so words stay
        whole. Text without spaces (Chinese, Japanese, Thai) is cut between tokens instead.
        """
        capacity = self._text_tokens - self._count_tokens("")
        overlap = capacity // 8
        if overlap <= 0:
            raise ValueError(
                f"The document prefix leaves {capacity} of the embedding model's "
                f"{self.max_tokens} input tokens for the text. "
                "Shorten semantic_embedding_document_prefix."
            )

        windows: list[str] = []
        rest = text.strip()
        while not self.fits(rest):
            offsets = self.tokenizer.encode(rest, add_special_tokens=False).offsets[:capacity]
            # Constraint: one character can normalize to several tokens (㍿ becomes four), so
            # a slice that ends with one can hold more tokens than were counted.
            while len(offsets) > 1 and not self.fits(rest[: offsets[-1][1]]):
                offsets.pop()

            end = offsets[-1][1]
            middle = max(1, offsets[len(offsets) // 2][0])
            space = rest.rfind(" ", middle, end)
            if space != -1:
                end = space
                while len(offsets) > 1 and offsets[-1][0] >= end:
                    offsets.pop()
            windows.append(rest[:end].rstrip())
            resume = offsets[-overlap][0] if len(offsets) > overlap else end
            word_start = rest.rfind(" ", middle, resume) + 1
            rest = rest[word_start or max(1, resume) :].lstrip()
        return [window for window in (*windows, rest) if window]

    @property
    def _text_tokens(self) -> int:
        return self.max_tokens - self.tokenizer.num_special_tokens_to_add(False)

    def _count_tokens(self, text: str) -> int:
        # Truncation still applies at max_tokens here, but the special tokens left out make
        # that more than _text_tokens, so a text the runtime would cut never counts as fitting.
        encoding = self.tokenizer.encode(f"{self.document_prefix}{text}", add_special_tokens=False)
        return len(encoding.ids)


@runtime_checkable
class TokenBudgetProvider(Protocol):
    """Optional capability for providers whose model can truncate a default-size chunk."""

    async def chunk_token_budget(self) -> TokenBudget | None:
        """Return the model's budget, or None when default-size chunks need no check."""
        ...


def token_budget_from_truncating(tokenizer: Tokenizer) -> TokenBudget:
    """Build a budget from the tokenizer an embedding runtime truncates its inputs with."""
    truncation = tokenizer.truncation
    if truncation is None:
        raise ValueError("The embedding tokenizer does not declare an input limit.")
    if tokenizer.num_special_tokens_to_add(False) == 0:
        raise ValueError("The embedding tokenizer adds no special tokens to measure against.")
    return TokenBudget(tokenizer=tokenizer, max_tokens=truncation["max_length"])
