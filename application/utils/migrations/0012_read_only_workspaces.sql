-- 0012 - read-only workspaces: the prospects' demo account (demo_showroom.py) shows a full console
-- with made-up data, and every change to it is refused (app.py's read_only_workspace_middleware).
ALTER TABLE clients ADD COLUMN IF NOT EXISTS read_only BOOLEAN NOT NULL DEFAULT false;
