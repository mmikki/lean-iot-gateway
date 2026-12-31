-- Needs PostgreSQL 18: src/store.rs uses RETURNING old.*.
-- Run by `lean-iot-gateway create-tables`, as the tables' owner. The nodes use another user, in the role at the end. Nobody else has one:
-- services read through the gateway. docs/service-access.md says why.

DO $$ BEGIN
    IF (SELECT relkind FROM pg_class WHERE oid = to_regclass('public.message')) = 'r' THEN
        RAISE EXCEPTION 'the table message is from an older version, without a part for each day: move or drop it first';
    END IF;
END $$;

-- What the devices sent, with a part for each day (UTC): a day goes away at once, and gives its space back.
-- Services read them with GET /inbox: docs/messages.md.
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
-- What MQTT 5 said about it, null where the device didn't: since 30 December 2026. Asked first, because adding a column waits for
-- everybody who reads or writes, and they for it, also when there is nothing to add.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.message'::regclass AND attname = 'expires_s' AND NOT attisdropped) THEN
        ALTER TABLE public.message ADD COLUMN content_type text, ADD COLUMN is_text boolean,
            ADD COLUMN expires_s bigint;                        -- so long after received_at
    END IF;
END $$;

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
    -- Names are compared as text. Making dates of them fails if the database does it before it has left out the other tables.
    FOR part IN
        SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = 'public.message'::regclass
            AND right(c.relname, 8) < to_char(today - (SELECT days FROM public.retention), 'YYYYMMDD') ORDER BY 1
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

-- Devices that ask for a piece of their new software (d2c/{serial}/fw/get), and wait for the answer: docs/firmware.md. The service that
-- answers takes them, and the rows are deleted. A device asks for one piece at a time, and again if no answer comes. So there is one row
-- for each, and UNLOGGED: after a crash of the database it is empty, which does no harm.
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
-- The device's will, since 31 December 2026: what becomes a message when the connection is lost, also if its node is lost with it. Null
-- without one. `will_always`: also if the device is held then. As above, asked first.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.session'::regclass AND attname = 'will_always' AND NOT attisdropped) THEN
        ALTER TABLE public.session ADD COLUMN will_topic text, ADD COLUMN will_payload bytea, ADD COLUMN will_content_type text,
            ADD COLUMN will_is_text boolean, ADD COLUMN will_expires_s bigint, ADD COLUMN will_always boolean;
    END IF;
END $$;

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

-- How much a service may send to the devices: docs/limits.md. So many at once, and one more every so many seconds: to one device, and to
-- all of them. Each service has its own share. 'Infinity' at once: no limit. The tables' owner changes them, and the nodes follow within
-- seconds. Where there is no number, nothing is sent.
CREATE TABLE IF NOT EXISTS sending_limit (
    service     text   NOT NULL,                -- its name in the file of tokens. Empty: each one without a row of its own
    what        text   NOT NULL CHECK (what IN ('command', 'maintain')),            -- the right that the message needs
    one_at_once float8 NOT NULL CHECK (one_at_once >= 1 AND one_at_once <> 'NaN'),
    one_every_s float8 NOT NULL CHECK (one_every_s > 0 AND one_every_s <> 'NaN'),
    all_at_once float8 NOT NULL CHECK (all_at_once >= 1 AND all_at_once <> 'NaN'),
    all_every_s float8 NOT NULL CHECK (all_every_s > 0 AND all_every_s <> 'NaN'),
    PRIMARY KEY (service, what)
);
INSERT INTO sending_limit VALUES ('', 'command', 10, 1, 1000, 0.01), ('', 'maintain', 6, 3600, 100, 6) ON CONFLICT DO NOTHING;

-- The same for what needs the right `configure`. `one` and `all` are for new changes, and questions for a configuration, but not for the
-- same one again. `any` is for everything with this right to one device: repeats and acknowledgements too. A table of its own, as the
-- nodes of 31 December 2026 take every row above that isn't for commands for one about maintenance.
CREATE TABLE IF NOT EXISTS configure_limit (
    service     text   PRIMARY KEY,             -- as above
    one_at_once float8 NOT NULL CHECK (one_at_once >= 1 AND one_at_once <> 'NaN'),
    one_every_s float8 NOT NULL CHECK (one_every_s > 0 AND one_every_s <> 'NaN'),
    all_at_once float8 NOT NULL CHECK (all_at_once >= 1 AND all_at_once <> 'NaN'),
    all_every_s float8 NOT NULL CHECK (all_every_s > 0 AND all_every_s <> 'NaN'),
    any_at_once float8 NOT NULL CHECK (any_at_once >= 1 AND any_at_once <> 'NaN'),
    any_every_s float8 NOT NULL CHECK (any_every_s > 0 AND any_every_s <> 'NaN')
);
INSERT INTO configure_limit VALUES ('', 100, 60, 1000, 0.1, 100, 1) ON CONFLICT DO NOTHING;

-- What somebody must look at. One for each device or service and cause, until it is closed.
-- While one with `held` is open, its device can't be released.
CREATE TABLE IF NOT EXISTS alarm (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    client_id text        NOT NULL,             -- empty: the whole fleet, or a service
    kind      text        NOT NULL,
    cause     text        NOT NULL,             -- docs/limits.md
    held      boolean     NOT NULL,             -- the gateway has held the device for it
    seen      float8      NOT NULL,
    allowed   float8      NOT NULL,
    topic     text        NOT NULL,             -- of the message that was too much
    closed_at timestamptz,
    closed_by text
);
-- The service that it is about, since 31 December 2026: empty for the others. As above, asked first.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.alarm'::regclass AND attname = 'service' AND NOT attisdropped) THEN
        ALTER TABLE public.alarm ADD COLUMN service text NOT NULL DEFAULT '';
        DROP INDEX IF EXISTS public.alarm_open;                 -- it didn't tell the services apart
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS alarm_open ON alarm (client_id, cause, service) WHERE closed_at IS NULL;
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

-- The administrator makes the nodes' user, with its password, and puts it in this role:
--     CREATE ROLE node1 LOGIN PASSWORD '...' IN ROLE lean_gateway;
DO $$
DECLARE
    r        text;
    database text := current_database();
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lean_gateway') THEN CREATE ROLE lean_gateway NOLOGIN; END IF;
    -- Nobody else connects. Whoever can, also without any right to the tables, can stop the gateway: docs/service-access.md.
    IF (SELECT pg_has_role(datdba, 'USAGE') FROM pg_database WHERE datname = database) THEN
        EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', database);
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO lean_gateway', database);
    END IF;
    -- Until 28 December 2026 services had users in these. A view that somebody has made of `inbox` must go first, by hand.
    DROP VIEW IF EXISTS inbox;
    FOREACH r IN ARRAY ARRAY['lean_backend', 'lean_firmware', 'lean_auditor'] LOOP
        CONTINUE WHEN NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r);
        EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', r);
        BEGIN
            EXECUTE format('DROP ROLE %I', r);
        EXCEPTION WHEN dependent_objects_still_exist OR insufficient_privilege THEN
            RAISE WARNING 'the role % is still there, without rights here: %', r, SQLERRM;
        END;
    END LOOP;
END $$;
GRANT SELECT, INSERT ON message TO lean_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON firmware_question TO lean_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON node, session TO lean_gateway;
GRANT SELECT, INSERT, DELETE ON released, blocked TO lean_gateway;
GRANT SELECT, INSERT, UPDATE (closed_at, closed_by) ON alarm TO lean_gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON device_kind TO lean_gateway;
GRANT SELECT ON kind, fleet, retention, sending_limit, configure_limit TO lean_gateway;     -- a node can't raise a limit
GRANT SELECT, INSERT ON decision TO lean_gateway;               -- it can add to the record, not change it
GRANT EXECUTE ON FUNCTION message_days() TO lean_gateway;
