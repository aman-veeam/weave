-- Vectors keyed by the exact text that was embedded and the model that embedded it. The same text on another
-- branch, or an unchanged chunk in a changed file, is never embedded twice.
CREATE TABLE knowledge.embedding_cache (
    content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    model_id     text NOT NULL CHECK (length(model_id) BETWEEN 1 AND 200),
    embedding    real[] NOT NULL CHECK (cardinality(embedding) BETWEEN 1 AND 4000),
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (content_hash, model_id)
);
