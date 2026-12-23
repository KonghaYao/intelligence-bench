CREATE TABLE schemaguard_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT INTO schemaguard_meta(key, value) VALUES ('tool_schema_version', '1');

CREATE TABLE schemaguard_applied (
    version TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    checksum TEXT NOT NULL,
    sql_text TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

INSERT INTO schemaguard_applied(
    version, filename, checksum, sql_text, applied_at
) VALUES (
    '0000',
    '0000_baseline.sql',
    'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
    '',
    '2024-01-01T00:00:00Z'
);
