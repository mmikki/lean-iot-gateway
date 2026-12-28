-- Needs PostgreSQL 18: src/store.rs uses RETURNING old.*.
-- Run by `lean-iot-gateway create-tables`, as the tables' owner. The gateway and the services use other users,
-- each in one of the roles at the end. docs/security.md says why.

DO $$ BEGIN
    IF (SELECT relkind FROM pg_class WHERE oid = to_regclass('public.message')) = 'r' THEN
        RAISE EXCEPTION 'the table message is from an older version, without a part for each day: move or drop it first';
    END IF;
END $$;

-- What the devices sent, with a part for each day (UTC): a day goes away at once, and gives its space back.
-- Services read the view `inbox`, not this: docs/messages.md.
CREATE TABLE IF NOT EXISTS message (
    -- The order for reading. IDs alone won't do: a lower ID can be committed after a higher one was read.
    txid        xid8        NOT NULL DEFAULT pg_current_xact_id(),
    id          bigint      GENERATED ALWAYS AS IDENTITY,
    client_id   text        NOT NULL,
    topic       text        NOT NULL,
    payload     bytea       NOT NULL,
    received_at timestamptz NOT NULL,               -- by the node's clock
    -- By the database's clock: a node whose clock is wrong would ask for a day that has no part.
    stored_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (txid, id, stored_at)
) PARTITION BY RANGE (stored_at);
CREATE INDEX IF NOT EXISTS message_client ON message (client_id, id DESC);

-- How many whole days messages are kept, besides today. The tables' owner may change it.
-- `lost_*`: the last message deleted. A service that is still before it has missed some.
CREATE TABLE IF NOT EXISTS retention (
    one       boolean PRIMARY KEY DEFAULT true CHECK (one),
    days      int     NOT NULL DEFAULT 7 CHECK (days BETWEEN 1 AND 3650),
    lost_txid xid8    NOT NULL DEFAULT '0',
    lost_id   bigint  NOT NULL DEFAULT 0
);
INSERT INTO retention DEFAULT VALUES ON CONFLICT DO NOTHING;

-- Makes the parts for today and a week ahead, and drops the old ones. The nodes call it every hour. It runs with its owner's rights,
-- as they have none to make or drop tables, and takes no arguments: nobody can make it delete more than `retention` says.
-- Returns how many old parts it couldn't drop, because somebody was reading for long.
CREATE OR REPLACE FUNCTION message_days() RETURNS int LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, public, pg_temp SET lock_timeout = '500ms' AS $$   -- whoever waits for a lock holds up all others
DECLARE
    today date := (now() AT TIME ZONE 'UTC')::date;
    day   date;
    part  text;
    last  record;
    late  int := 0;
BEGIN
    IF NOT pg_try_advisory_xact_lock(2) THEN RETURN 0; END IF;      -- another node is doing it
    FOR i IN 0..7 LOOP
        day := today + i;
        part := 'message_' || to_char(day, 'YYYYMMDD');
        CONTINUE WHEN to_regclass('public.' || part) IS NOT NULL;
        -- In two steps: CREATE TABLE ... PARTITION OF would hold up everyone who reads or writes.
        EXECUTE format('CREATE TABLE public.%I (LIKE public.message INCLUDING DEFAULTS)', part);
        EXECUTE format('ALTER TABLE public.message ATTACH PARTITION public.%I FOR VALUES FROM (%L) TO (%L)',
            part, day::timestamp AT TIME ZONE 'UTC', (day + 1)::timestamp AT TIME ZONE 'UTC');
    END LOOP;
    FOR part IN
        SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = 'public.message'::regclass
            AND to_date(right(c.relname, 8), 'YYYYMMDD') < today - (SELECT days FROM public.retention) ORDER BY 1
    LOOP
        BEGIN
            EXECUTE format('SELECT txid, id FROM public.%I ORDER BY txid DESC, id DESC LIMIT 1', part) INTO last;
            UPDATE public.retention SET lost_txid = last.txid, lost_id = last.id WHERE (last.txid, last.id) > (lost_txid, lost_id);
            EXECUTE format('DROP TABLE public.%I', part);
        EXCEPTION WHEN lock_not_available THEN
            late := late + 1;
        END;
    END LOOP;
    RETURN late;
END $$;
REVOKE EXECUTE ON FUNCTION message_days() FROM PUBLIC;
SELECT message_days();

-- What services read: docs/messages.md. Its columns stay, whatever happens to the table.
-- Below xmin every transaction has ended, so nothing can appear behind a reader.
CREATE OR REPLACE VIEW inbox AS
    SELECT txid, id, client_id, topic, payload, received_at FROM message WHERE txid < pg_snapshot_xmin(pg_current_snapshot());

-- Devices that ask for a piece of their new software (d2c/{serial}/fw/get), and wait for the answer: docs/firmware.md. The service that
-- answers takes the rows away. A device asks for one piece at a time, and again if no answer comes. So there is one row for each, and
-- UNLOGGED: after a crash of the database it is empty, which does no harm.
CREATE UNLOGGED TABLE IF NOT EXISTS firmware_question (
    client_id text PRIMARY KEY,
    question  bytea       NOT NULL,
    asked_at  timestamptz NOT NULL DEFAULT now()
);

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

-- How much a kind of device may send: docs/limits.md. A number that isn't about a day is for each second, and bytes are
-- content, topic and 200 more for each message. The tables' owner changes them, and the nodes follow within seconds.
CREATE TABLE IF NOT EXISTS kind (
    kind           text PRIMARY KEY,
    alarm_messages float8 NOT NULL DEFAULT 5     CHECK (alarm_messages > 0),    -- more than this during all of alarm_s: an alarm
    alarm_bytes    float8 NOT NULL DEFAULT 16e3  CHECK (alarm_bytes > 0),
    alarm_s        float8 NOT NULL DEFAULT 600   CHECK (alarm_s > 0),
    alarm_day      float8 NOT NULL DEFAULT 50e6  CHECK (alarm_day > 0),         -- bytes in a day (UTC): an alarm
    slow_messages  float8 NOT NULL DEFAULT 50    CHECK (slow_messages > 0),     -- the gateway takes no more than this
    slow_bytes     float8 NOT NULL DEFAULT 128e3 CHECK (slow_bytes > 0),
    hold_s         float8 NOT NULL DEFAULT 60    CHECK (hold_s > 0),            -- slowed down for so many seconds: held
    hold_day       float8 NOT NULL DEFAULT 200e6 CHECK (hold_day > 0),          -- bytes in a day: held
    held_day       float8 NOT NULL DEFAULT 5e6   CHECK (held_day > 0),          -- bytes in a day that a held device may still send
    reconnects     float8 NOT NULL DEFAULT 30    CHECK (reconnects > 0)         -- so many connections within alarm_s: an alarm
);
INSERT INTO kind (kind) VALUES ('default') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS device_kind (        -- all others are of the kind `default`
    client_id text PRIMARY KEY,
    kind      text NOT NULL REFERENCES kind
);

-- When it is about more than one device. The tables' owner changes it.
CREATE TABLE IF NOT EXISTS fleet (
    one          boolean PRIMARY KEY DEFAULT true CHECK (one),
    held         int    NOT NULL DEFAULT 20,    -- so many held by the gateway within an hour,
    held_percent float8 NOT NULL DEFAULT 1,     -- and at least so many of those connected
    growth       float8 NOT NULL DEFAULT 2,     -- today's messages take so many times the largest day before,
    growth_bytes float8 NOT NULL DEFAULT 1e9    -- and at least this
);
INSERT INTO fleet DEFAULT VALUES ON CONFLICT DO NOTHING;

-- What somebody must look at. One for each device and cause, until it is closed.
-- While one with `held` is open, its device can't be released.
CREATE TABLE IF NOT EXISTS alarm (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    client_id text        NOT NULL,             -- empty: the whole fleet
    kind      text        NOT NULL,
    cause     text        NOT NULL,             -- docs/limits.md
    held      boolean     NOT NULL,             -- the gateway has held the device for it
    seen      float8      NOT NULL,
    allowed   float8      NOT NULL,
    topic     text        NOT NULL,             -- of the message that was too much
    closed_at timestamptz,
    closed_by text
);
CREATE UNIQUE INDEX IF NOT EXISTS alarm_open ON alarm (client_id, cause) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS alarm_held ON alarm (at) WHERE held;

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
    FOREACH r IN ARRAY ARRAY['lean_gateway', 'lean_backend', 'lean_firmware', 'lean_auditor'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN EXECUTE format('CREATE ROLE %I NOLOGIN', r); END IF;
    END LOOP;
END $$;
GRANT SELECT, INSERT ON message TO lean_gateway;
GRANT SELECT, INSERT, UPDATE ON firmware_question TO lean_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON node, session TO lean_gateway;
GRANT SELECT, INSERT, DELETE ON released, blocked TO lean_gateway;
GRANT SELECT, INSERT, UPDATE (closed_at, closed_by) ON alarm TO lean_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON device_kind TO lean_gateway;
GRANT SELECT ON kind, fleet TO lean_gateway;                    -- a node can't raise a limit
GRANT INSERT ON decision TO lean_gateway;                       -- it can add to the record, not change or read it
GRANT EXECUTE ON FUNCTION message_days() TO lean_gateway;
GRANT SELECT ON inbox, retention, released, blocked, alarm, kind, device_kind, fleet TO lean_backend;    -- to change something, it asks the gateway
GRANT SELECT, DELETE, UPDATE (asked_at) ON firmware_question TO lean_firmware;      -- and nothing else. UPDATE: or it couldn't lock a row
GRANT SELECT ON decision, alarm TO lean_auditor;
