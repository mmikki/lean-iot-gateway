-- Needs PostgreSQL 18: src/store.rs uses RETURNING old.*.

-- What the devices sent.
CREATE TABLE IF NOT EXISTS message (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id   text        NOT NULL,
    topic       text        NOT NULL,
    payload     bytea       NOT NULL,
    received_at timestamptz NOT NULL,
    -- For consumers that read on from where they were (the back end). IDs
    -- alone won't do: a lower ID can be committed after a higher one was read.
    txid        xid8        NOT NULL DEFAULT pg_current_xact_id()
);
CREATE INDEX IF NOT EXISTS message_order ON message (txid, id);
CREATE INDEX IF NOT EXISTS message_client ON message (client_id, id DESC);

-- The directory: which gateway node holds which device's connection. It is
-- the only state the nodes share, and takes the place of a broker's
-- subscription tree. One row for a connected device, none for others.
CREATE TABLE IF NOT EXISTS node (
    node_id uuid PRIMARY KEY,
    url     text        NOT NULL,
    seen_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS session (
    client_id    text PRIMARY KEY,
    node_id      uuid        NOT NULL REFERENCES node ON DELETE CASCADE,
    epoch        uuid        NOT NULL,          -- this one connection, never reused
    connected_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS session_node ON session (node_id);

-- Devices that may use all their topics. The others may only register, and take
-- configuration, maintenance and firmware (src/limits.rs).
CREATE TABLE IF NOT EXISTS released (
    client_id text PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now()
);

-- Devices shut out. Their certificates stay valid, so they can be let in again.
CREATE TABLE IF NOT EXISTS blocked (
    client_id text PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now()
);
