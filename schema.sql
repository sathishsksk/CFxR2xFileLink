-- Run once to initialise the D1 database:
-- wrangler d1 execute filebot-db --file=schema.sql

CREATE TABLE IF NOT EXISTS files (
  token       TEXT PRIMARY KEY,
  file_name   TEXT NOT NULL,
  file_size   INTEGER DEFAULT 0,
  mime_type   TEXT DEFAULT 'application/octet-stream',
  r2_key      TEXT NOT NULL,
  uploaded_at TEXT DEFAULT (datetime('now'))
);
