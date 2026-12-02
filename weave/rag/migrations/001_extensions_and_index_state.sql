-- Extensions for vectors (pgvector) and fuzzy symbol lookup (pg_trgm), and the table that records which commit
-- of which repo/branch is searchable, embedded with which model.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE knowledge.index_state (
    repo        text NOT NULL CHECK (length(repo) BETWEEN 1 AND 200),
    branch      text NOT NULL CHECK (length(branch) BETWEEN 1 AND 200),
    indexed_sha text NOT NULL CHECK (indexed_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
    model_id    text NOT NULL CHECK (length(model_id) BETWEEN 1 AND 200),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, branch)
);
