-- A second full-text column for the chunk table, filled by our code at ingest with identifiers split into words
-- (restorePvc -> restorepvc restore pvc), so keyword search for "restore pvc" finds it. See weave/rag/identifiers.py.
-- LlamaIndex creates the chunk table itself (not a migration) and its name is a setting, so the DDL lives in one
-- function: this migration applies it to the default table when that exists, and VectorTable.setup() calls it for
-- the table it creates or finds. Rows get their text from the ingestor, or from `python -m weave rag-backfill-identifiers`.
CREATE FUNCTION knowledge.ensure_identifier_tsv(tbl regclass) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    index_name text;
BEGIN
    SELECT relname || '_identifier_tsv_idx' INTO index_name FROM pg_class WHERE oid = tbl;
    EXECUTE 'ALTER TABLE ' || tbl::text || ' ADD COLUMN IF NOT EXISTS identifier_tsv tsvector';
    EXECUTE 'CREATE INDEX IF NOT EXISTS ' || quote_ident(index_name) || ' ON ' || tbl::text
            || ' USING gin (identifier_tsv)';
END
$$;

SELECT knowledge.ensure_identifier_tsv(to_regclass('knowledge.data_code_chunks'))
WHERE to_regclass('knowledge.data_code_chunks') IS NOT NULL;
