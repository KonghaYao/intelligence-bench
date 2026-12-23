CREATE TABLE orders (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    amount REAL NOT NULL
);
CREATE INDEX idx_orders_user ON orders(user_id);
INSERT INTO orders (id, user_id, amount) VALUES (100, 10, 100.25);
INSERT INTO orders (id, user_id, amount) VALUES (101, 11, 25.25);