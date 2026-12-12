SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
 id TEXT PRIMARY KEY, repo TEXT NOT NULL, original TEXT NOT NULL, revision TEXT NOT NULL,
 plan TEXT NOT NULL, config TEXT NOT NULL, status TEXT NOT NULL,
 created REAL NOT NULL, deadline REAL NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
 published INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
 run_id TEXT NOT NULL REFERENCES runs(id), id TEXT NOT NULL, spec TEXT NOT NULL,
 status TEXT NOT NULL, revision TEXT, PRIMARY KEY(run_id, id)
);
CREATE TABLE IF NOT EXISTS actors (
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
 state TEXT NOT NULL, worktree TEXT NOT NULL, context_budget INTEGER NOT NULL,
 created REAL NOT NULL, updated REAL NOT NULL,
 UNIQUE(run_id, task_id, ordinal), FOREIGN KEY(run_id, task_id) REFERENCES tasks(run_id, id)
);
CREATE TABLE IF NOT EXISTS actor_messages (
 id INTEGER PRIMARY KEY, actor_id TEXT NOT NULL REFERENCES actors(id), payload TEXT NOT NULL,
 ack REAL, UNIQUE(actor_id, payload)
);
CREATE TABLE IF NOT EXISTS attempts (
 actor_id TEXT PRIMARY KEY REFERENCES actors(id), revision TEXT NOT NULL,
 candidate_hash TEXT, category TEXT, evidence TEXT, quarantine TEXT
);
CREATE TABLE IF NOT EXISTS verification_results (
 id INTEGER PRIMARY KEY, actor_id TEXT NOT NULL REFERENCES actors(id),
 phase TEXT NOT NULL, check_name TEXT NOT NULL, outcome TEXT NOT NULL,
 duration REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS failure_signatures (
 signature TEXT PRIMARY KEY, category TEXT NOT NULL, evidence TEXT NOT NULL,
 occurrences INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS vaccines (
 id TEXT PRIMARY KEY, repo TEXT NOT NULL, path TEXT NOT NULL, blob TEXT NOT NULL,
 signature TEXT NOT NULL REFERENCES failure_signatures(signature),
 constraint_text TEXT NOT NULL, evidence TEXT NOT NULL, confidence REAL NOT NULL,
 occurrences INTEGER NOT NULL, status TEXT NOT NULL, expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS vaccines_scope ON vaccines(repo, path, status, expires);
CREATE TABLE IF NOT EXISTS artifacts (
 run_id TEXT NOT NULL, task_id TEXT NOT NULL, revision TEXT NOT NULL,
 parent TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
 PRIMARY KEY(run_id, task_id), FOREIGN KEY(run_id, task_id) REFERENCES tasks(run_id, id)
);
CREATE TABLE IF NOT EXISTS token_usage (
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
 call_key TEXT NOT NULL, phase TEXT NOT NULL, reserved INTEGER NOT NULL,
 input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER,
 estimated INTEGER, UNIQUE(run_id, call_key)
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), at REAL NOT NULL,
 kind TEXT NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
CREATE TABLE IF NOT EXISTS repository_revisions (
 run_id TEXT NOT NULL REFERENCES runs(id), revision TEXT NOT NULL, parent TEXT,
 PRIMARY KEY(run_id, revision)
);
CREATE TABLE IF NOT EXISTS merge_transactions (
 run_id TEXT PRIMARY KEY REFERENCES runs(id), expected TEXT NOT NULL,
 candidate TEXT NOT NULL, status TEXT NOT NULL
);
"""
