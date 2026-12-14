-- 0021 - which model made a product's embedding. Vectors of two models can't be compared: the
-- nearest neighbours stay within one model, and embedding_refresh.py recomputes the others.
-- Null: made before this column, by sentence-transformers/all-MiniLM-L12-v2.
ALTER TABLE IF EXISTS products ADD COLUMN IF NOT EXISTS embedding_model VARCHAR;
