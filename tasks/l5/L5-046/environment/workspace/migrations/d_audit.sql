CREATE TABLE audit (
    id INTEGER NOT NULL PRIMARY KEY,
    event TEXT NOT NULL,
    payload BLOB
);
CREATE INDEX idx_audit_event ON audit(event);
INSERT INTO audit (id, event, payload) VALUES (1, 'created', X'010203');