ALTER TABLE objects ADD COLUMN last_accessed_at REAL;
UPDATE objects SET last_accessed_at = created_at WHERE last_accessed_at IS NULL;

CREATE TABLE completions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL UNIQUE,
    epoch INTEGER NOT NULL,
    result_hash TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE INDEX idx_completions_task ON completions(task_id);

CREATE TABLE staged_objects (
    task_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    object_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, epoch, object_hash),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE INDEX idx_staged_hash ON staged_objects(object_hash);

UPDATE schema_meta SET version = 2 WHERE id = 1;
