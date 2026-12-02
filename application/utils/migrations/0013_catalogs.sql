-- 0013 - a catalog's name as people read it ("Chaussures de running"), next to its identifier
-- (product_type, "running": in the API calls, never renamed), and the catalogs created in the
-- console before anything was put in them. A catalog still exists as soon as items land in a
-- product_type: this table only adds a name, or an empty catalog waiting for its connector.
CREATE TABLE IF NOT EXISTS catalogs (
    client_id INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    name VARCHAR(64) NOT NULL,
    label VARCHAR(120),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, name)
);
