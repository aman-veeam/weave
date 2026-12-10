"""The real pinned Qwen models (loaded once per module; needs `python -m weave rag-fetch-models` first)."""
import math

import pytest

from weave.rag.embeddings import (
    OFFICIAL_TASK,
    load_qwen_embedder,
    query_prompt,
    saved_query_prompt,
)
from weave.rag.models import EMBEDDER, RERANKER
from weave.rag.reranker import CODE_INSTRUCTION, QwenReranker, sigmoid

pytestmark = pytest.mark.models

QUESTION = "Where is the OIDC discovery document built?"
RELEVANT = 'def discovery_document() -> dict:\n    return {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/.well-known/jwks.json"}'
IRRELEVANT = 'resource "aws_vpc" "this" {\n  cidr_block = "10.0.0.0/16"\n}'


@pytest.fixture(scope="module")
def embedder():
    if not EMBEDDER.is_downloaded():
        pytest.fail("Embedding model missing: run `python -m weave rag-fetch-models`", pytrace=False)
    return load_qwen_embedder()


@pytest.fixture(scope="module")
def reranker():
    if not RERANKER.is_downloaded():
        pytest.fail("Re-ranking model missing: run `python -m weave rag-fetch-models`", pytrace=False)
    return QwenReranker()


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_our_query_prompt_is_applied(embedder):
    assert embedder.embed_model._model.prompts["query"] == query_prompt(OFFICIAL_TASK)
    assert embedder.embed_model._model.prompts["text"] == ""  # documents get no instruction, per the model card


def test_plain_llamaindex_drops_the_models_query_prompt():
    # The trap Embedder avoids: HuggingFaceEmbedding without query_instruction leaves the query prompt empty,
    # although the model ships one.
    from llama_index.embeddings.huggingface import HuggingFaceEmbedding
    plain = HuggingFaceEmbedding(model_name=str(EMBEDDER.local_dir), device="cpu")
    assert plain._model.prompts["query"] == "" and saved_query_prompt() != ""


def test_models_saved_prompt_is_the_official_task():
    assert saved_query_prompt() == query_prompt(OFFICIAL_TASK)


def test_vectors_have_1024_normalised_dimensions(embedder):
    (v,) = embedder.embed_texts([RELEVANT])
    assert embedder.dim == 1024 and len(v) == 1024
    assert math.sqrt(sum(x * x for x in v)) == pytest.approx(1.0, abs=1e-3)
    assert embedder.model_id == EMBEDDER.model_id


def test_relevant_code_is_closer_than_irrelevant_code(embedder):
    q = embedder.embed_query(QUESTION)
    rel, irr = embedder.embed_texts([RELEVANT, IRRELEVANT])
    assert cosine(q, rel) > cosine(q, irr) + 0.2


def test_query_prompt_changes_the_query_vector(embedder):
    with_prompt = embedder.embed_query(QUESTION)
    without = embedder.embed_texts([QUESTION])[0]  # same text, no prompt
    assert cosine(with_prompt, without) < 0.999


def test_models_run_in_float32(embedder, reranker):
    import torch
    assert next(embedder.embed_model._model.parameters()).dtype == torch.float32
    assert next(reranker._model.model.parameters()).dtype == torch.float32


def test_reranker_scores_relevant_high_and_irrelevant_low(reranker):
    rel, irr = reranker.score(QUESTION, [RELEVANT, IRRELEVANT])
    assert rel > 0.5 > irr and 0.0 <= irr <= rel <= 1.0


def test_reranker_score_is_sigmoid_of_log_odds(reranker):
    raw = reranker.raw_scores(QUESTION, [RELEVANT, IRRELEVANT])
    assert reranker.score(QUESTION, [RELEVANT, IRRELEVANT]) == pytest.approx([sigmoid(x) for x in raw])


def test_reranker_instruction_reaches_the_model(reranker):
    custom = QwenReranker(instruction=CODE_INSTRUCTION)
    assert reranker.instruction is None and custom.instruction == CODE_INSTRUCTION
    assert reranker.raw_scores(QUESTION, [RELEVANT]) != custom.raw_scores(QUESTION, [RELEVANT])


def test_reranker_empty_input(reranker):
    assert reranker.score(QUESTION, []) == []


def test_reranker_rejects_unknown_dtype():
    with pytest.raises(ValueError):
        QwenReranker(dtype="int8")
