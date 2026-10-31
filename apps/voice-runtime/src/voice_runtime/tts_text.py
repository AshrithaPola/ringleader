"""Start speaking at the first clause of a reply instead of waiting for the whole first sentence.

"Yes, we accept Aetna, along with ..." starts synthesizing at "Yes," rather than after the full
sentence. The rest of the reply is still sent sentence by sentence, which keeps prosody natural.
"""

from collections.abc import AsyncIterator

from pipecat.utils.text.base_text_aggregator import Aggregation, TextType
from pipecat.utils.text.simple_text_aggregator import SimpleTextAggregator, _LookaheadState

CLAUSE_MARKS = ",;—"  # not ":" — it splits "8:00"; a comma needs a space after it ("1,000")


class ClauseFirstTextAggregator(SimpleTextAggregator):
    def __init__(self) -> None:
        super().__init__()  # type: ignore[no-untyped-call]  # sentence mode is the default
        self._first_clause_pending = True
        self._clause_mark_seen = False

    async def aggregate(self, text: str) -> AsyncIterator[Aggregation]:
        for char in text:
            if self._first_clause_pending and self._clause_mark_seen:
                self._clause_mark_seen = False
                if char.isspace() and self._lookahead_state is _LookaheadState.IDLE:
                    clause, self._text = self._text.strip(), char
                    self._first_clause_pending = False
                    yield Aggregation(text=clause, type=TextType.SENTENCE)
                    continue
            self._text += char
            if self._first_clause_pending and char in CLAUSE_MARKS:
                self._clause_mark_seen = True
            if (result := await self._check_sentence_with_lookahead(char)) is not None:
                self._first_clause_pending = False
                yield result

    def _new_reply(self) -> None:
        self._first_clause_pending = True
        self._clause_mark_seen = False

    async def flush(self) -> Aggregation | None:
        self._new_reply()  # flush marks the end of a reply
        return await super().flush()

    async def handle_interruption(self) -> None:
        self._new_reply()
        await super().handle_interruption()  # type: ignore[no-untyped-call]

    async def reset(self) -> None:
        self._new_reply()
        await super().reset()  # type: ignore[no-untyped-call]
