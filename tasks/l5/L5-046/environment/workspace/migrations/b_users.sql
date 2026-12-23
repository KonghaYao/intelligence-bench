CREATE TABLE users (
    id INTEGER NOT NULL PRIMARY KEY,
    team_id INTEGER NOT NULL,
    username TEXT NOT NULL UNIQUE
);
CREATE INDEX idx_users_team ON users(team_id);
INSERT INTO users (id, team_id, username) VALUES (10, 1, 'u10');
INSERT INTO users (id, team_id, username) VALUES (11, 1, 'u11');