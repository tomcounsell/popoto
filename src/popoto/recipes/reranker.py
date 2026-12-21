"""Second-stage rerankers for :class:`~popoto.recipes.context_assembler.ContextAssembler`.

A reranker is any ``callable(query: str, texts: list[str]) -> sequence of
float``. First-stage retrieval (BM25, vectors, graph, fused by RRF) is cheap
and recall-oriented; a cross-encoder reads the query and each candidate
together and orders them by relevance, so a record that matches the question's
meaning but not its words can enter a fixed context budget.

``CrossEncoderReranker`` runs a sentence-transformers cross-encoder locally
(no API call). ``sentence-transformers`` is not a dependency of popoto; install
it to use this class.
"""

from __future__ import annotations

from typing import Any, List, Sequence

DEFAULT_CROSS_ENCODER = "cross-encoder/ms-marco-MiniLM-L-6-v2"
"""MS MARCO MiniLM cross-encoder (~90 MB, CPU-friendly)."""


class CrossEncoderReranker:
    """Score ``(query, text)`` pairs with a local cross-encoder.

    Args:
        model_name: A sentence-transformers ``CrossEncoder`` model id.
        batch_size: Pairs scored per forward pass.

    Raises:
        ImportError: If ``sentence-transformers`` is not installed.
    """

    def __init__(self, model_name: str = DEFAULT_CROSS_ENCODER, batch_size: int = 32):
        try:
            from sentence_transformers import CrossEncoder
        except ImportError as exc:
            raise ImportError(
                "CrossEncoderReranker needs sentence-transformers: "
                "pip install sentence-transformers"
            ) from exc
        self.model_name = model_name
        self.batch_size = batch_size
        self._model: Any = CrossEncoder(model_name)

    def __call__(self, query: str, texts: Sequence[str]) -> List[float]:
        if not texts:
            return []
        scores = self._model.predict(
            [(query, t) for t in texts], batch_size=self.batch_size
        )
        return [float(x) for x in scores]
