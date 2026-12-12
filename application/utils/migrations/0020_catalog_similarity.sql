-- 0020 - the characteristics that count in a catalog's similarity, chosen in the console
-- ({"aircraft": 1, "difficulty": 3}; null: none, only the texts are compared).
ALTER TABLE IF EXISTS catalogs ADD COLUMN IF NOT EXISTS similarity JSONB;
