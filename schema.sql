-- Needs PostgreSQL 18: src/store.rs uses RETURNING old.*.
-- Run by `lean-iot-gateway create-tables`, as the tables' owner. The gateway and the services use other users,
-- each in one of the roles at the end. docs/security.md says why.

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

-- Who released, held, shut out or let in which device. The caller is a service: it knows which person asked.
CREATE TABLE IF NOT EXISTS decision (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    caller    text        NOT NULL,
    what      text        NOT NULL,
    client_id text        NOT NULL
);
CREATE INDEX IF NOT EXISTS decision_client ON decision (client_id, id DESC);

-- The administrator makes the users, with their passwords, and puts each in one of these:
--     CREATE ROLE node1 LOGIN PASSWORD '...' IN ROLE lean_gateway;
DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['lean_gateway', 'lean_backend', 'lean_auditor'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN EXECUTE format('CREATE ROLE %I NOLOGIN', r); END IF;
    END LOOP;
END $$;
GRANT SELECT, INSERT ON message TO lean_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON node, session TO lean_gateway;
GRANT SELECT, INSERT, DELETE ON released, blocked TO lean_gateway;
GRANT INSERT ON decision TO lean_gateway;                       -- it can add to the record, not change or read it
GRANT SELECT ON message, released, blocked TO lean_backend;     -- to change something, it asks the gateway
GRANT SELECT ON decision TO lean_auditor;
