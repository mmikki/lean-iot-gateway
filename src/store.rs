//! PostgreSQL: the messages, and the directory of who is connected where.
//! The tables are in schema.sql.

use crate::limits::{Alarm, Limits};
use crate::node::Message;
use bytes::Bytes;
use deadpool_postgres::{Manager, Object, Pool, Transaction};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::IpAddr;
use std::pin::pin;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::{sleep, timeout};
use tokio_postgres::binary_copy::BinaryCopyInWriter;
use tokio_postgres::config::{Host, SslMode};
use tokio_postgres::types::{ToSql, Type};
use tokio_postgres::{NoTls, Row};
use tokio_postgres_rustls::MakeRustlsConnect;
use uuid::Uuid;

const NODE_DEAD_S: f64 = 6.0;
const NODE_REAPED_S: f64 = 30.0;
const TIMEOUT: Duration = Duration::from_secs(10);

pub type Error = Box<dyn std::error::Error + Send + Sync>;
pub type Result<T> = std::result::Result<T, Error>;
/// The error with what caused it. Many errors only say what failed: "error performing TLS handshake".
pub fn why(e: &(dyn std::error::Error + 'static)) -> String {
    let mut text = e.to_string();
    let mut cause = e.source();
    while let Some(e) = cause {
        let more = e.to_string();
        if !text.contains(&more) {
            text = format!("{text}: {more}"); // some repeat their cause already
        }
        cause = e.source();
    }
    text
}

type Args<'a> = &'a [&'a (dyn ToSql + Sync)];

pub struct Store(Pool);

pub struct Registered {
    pub replaced: Vec<(String, Uuid)>, // the (URL, epoch) of every connection this replaces
    pub blocked: HashSet<String>,
    pub released: HashSet<String>,
    pub kinds: HashMap<String, String>,
}

/// An alarm about one device.
pub struct Raised {
    pub client: String,
    pub kind: String,
    pub topic: String,
    pub alarm: Alarm,
}

/// No two decisions about one device at the same time: a release must see the alarm that a node is just raising.
/// In one order for everybody.
const LOCK: &str = "SELECT count(pg_advisory_xact_lock(h)) FROM (SELECT DISTINCT hashtextextended(c, 0) AS h FROM unnest($1::text[]) AS c ORDER BY h)";

/// In a transaction, and with a time limit.
macro_rules! transaction {
    ($self:ident, |$t:ident| $body:expr) => {
        timeout(TIMEOUT, async {
            let mut client: Object = $self.0.get().await?;
            let $t = client.transaction().await?;
            let result = $body;
            $t.commit().await?;
            Result::Ok(result)
        })
        .await?
    };
}

/// A single statement is a transaction already: BEGIN and COMMIT would be two round trips more.
macro_rules! once {
    ($self:ident, |$c:ident| $body:expr) => {
        timeout(TIMEOUT, async {
            let $c: Object = $self.0.get().await?;
            Result::Ok($body)
        })
        .await?
    };
}

async fn query(t: &Transaction<'_>, sql: &str, args: Args<'_>) -> Result<Vec<Row>> {
    let statement = t.prepare_cached(sql).await?;
    Ok(t.query(&statement, args).await?)
}

/// What somebody decides about a device.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Decision {
    Release,
    Hold,
    ShutOut,
    LetIn,
}

impl Store {
    fn connect(dsn: &str, insecure: bool) -> Result<Store> {
        // PostgreSQL's own settings `sslrootcert` and `verify-full`, which this driver doesn't know.
        let mut ca = None;
        let known: Vec<_> = dsn
            .split_whitespace()
            .filter(|word| match word.split_once('=') {
                Some(("sslrootcert", file)) => {
                    ca = Some(file);
                    false
                }
                _ => true,
            })
            .map(|word| if word == "sslmode=verify-full" { "sslmode=require" } else { word })
            .collect();
        // Not the driver's reason: it quotes what it didn't understand, which may be a part of the password.
        let wrong = "DB isn't a valid connection string. A value with a space needs quotes: password='...'";
        let mut config: tokio_postgres::Config = known.join(" ").parse().map_err(|_| wrong)?;
        if ca.is_none() && known.contains(&"sslmode=require") {
            return Err("encrypting without checking the server is no protection: give sslrootcert".into());
        }
        // By itself the driver goes on in plain text if the other side says that it has no TLS.
        if ca.is_some() {
            config.ssl_mode(SslMode::Require);
        }
        let here = |host: &Host| match host {
            Host::Tcp(name) => name == "localhost" || name.parse::<IpAddr>().is_ok_and(|a| a.is_loopback()),
            Host::Unix(_) => true,
        };
        // `hostaddr` is where it really connects to, whatever `host` says.
        let all_here = config.get_hosts().iter().all(here) && config.get_hostaddrs().iter().all(IpAddr::is_loopback);
        if ca.is_none() && !insecure && !all_here {
            return Err(
                "the way to the database isn't encrypted: give sslrootcert. INSECURE=yes, for tests only, does without".into()
            );
        }
        // A node that freezes while storing keeps its transaction open, and whoever
        // reads messages in order must wait for that: so limit it.
        config.options("-c transaction_timeout=5s");
        let manager = match ca {
            Some(file) => Manager::new(config, MakeRustlsConnect::new(crate::tls::client(file)?)),
            None => Manager::new(config, NoTls),
        };
        Ok(Store(Pool::builder(manager).max_size(8).build()?))
    }

    pub async fn open(dsn: &str, insecure: bool) -> Result<Store> {
        let store = Store::connect(dsn, insecure)?;
        for attempt in 0.. {
            match store.owns_the_tables().await {
                // Then a break-in through the gateway could also change the record of who decided what.
                Ok(true) if !insecure => {
                    return Err("this database user owns the tables: use one with only the role lean_gateway (schema.sql)".into());
                }
                Ok(_) => return Ok(store),
                Err(e) if attempt < 60 => eprintln!("database: {}; trying again. Has create-tables been run?", why(&*e)),
                Err(e) => return Err(e),
            }
            sleep(Duration::from_secs(1)).await;
        }
        unreachable!()
    }

    /// Makes the parts of the table `message` for the days ahead, and drops the old. Returns how many it couldn't.
    pub async fn message_days(&self) -> Result<i32> {
        Ok(once!(self, |c| c.query_one("SELECT message_days()", &[]).await?)?.get(0))
    }

    async fn owns_the_tables(&self) -> Result<bool> {
        let sql = "SELECT pg_has_role(relowner, 'USAGE') FROM pg_class WHERE oid = 'decision'::regclass";
        Ok(once!(self, |c| c.query_one(sql, &[]).await?)?.get(0))
    }

    pub async fn create_tables(dsn: &str, insecure: bool) -> Result<()> {
        let store = Store::connect(dsn, insecure)?;
        transaction!(store, |t| {
            t.batch_execute("SELECT pg_advisory_xact_lock(1)").await?; // if two do it at the same time
            t.batch_execute(include_str!("../schema.sql")).await?
        })
    }

    async fn execute(&self, sql: &str, args: Args<'_>) -> Result<u64> {
        once!(self, |c| {
            let statement = c.prepare_cached(sql).await?;
            c.execute(&statement, args).await?
        })
    }

    pub async fn add_messages(&self, batch: &[&Message]) -> Result<()> {
        once!(self, |c| {
            let sink = c.copy_in("COPY message (client_id, topic, payload, received_at) FROM STDIN BINARY").await?;
            let mut rows = pin!(BinaryCopyInWriter::new(sink, &[Type::TEXT, Type::TEXT, Type::BYTEA, Type::TIMESTAMPTZ]));
            for m in batch {
                rows.as_mut().write(&[&m.device.client_id(), &m.publish.topic, &&m.publish.payload[..], &m.at]).await?;
            }
            rows.finish().await?;
        })
    }

    /// A device's newer question replaces the one before. In one order for all nodes, or two could wait for each other.
    pub async fn ask(&self, questions: &BTreeMap<String, Bytes>) -> Result<u64> {
        let (ids, questions): (Vec<&str>, Vec<&[u8]>) = questions.iter().map(|(id, q)| (id.as_str(), &q[..])).unzip();
        let sql = "INSERT INTO firmware_question (client_id, question) SELECT * FROM unnest($1::text[], $2::bytea[])
            ON CONFLICT (client_id) DO UPDATE SET question = excluded.question, asked_at = excluded.asked_at";
        self.execute(sql, &[&ids, &questions]).await
    }

    /// The newest: so many, or so many bytes of them, but at least one.
    pub async fn messages(&self, client: &str, limit: i64, bytes: i64) -> Result<Vec<(i64, String, Vec<u8>, String)>> {
        let sql = "SELECT id, topic, payload, to_char(received_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')
            FROM (SELECT *, row_number() OVER newest AS n, sum(octet_length(topic) + octet_length(payload)) OVER newest AS size
                FROM (SELECT * FROM message WHERE client_id = $1 ORDER BY id DESC LIMIT $2) AS last WINDOW newest AS (ORDER BY id DESC)) AS last
            WHERE n = 1 OR size <= $3 ORDER BY id DESC";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&client, &limit, &bytes]).await?)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1), r.get(2), r.get(3))).collect())
    }

    /// Makes the node the owner of these clients.
    pub async fn register(&self, node: Uuid, new: &BTreeMap<String, Uuid>) -> Result<Registered> {
        let all: Vec<&str> = new.keys().map(String::as_str).collect(); // sorted: one lock order for all nodes
        transaction!(self, |t| {
            let rows = query(&t, "SELECT client_id FROM blocked WHERE client_id = ANY($1)", &[&all]).await?;
            let blocked: HashSet<String> = rows.iter().map(|r| r.get(0)).collect();
            let rows = query(&t, "SELECT client_id FROM released WHERE client_id = ANY($1)", &[&all]).await?;
            let released = rows.iter().map(|r| r.get(0)).collect();
            let rows = query(&t, "SELECT client_id, kind FROM device_kind WHERE client_id = ANY($1)", &[&all]).await?;
            let kinds = rows.iter().map(|r| (r.get(0), r.get(1))).collect();
            let (ids, epochs): (Vec<&str>, Vec<Uuid>) =
                new.iter().filter(|(i, _)| !blocked.contains(*i)).map(|(i, e)| (i.as_str(), *e)).unzip();
            let old = query(
                &t,
                "WITH done AS (
                    INSERT INTO session (client_id, node_id, epoch)
                    SELECT i, $1, e FROM unnest($2::text[], $3::uuid[]) WITH ORDINALITY AS u(i, e, n) ORDER BY n
                    ON CONFLICT (client_id) DO UPDATE
                    SET node_id = excluded.node_id, epoch = excluded.epoch, connected_at = now()
                    RETURNING old.node_id AS node_id, old.epoch AS epoch)
                SELECT node.url, done.epoch FROM done JOIN node USING (node_id)",
                &[&node, &ids, &epochs],
            )
            .await?;
            Registered { replaced: old.iter().map(|r| (r.get(0), r.get(1))).collect(), blocked, released, kinds }
        })
    }

    /// Only if the row is still about that connection.
    pub async fn unregister(&self, gone: &HashMap<Uuid, String>) -> Result<u64> {
        let (epochs, ids): (Vec<Uuid>, Vec<&str>) = gone.iter().map(|(e, i)| (*e, i.as_str())).unzip();
        self.execute(
            "WITH mine AS MATERIALIZED (
                SELECT client_id FROM session JOIN unnest($1::text[], $2::uuid[]) AS u(i, e) ON client_id = i AND epoch = e
                ORDER BY client_id FOR UPDATE OF session)
            DELETE FROM session USING mine WHERE session.client_id = mine.client_id",
            &[&ids, &epochs],
        )
        .await
    }

    pub async fn owners(&self, clients: &[&str]) -> Result<HashMap<String, String>> {
        let sql = "SELECT client_id, url FROM session JOIN node USING (node_id)
            WHERE client_id = ANY($1) AND seen_at > now() - make_interval(secs => $2)";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&clients, &NODE_DEAD_S]).await?)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1))).collect())
    }

    pub async fn join(&self, node: Uuid, url: &str) -> Result<u64> {
        self.execute("INSERT INTO node (node_id, url) VALUES ($1, $2)", &[&node, &url]).await
    }

    pub async fn leave(&self, node: Uuid) -> Result<u64> {
        self.execute("DELETE FROM node WHERE node_id = $1", &[&node]).await
    }

    /// False if the others have given this node up.
    pub async fn beat(&self, node: Uuid, reap: bool) -> Result<bool> {
        let alive = self.execute("UPDATE node SET seen_at = now() WHERE node_id = $1", &[&node]).await? == 1;
        if reap {
            self.execute("DELETE FROM node WHERE seen_at < now() - make_interval(secs => $1)", &[&NODE_REAPED_S]).await?;
        }
        Ok(alive)
    }

    /// With the record of who decided it, or not at all. False for each that can't be released: an alarm is open.
    pub async fn decide(&self, caller: &str, clients: &[String], d: Decision) -> Result<Vec<bool>> {
        // Whoever is shut out comes back limited: letting in and releasing are two decisions.
        let (what, statements): (_, &[&str]) = match d {
            Decision::Release => {
                ("release", &["INSERT INTO released (client_id) SELECT DISTINCT unnest($1::text[]) ON CONFLICT DO NOTHING"])
            }
            Decision::Hold => ("hold", &["DELETE FROM released WHERE client_id = ANY($1)"]),
            Decision::ShutOut => (
                "shut out",
                &[
                    "INSERT INTO blocked (client_id) SELECT DISTINCT unnest($1::text[]) ON CONFLICT DO NOTHING",
                    "DELETE FROM released WHERE client_id = ANY($1)",
                ],
            ),
            Decision::LetIn => {
                ("let in", &["DELETE FROM blocked WHERE client_id = ANY($1)", "DELETE FROM released WHERE client_id = ANY($1)"])
            }
        };
        transaction!(self, |t| {
            query(&t, LOCK, &[&clients]).await?;
            let mut no = HashSet::new();
            if d == Decision::Release {
                let sql = "SELECT client_id FROM alarm WHERE client_id = ANY($1) AND held AND closed_at IS NULL";
                no.extend(query(&t, sql, &[&clients]).await?.iter().map(|r| r.get::<_, String>(0)));
            }
            let yes: Vec<&String> = clients.iter().filter(|c| !no.contains(*c)).collect();
            for sql in statements {
                query(&t, sql, &[&yes]).await?;
            }
            query(
                &t,
                "INSERT INTO decision (caller, what, client_id) SELECT $1, $2, unnest($3::text[])",
                &[&caller, &what, &yes],
            )
            .await?;
            clients.iter().map(|c| !no.contains(c)).collect()
        })
    }

    pub async fn kinds(&self) -> Result<HashMap<String, Arc<Limits>>> {
        let sql = "SELECT kind, alarm_messages, alarm_bytes, alarm_s, alarm_day, slow_messages, slow_bytes, hold_s, hold_day,
            held_day, reconnects FROM kind";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[]).await?)?;
        let limits = |r: &Row| Limits {
            kind: r.get(0),
            alarm_messages: r.get(1),
            alarm_bytes: r.get(2),
            alarm_s: r.get(3),
            alarm_day: r.get(4),
            slow_messages: r.get(5),
            slow_bytes: r.get(6),
            hold_s: r.get(7),
            hold_day: r.get(8),
            held_day: r.get(9),
            reconnects: r.get(10),
        };
        Ok(rows.iter().map(|r| (r.get(0), Arc::new(limits(r)))).collect())
    }

    /// False if there is no such kind. Recorded, as it may allow a device more.
    pub async fn set_kind(&self, caller: &str, client: &str, kind: &str) -> Result<bool> {
        transaction!(self, |t| {
            let sql = "INSERT INTO device_kind (client_id, kind) SELECT $1, kind FROM kind WHERE kind = $2
                ON CONFLICT (client_id) DO UPDATE SET kind = excluded.kind RETURNING 1";
            let known = !query(&t, sql, &[&client, &kind]).await?.is_empty();
            if known {
                let sql = "INSERT INTO decision (caller, what, client_id) VALUES ($1, 'kind ' || $2::text, $3)";
                query(&t, sql, &[&caller, &kind, &client]).await?;
            }
            known
        })
    }

    /// Holds the devices whose alarms say so, in the same transaction: no hold without its alarm.
    /// Returns which alarms are new. The others are open already.
    pub async fn raise(&self, alarms: &[Raised]) -> Result<Vec<usize>> {
        let clients: Vec<&str> = alarms.iter().map(|a| a.client.as_str()).collect();
        let crazy: Vec<&str> = alarms.iter().filter(|a| a.alarm.cause.holds()).map(|a| a.client.as_str()).collect();
        transaction!(self, |t| {
            query(&t, LOCK, &[&clients]).await?;
            query(&t, "DELETE FROM released WHERE client_id = ANY($1)", &[&crazy]).await?;
            let mut new = Vec::new();
            for (i, a) in alarms.iter().enumerate() {
                let (cause, held) = (a.alarm.cause.name(), a.alarm.cause.holds());
                let sql = "WITH new AS (INSERT INTO alarm (client_id, kind, cause, held, seen, allowed, topic)
                        VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT DO NOTHING RETURNING client_id, cause, held),
                    done AS (INSERT INTO decision (caller, what, client_id) SELECT '(gateway)', 'hold: ' || cause, client_id FROM new WHERE held)
                    SELECT 1 FROM new";
                let args: Args = &[&a.client, &a.kind, &cause, &held, &a.alarm.seen, &a.alarm.allowed, &a.topic];
                if !query(&t, sql, args).await?.is_empty() {
                    new.push(i);
                }
            }
            new
        })
    }

    /// Alarms about the whole fleet: returns the new ones.
    pub async fn watch(&self) -> Result<Vec<String>> {
        // Closed, the first counts again from zero, and the second is over for the day.
        let sql = "WITH f AS (SELECT * FROM fleet),
            crazy AS (SELECT count(DISTINCT client_id)::float8 AS n FROM alarm WHERE held AND at > now() - interval '1 hour'
                AND at > coalesce((SELECT max(closed_at) FROM alarm WHERE client_id = '' AND cause = 'fleet'), '-infinity')),
            most AS (SELECT greatest(held, held_percent / 100 * (SELECT count(*) FROM session)) AS n FROM f),
            part AS (SELECT to_date(right(relname, 8), 'YYYYMMDD') = (now() AT TIME ZONE 'UTC')::date AS today,
                pg_total_relation_size(c.oid)::float8 AS size
                FROM pg_inherits JOIN pg_class c ON c.oid = inhrelid WHERE inhparent = 'message'::regclass
                AND to_date(right(relname, 8), 'YYYYMMDD') <= (now() AT TIME ZONE 'UTC')::date),
            size AS (SELECT max(size) FILTER (WHERE today) AS today, max(size) FILTER (WHERE NOT today) AS before FROM part),
            problem AS (SELECT 'fleet' AS cause, crazy.n AS seen, most.n AS allowed FROM crazy, most WHERE crazy.n >= most.n
                UNION ALL SELECT 'growth', today, greatest(before * growth, growth_bytes) FROM size, f
                WHERE today > greatest(before * growth, growth_bytes) AND before IS NOT NULL AND NOT EXISTS (SELECT 1 FROM alarm
                    WHERE client_id = '' AND cause = 'growth' AND at >= date_trunc('day', now(), 'UTC')))
            INSERT INTO alarm (client_id, kind, cause, held, seen, allowed, topic) SELECT '', '', cause, false, seen, allowed, ''
            FROM problem ON CONFLICT DO NOTHING RETURNING cause";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// The open alarms, as JSON: those for the whole fleet first, then the newest.
    pub async fn alarms(&self, limit: i64) -> Result<Vec<String>> {
        let sql = "SELECT json_build_object('id', id, 'at', to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
            'client', nullif(client_id, ''), 'kind', nullif(kind, ''), 'cause', cause, 'held', held, 'seen', seen, 'allowed', allowed,
            'topic', nullif(topic, ''))::text FROM alarm WHERE closed_at IS NULL ORDER BY client_id = '' DESC, id DESC LIMIT $1";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&limit]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Returns those that were open. It doesn't release anybody.
    pub async fn close_alarms(&self, caller: &str, ids: &[i64]) -> Result<HashSet<i64>> {
        let sql = "UPDATE alarm SET closed_at = now(), closed_by = $1 WHERE id = ANY($2) AND closed_at IS NULL RETURNING id";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&caller, &ids]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Those of these clients that are released.
    pub async fn released(&self, clients: &[&str]) -> Result<HashSet<String>> {
        let sql = "SELECT client_id FROM released WHERE client_id = ANY($1)";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&clients]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Every connection of this node, whether its device is released, and its kind.
    pub async fn released_on(&self, node: Uuid) -> Result<Vec<(Uuid, bool, Option<String>)>> {
        let sql = "SELECT epoch, released.client_id IS NOT NULL, kind FROM session LEFT JOIN released USING (client_id)
            LEFT JOIN device_kind USING (client_id) WHERE node_id = $1";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&node]).await?)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1), r.get(2))).collect())
    }

    pub async fn blocked_on(&self, node: Uuid) -> Result<Vec<String>> {
        let sql = "SELECT client_id FROM blocked JOIN session USING (client_id) WHERE node_id = $1";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&node]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }
}

/// Tries until the database takes it. A macro, as the compiler can't yet
/// prove that a function taking such a closure may move between threads.
macro_rules! until_done {
    ($what:literal, $call:expr) => {
        loop {
            match $call.await {
                Ok(x) => break x,
                Err(e) => eprintln!("{}: {}; trying again", $what, $crate::store::why(&*e)),
            }
            sleep(Duration::from_millis(500)).await;
        }
    };
}
pub(crate) use until_done;
