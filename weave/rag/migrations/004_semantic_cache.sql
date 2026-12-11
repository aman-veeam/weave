-- Gateway semantic cache: the reply of a past single-shot model call (Spec Analyst, Broadcast judge), found again by
-- the exact prompt hash or by the nearest embedding of the prompt. An entry only answers a call with the same agent,
-- routed model and system prompt (system_sha), so a changed prompt or model never reuses an old reply.
-- prompt is the already-redacted user message: the gateway re-checks that numbers and identifiers match before it
-- trusts a near hit. source_trace is the control-plane trace of the call that produced the reply.
CREATE TABLE knowledge.semantic_cache (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    system_sha   text NOT NULL CHECK (system_sha ~ '^[0-9a-f]{64}$'),
    agent        text NOT NULL CHECK (length(agent) BETWEEN 1 AND 100),
    model        text NOT NULL CHECK (length(model) BETWEEN 1 AND 200),
    prompt_sha   text NOT NULL CHECK (prompt_sha ~ '^[0-9a-f]{64}$'),
    prompt       text NOT NULL,
    embedding    halfvec(1024) NOT NULL,
    completion   text NOT NULL,
    source_trace text NOT NULL,
    created      timestamptz NOT NULL DEFAULT now(),
    hits         integer NOT NULL DEFAULT 0,
    last_hit     timestamptz,
    UNIQUE (system_sha, agent, model, prompt_sha)
);
-- Cosine operator class, like the code-chunk table: the lookup orders by cosine distance (<=>).
CREATE INDEX semantic_cache_embedding_idx ON knowledge.semantic_cache
    USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64);
CREATE INDEX semantic_cache_created_idx ON knowledge.semantic_cache (created);
