"""Limit reranker work and prioritize interactive embeddings over indexing."""

from concurrent.futures import Future
from threading import BoundedSemaphore, Condition, Thread
from time import sleep
from typing import Callable

from docs_gateway.adapters.semantic_config import SemanticUnavailableError

Scores = list[tuple[int, float]] | None


class RerankBudget:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._slot = BoundedSemaphore(1)

    def run(self, rerank: Callable[[str, list[str]], Scores], query: str, texts: list[str]) -> Scores:
        # Never queue another expensive CPU batch behind a slow or abandoned request.
        if not self._slot.acquire(blocking=False):
            raise TimeoutError("Reranker busy")
        future: Future[Scores] = Future()

        def invoke() -> None:
            try:
                scores = rerank(query, texts)
            except Exception as exc:
                future.set_exception(exc)
            else:
                future.set_result(scores)
            finally:
                self._slot.release()

        try:
            Thread(target=invoke, name="semantic-rerank", daemon=True).start()
        except RuntimeError as exc:
            self._slot.release()
            raise TimeoutError("Reranker busy") from exc
        return future.result(timeout=self.seconds)


class TransientEmbedError(SemanticUnavailableError):
    """A read-only embed request may be retried once after a transport failure."""


class EmbeddingBudget:
    """The single index worker yields between chunks, never blocking a query."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._queries = 0

    def wait_for_queries(self) -> None:
        with self._condition:
            self._condition.wait_for(lambda: self._queries == 0)

    def query(self, embed: Callable[..., list[list[float]]], text: str) -> list[float]:
        with self._condition:
            self._queries += 1
        try:
            try:
                return embed([text], timeout=15.0)[0]
            except TransientEmbedError:
                sleep(0.1)
                return embed([text], timeout=6.0)[0]
        finally:
            with self._condition:
                self._queries -= 1
                if not self._queries:
                    self._condition.notify_all()
