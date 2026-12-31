//! PostgreSQL: the messages, and the directory of who is connected where.
//! The tables are in schema.sql.

use crate::codec::{About, Will};
use crate::limits::{self, Alarm, Limits, Share, Shares, What};
use crate::node::Message;
use bytes::Bytes;
use deadpool_postgres::{Manager, Object, Pool, Transaction};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::IpAddr;
use std::pin::pin;
use std::sync::Arc;
use std::time::{Duration, SystemTime};
use tokio::time::{sleep, timeout};
use tokio_postgres::binary_copy::BinaryCopyInWriter;
use tokio_postgres::config::{Host, SslMode};
use tokio_postgres::types::{ToSql, Type};
use tokio_postgres::{NoTls, Row};
use tokio_postgres_rustls::MakeRustlsConnect;
use uuid::Uuid;

const NODE_DEAD_S: f64 = 6.0;
const NODE_REAPED_S: f64 = 30.0;
const NODE_FORGOTTEN_S: f64 = 60.0; // also without its devices' wills, if they can't be stored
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

/// How many messages to look at for a service that may read only some topics.
const LOOK_AT: i64 = 10_000;

pub struct Registered {
    pub replaced: Vec<(String, Uuid)>, // the (URL, epoch) of every connection this replaces
    pub blocked: HashSet<String>,
    pub released: HashSet<String>,
    pub kinds: HashMap<String, String>,
}

/// A message's place in the order in which services read.
pub type Place = (u64, i64);

pub struct Stored {
    pub place: Place,
    pub client: String,
    pub topic: String,
    pub payload: Vec<u8>,
    pub at: String,
    pub about: About,
}

/// From three columns, the first of them this one. Null: the device didn't say.
fn about(r: &Row, first: usize) -> About {
    let expires_s = r.get::<_, Option<i64>>(first + 2).and_then(|s| s.try_into().ok());
    About { content_type: r.get(first), text: r.get::<_, Option<bool>>(first + 1).unwrap_or_default(), expires_s }
}

/// What comes after a place: docs/messages.md.
pub struct Inbox {
    pub messages: Vec<Stored>,
    pub next: Place,
    pub more: bool,
    pub missed: bool, // some were deleted before the service came
    pub ahead: bool,  // the place is from another database
}

/// An alarm about one device, or about a service.
pub struct Raised {
    pub client: String,
    pub service: String,
    pub kind: String,
    pub topic: String,
    pub alarm: Alarm,
}

/// A device with a will that is gone without a goodbye, and when.
pub struct Lost {
    pub client: String,
    pub epoch: Uuid,
    pub at: SystemTime,
}

/// The wills in `mine` become messages, except those of held devices that they couldn't send themselves. Returns how many did, and how
/// many didn't. The rows must be locked in `mine`: a device that is back just now has made them its new connection's.
const WILLS: &str = "sent AS (INSERT INTO message (client_id, topic, payload, received_at, content_type, is_text, expires_s)
        SELECT client_id, will_topic, will_payload, at, will_content_type, will_is_text, will_expires_s FROM mine
        WHERE will_topic IS NOT NULL AND (will_always OR EXISTS (SELECT 1 FROM released WHERE released.client_id = mine.client_id)) RETURNING 1)
    SELECT (SELECT count(*) FROM sent), (SELECT count(*) FROM mine WHERE will_topic IS NOT NULL)";
/// Before it. The messages first, or whoever connects would wait with us for a row, if somebody holds them up. And without sorting, the
/// database would compare each lost device with each connected one: 1,000 of 100,000 took 18 s.
const BEFORE_WILLS: &str = "LOCK TABLE message IN ROW EXCLUSIVE MODE; SET LOCAL enable_sort = on";

fn wills(rows: &[Row]) -> [usize; 2] {
    let n = |i| rows.first().map_or(0, |r| r.get::<_, i64>(i) as usize);
    [n(0), n(1) - n(0)]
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

/// A single statement is a transaction already: BEGIN and COMMIT would be two round trips more. Not for COPY: add_messages().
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
        // All that is long is read in the order of an index, and only as much as was asked for. A wrong guess of the database about how
        // much there is would make it read everything and sort it, each time, just when a service is far behind. But what picks some rows
        // out of many and needs them in order must sort: see unregister().
        config.options("-c transaction_timeout=5s -c enable_sort=off");
        let manager = match ca {
            Some(file) => Manager::new(config, MakeRustlsConnect::new(crate::tls::client(file)?)),
            None => Manager::new(config, NoTls),
        };
        Ok(Store(Pool::builder(manager).max_size(8).build()?))
    }

    pub async fn open(dsn: &str, insecure: bool) -> Result<Store> {
        let store = Store::connect(dsn, insecure)?;
        for attempt in 0.. {
            match store.looks_at_the_tables().await {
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

    /// Whether this user owns them. An error if they are missing, or older than this program: then no message could be stored.
    async fn looks_at_the_tables(&self) -> Result<bool> {
        let sql = "SELECT pg_has_role(relowner, 'USAGE'), to_regclass('configure_limit') IS NOT NULL
            FROM pg_class WHERE oid = 'decision'::regclass"; // the newest of them: they are made in one step
        let row = once!(self, |c| c.query_one(sql, &[]).await?)?;
        if row.get(1) { Ok(row.get(0)) } else { Err("its tables are from an older version".into()) }
    }

    pub async fn create_tables(dsn: &str, insecure: bool) -> Result<Store> {
        let store = Store::connect(dsn, insecure)?;
        transaction!(store, |t| {
            t.batch_execute("SELECT pg_advisory_xact_lock(1)").await?; // if two do it at the same time
            t.batch_execute(include_str!("../schema.sql")).await?
        })?;
        Ok(store)
    }

    async fn execute(&self, sql: &str, args: Args<'_>) -> Result<u64> {
        once!(self, |c| {
            let statement = c.prepare_cached(sql).await?;
            c.execute(&statement, args).await?
        })
    }

    /// Once this is done, they are acknowledged. After a COPY the driver doesn't wait until it is committed, and doesn't tell if the
    /// database ends the connection just then: but it waits for the answer to a COMMIT.
    pub async fn add_messages(&self, batch: &[&Message]) -> Result<()> {
        transaction!(self, |t| {
            let sql = "COPY message (client_id, topic, payload, received_at, content_type, is_text, expires_s) FROM STDIN BINARY";
            let types = [Type::TEXT, Type::TEXT, Type::BYTEA, Type::TIMESTAMPTZ, Type::TEXT, Type::BOOL, Type::INT8];
            let mut rows = pin!(BinaryCopyInWriter::new(t.copy_in(sql).await?, &types));
            for m in batch {
                let p = &m.publish;
                let (text, expires_s) = (p.about.text.then_some(true), p.about.expires_s.map(i64::from));
                rows.as_mut()
                    .write(&[&m.device.client_id(), &p.topic, &&p.payload[..], &m.at, &p.about.content_type, &text, &expires_s])
                    .await?;
            }
            rows.finish().await?;
        })
    }

    /// A device's newer question replaces the one before, and never the other way round: the node that the device has left may still
    /// have one to write. In one order for all nodes, or two could wait for each other.
    pub async fn ask(&self, questions: &BTreeMap<String, (Bytes, SystemTime)>) -> Result<u64> {
        let ids: Vec<&str> = questions.keys().map(String::as_str).collect();
        let (questions, at): (Vec<&[u8]>, Vec<SystemTime>) = questions.values().map(|(q, at)| (&q[..], *at)).unzip();
        let sql = "INSERT INTO firmware_question AS old (client_id, question, asked_at)
            SELECT * FROM unnest($1::text[], $2::bytea[], $3::timestamptz[])
            ON CONFLICT (client_id) DO UPDATE SET question = excluded.question, asked_at = excluded.asked_at
            WHERE old.asked_at <= excluded.asked_at";
        self.execute(sql, &[&ids, &questions, &at]).await
    }

    /// The newest: so many, or so many bytes of them, but at least one.
    pub async fn messages(&self, client: &str, limit: i64, bytes: i64) -> Result<Vec<(i64, String, Vec<u8>, String, About)>> {
        let sql = "SELECT id, topic, payload, to_char(received_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'),
                content_type, is_text, expires_s
            FROM (SELECT *, row_number() OVER newest AS n, sum(octet_length(topic) + octet_length(payload) + coalesce(octet_length(content_type), 0))
                    OVER newest AS size
                FROM (SELECT * FROM message WHERE client_id = $1 ORDER BY id DESC LIMIT $2) AS last WINDOW newest AS (ORDER BY id DESC)) AS last
            WHERE n = 1 OR size <= $3 ORDER BY id DESC";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&client, &limit, &bytes]).await?)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1), r.get(2), r.get(3), about(r, 4))).collect())
    }

    /// The place of the newest message that can be read.
    pub async fn inbox_end(&self) -> Result<Place> {
        let sql = "SELECT txid::text, id FROM message WHERE txid < pg_snapshot_xmin(pg_current_snapshot()) ORDER BY txid DESC, id DESC LIMIT 1";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[]).await?)?;
        rows.first().map_or(Ok((0, 0)), |r| Ok((r.get::<_, &str>(0).parse()?, r.get(1))))
    }

    /// The next messages in the order of (txid, id), of these topics or of all. IDs alone won't do: a lower one can be committed after
    /// a higher one was read. Below xmin every transaction has ended, so nothing can appear behind a reader.
    pub async fn inbox(&self, after: Place, topics: Option<&[&str]>, limit: i64, bytes: i64) -> Result<Inbox> {
        // Whoever may read few of them must get past the others, and not look at all of them at once.
        let look = if topics.is_some() { LOOK_AT.max(limit) } else { limit };
        let sql = "WITH seen AS MATERIALIZED (
                SELECT txid, id, client_id, topic, received_at, content_type, is_text, expires_s,
                    CASE WHEN $4::text[] IS NULL OR split_part(topic, '/', 3) = ANY($4) THEN payload END AS payload
                FROM message WHERE txid < pg_snapshot_xmin(pg_current_snapshot()) AND (txid, id) > ($1::text::xid8, $2)
                ORDER BY txid, id LIMIT $3),
            good AS (
                SELECT *, row_number() OVER place AS n, sum(octet_length(topic) + octet_length(payload)
                    + coalesce(octet_length(content_type), 0)) OVER place AS size
                FROM (SELECT * FROM seen WHERE payload IS NOT NULL ORDER BY txid, id LIMIT $5) AS good
                WINDOW place AS (ORDER BY txid, id))
            SELECT (SELECT count(*) FROM seen), (SELECT txid::text FROM seen ORDER BY txid DESC, id DESC LIMIT 1),
                (SELECT id FROM seen ORDER BY txid DESC, id DESC LIMIT 1), (SELECT count(*) FROM good),
                (SELECT (lost_txid, lost_id) > ($1::text::xid8, $2) FROM retention), $1::text::xid8 >= pg_snapshot_xmax(pg_current_snapshot()),
                good.txid::text, good.id, client_id, topic, payload, to_char(received_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'),
                content_type, is_text, expires_s
            FROM (SELECT) AS one LEFT JOIN good ON n = 1 OR size <= $6 ORDER BY good.txid, good.id";
        let args: Args = &[&after.0.to_string(), &after.1, &look, &topics, &limit, &bytes];
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, args).await?)?;
        let head = &rows[0]; // there is always one
        let (seen, good): (i64, i64) = (head.get(0), head.get(3));
        let mut messages = Vec::new();
        for r in &rows {
            if let Some(txid) = r.get::<_, Option<&str>>(6) {
                messages.push(Stored {
                    place: (txid.parse()?, r.get(7)),
                    client: r.get(8),
                    topic: r.get(9),
                    payload: r.get(10),
                    at: r.get(11),
                    about: about(r, 12),
                });
            }
        }
        let cut = messages.len() < good as usize || good == limit;
        let next = match (messages.last(), head.get::<_, Option<&str>>(1)) {
            (Some(last), _) if cut => last.place,
            (_, Some(txid)) => (txid.parse()?, head.get(2)),
            _ => after,
        };
        let missed = after != (0, 0) && head.get(4);
        Ok(Inbox { messages, next, more: cut || seen == look, missed, ahead: head.get(5) })
    }

    /// Questions for firmware, the oldest first. They are gone then: a device asks again if no answer comes.
    pub async fn take_questions(&self, limit: i64) -> Result<Vec<(String, Vec<u8>, String)>> {
        let sql = "DELETE FROM firmware_question WHERE client_id IN (
                SELECT client_id FROM firmware_question ORDER BY asked_at LIMIT $1 FOR UPDATE SKIP LOCKED)
            RETURNING client_id, question, to_char(asked_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&limit]).await?)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1), r.get(2))).collect())
    }

    /// Whether it is released, whether it is shut out, and its kind.
    pub async fn about(&self, client: &str) -> Result<(bool, bool, String)> {
        let sql =
            "SELECT EXISTS (SELECT 1 FROM released WHERE client_id = $1), EXISTS (SELECT 1 FROM blocked WHERE client_id = $1),
            coalesce((SELECT kind FROM device_kind WHERE client_id = $1), 'default')";
        let r = once!(self, |c| c.query_one(&c.prepare_cached(sql).await?, &[&client]).await?)?;
        Ok((r.get(0), r.get(1), r.get(2)))
    }

    /// The record after this one, as JSON. A node's transaction ends within 5 seconds, and the ID is taken in it. So once a row is older
    /// than 10, no earlier one can still appear.
    pub async fn decisions(&self, after: i64, limit: i64) -> Result<Vec<String>> {
        let sql = "SELECT json_build_object('id', id, 'at', to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'),
            'caller', caller, 'what', what, 'client', client_id)::text
            FROM decision WHERE id > $1 AND at < now() - interval '10 seconds' ORDER BY id LIMIT $2";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&after, &limit]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Who else can connect to this database server, besides the tables' owner. Also to another database on it: locks, transaction numbers
    /// and connections are the whole server's, so any of them can stop the gateway: docs/service-access.md.
    pub async fn others(&self) -> Result<Vec<String>> {
        let sql = "SELECT rolname::text FROM pg_roles AS r WHERE rolcanlogin AND NOT rolsuper AND NOT pg_has_role(oid, 'lean_gateway', 'MEMBER')
            AND EXISTS (SELECT 1 FROM pg_database WHERE datallowconn AND has_database_privilege(r.oid, datname, 'CONNECT'))
            AND oid <> (SELECT relowner FROM pg_class WHERE oid = 'decision'::regclass) ORDER BY 1";
        let rows = once!(self, |c| c.query(sql, &[]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Makes the node the owner of these clients.
    pub async fn register(&self, node: Uuid, new: &BTreeMap<String, (Uuid, Option<Will>)>) -> Result<Registered> {
        let all: Vec<&str> = new.keys().map(String::as_str).collect(); // sorted: one lock order for all nodes
        transaction!(self, |t| {
            let rows = query(&t, "SELECT client_id FROM blocked WHERE client_id = ANY($1)", &[&all]).await?;
            let blocked: HashSet<String> = rows.iter().map(|r| r.get(0)).collect();
            let rows = query(&t, "SELECT client_id FROM released WHERE client_id = ANY($1)", &[&all]).await?;
            let released = rows.iter().map(|r| r.get(0)).collect();
            let rows = query(&t, "SELECT client_id, kind FROM device_kind WHERE client_id = ANY($1)", &[&all]).await?;
            let kinds = rows.iter().map(|r| (r.get(0), r.get(1))).collect();
            let allowed: Vec<_> = new.iter().filter(|(i, _)| !blocked.contains(*i)).collect();
            let (ids, epochs): (Vec<&str>, Vec<Uuid>) = allowed.iter().map(|(i, (e, _))| (i.as_str(), *e)).unzip();
            let wills: Vec<Option<&Will>> = allowed.iter().map(|(_, (_, will))| will.as_ref()).collect();
            let topics: Vec<Option<&str>> = wills.iter().map(|w| w.map(|w| w.topic.as_str())).collect();
            let payloads: Vec<Option<&[u8]>> = wills.iter().map(|w| w.map(|w| &w.payload[..])).collect();
            let types: Vec<Option<&str>> = wills.iter().map(|w| w.and_then(|w| w.about.content_type.as_deref())).collect();
            let texts: Vec<Option<bool>> = wills.iter().map(|w| w.and_then(|w| w.about.text.then_some(true))).collect();
            let expire: Vec<Option<i64>> = wills.iter().map(|w| w.and_then(|w| w.about.expires_s.map(i64::from))).collect();
            let always: Vec<Option<bool>> = wills.iter().map(|w| w.map(|w| limits::may_send(limits::below(&w.topic)))).collect();
            let old = query(
                &t,
                "WITH done AS (
                    INSERT INTO session (client_id, node_id, epoch,
                        will_topic, will_payload, will_content_type, will_is_text, will_expires_s, will_always)
                    SELECT i, $1, e, t, p, c, x, s, a FROM unnest($2::text[], $3::uuid[], $4::text[], $5::bytea[], $6::text[], $7::bool[],
                        $8::bigint[], $9::bool[]) WITH ORDINALITY AS u(i, e, t, p, c, x, s, a, n) ORDER BY n
                    ON CONFLICT (client_id) DO UPDATE
                    SET node_id = excluded.node_id, epoch = excluded.epoch, connected_at = now(), will_topic = excluded.will_topic,
                        will_payload = excluded.will_payload, will_content_type = excluded.will_content_type,
                        will_is_text = excluded.will_is_text, will_expires_s = excluded.will_expires_s, will_always = excluded.will_always
                    RETURNING old.node_id AS node_id, old.epoch AS epoch)
                SELECT node.url, done.epoch FROM done JOIN node USING (node_id)",
                &[&node, &ids, &epochs, &topics, &payloads, &types, &texts, &expire, &always],
            )
            .await?;
            Registered { replaced: old.iter().map(|r| (r.get(0), r.get(1))).collect(), blocked, released, kinds }
        })
    }

    /// Only if the row is still about that connection.
    pub async fn unregister(&self, gone: &HashMap<Uuid, String>) -> Result<()> {
        let (epochs, ids): (Vec<Uuid>, Vec<&str>) = gone.iter().map(|(e, i)| (*e, i.as_str())).unzip();
        let sql = "WITH mine AS MATERIALIZED (
                SELECT client_id FROM session JOIN unnest($1::text[], $2::uuid[]) AS u(i, e) ON client_id = i AND epoch = e
                ORDER BY client_id FOR UPDATE OF session)
            DELETE FROM session USING mine WHERE session.client_id = mine.client_id";
        transaction!(self, |t| {
            // Or the database compares each of them with each device that is connected: 1,000 of 100,000 took 14 s.
            t.batch_execute("SET LOCAL enable_sort = on").await?;
            query(&t, sql, &[&ids, &epochs]).await?;
        })
    }

    /// As unregister(), and the wills become messages, in one step: each once or, if the device is back, not at all.
    pub async fn lose(&self, lost: &[Lost]) -> Result<[usize; 2]> {
        let (epochs, ids): (Vec<Uuid>, Vec<&str>) = lost.iter().map(|l| (l.epoch, l.client.as_str())).unzip();
        let at: Vec<SystemTime> = lost.iter().map(|l| l.at).collect();
        let sql = format!(
            "WITH mine AS MATERIALIZED (
                SELECT session.*, at FROM session JOIN unnest($1::text[], $2::uuid[], $3::timestamptz[]) AS u(i, e, at)
                    ON client_id = i AND epoch = e ORDER BY client_id FOR UPDATE OF session),
            gone AS (DELETE FROM session USING mine WHERE session.client_id = mine.client_id),
            {WILLS}"
        );
        transaction!(self, |t| {
            t.batch_execute(BEFORE_WILLS).await?;
            wills(&query(&t, &sql, &[&ids, &epochs, &at]).await?)
        })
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
    pub async fn beat(&self, node: Uuid) -> Result<bool> {
        Ok(self.execute("UPDATE node SET seen_at = now() WHERE node_id = $1", &[&node]).await? == 1)
    }

    /// Removes the nodes that have been silent for long, with their devices' rows.
    pub async fn reap(&self) -> Result<[usize; 2]> {
        let old = "SELECT 1 FROM node WHERE seen_at < now() - make_interval(secs => $1) LIMIT 1";
        if once!(self, |c| c.query(&c.prepare_cached(old).await?, &[&NODE_REAPED_S]).await?)?.is_empty() {
            return Ok([0, 0]);
        }
        let done = self.reap_with_wills().await;
        if done.is_err() {
            // Without the wills then, or its devices would seem to be there for ever.
            self.execute("DELETE FROM node WHERE seen_at < now() - make_interval(secs => $1)", &[&NODE_FORGOTTEN_S]).await?;
        }
        done
    }

    /// Of the devices that aren't back.
    async fn reap_with_wills(&self) -> Result<[usize; 2]> {
        let sql = format!(
            "WITH dead AS MATERIALIZED (
                SELECT node_id FROM node WHERE seen_at < now() - make_interval(secs => $1) FOR UPDATE SKIP LOCKED),
            mine AS MATERIALIZED (
                SELECT session.*, now() AS at FROM session JOIN dead USING (node_id) ORDER BY client_id FOR UPDATE OF session),
            gone AS (DELETE FROM node USING dead WHERE node.node_id = dead.node_id),
            {WILLS}"
        );
        transaction!(self, |t| {
            t.batch_execute(BEFORE_WILLS).await?;
            wills(&query(&t, &sql, &[&NODE_REAPED_S]).await?)
        })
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

    pub async fn shares(&self) -> Result<Shares> {
        let sql = "SELECT service, what, one_at_once, one_every_s, all_at_once, all_every_s FROM sending_limit
            UNION ALL SELECT service, 'change', one_at_once, one_every_s, all_at_once, all_every_s FROM configure_limit
            UNION ALL SELECT service, 'configuration', any_at_once, any_every_s, 'Infinity', 1 FROM configure_limit";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[]).await?)?;
        let share = |r: &Row, i| Share { at_once: r.get(i), every_s: r.get(i + 1) };
        let what = |r: &Row| match r.get(1) {
            "command" => Some(What::Command),
            "maintain" => Some(What::Order),
            "change" => Some(What::Change),
            "configuration" => Some(What::Configuration),
            _ => None, // from a newer version, while the nodes are updated: no number of ours
        };
        Ok(rows.iter().filter_map(|r| Some(((r.get(0), what(r)?), [share(r, 2), share(r, 4)]))).collect())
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
                let sql = "WITH new AS (INSERT INTO alarm (client_id, kind, cause, held, seen, allowed, topic, service)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING RETURNING client_id, cause, held),
                    done AS (INSERT INTO decision (caller, what, client_id) SELECT '(gateway)', 'hold: ' || cause, client_id FROM new WHERE held)
                    SELECT 1 FROM new";
                let args: Args = &[&a.client, &a.kind, &cause, &held, &a.alarm.seen, &a.alarm.allowed, &a.topic, &a.service];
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
            part AS (SELECT right(relname, 8) = to_char(now() AT TIME ZONE 'UTC', 'YYYYMMDD') AS today,
                pg_total_relation_size(c.oid)::float8 AS size
                FROM pg_inherits JOIN pg_class c ON c.oid = inhrelid WHERE inhparent = 'message'::regclass
                AND right(relname, 8) <= to_char(now() AT TIME ZONE 'UTC', 'YYYYMMDD')),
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

    /// The open alarms, as JSON: those for the whole fleet and about services first, then the newest.
    pub async fn alarms(&self, limit: i64) -> Result<Vec<String>> {
        let sql = "SELECT json_build_object('id', id, 'at', to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'),
            'client', nullif(client_id, ''), 'kind', nullif(kind, ''), 'cause', cause, 'held', held, 'seen', seen, 'allowed', allowed,
            'topic', nullif(topic, ''), 'service', nullif(service, ''))::text FROM alarm WHERE closed_at IS NULL ORDER BY client_id = '' DESC, id DESC LIMIT $1";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&limit]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Returns those that were open. It doesn't release anybody.
    pub async fn close_alarms(&self, caller: &str, ids: &[i64]) -> Result<HashSet<i64>> {
        let sql = "WITH closed AS (UPDATE alarm SET closed_at = now(), closed_by = $1 WHERE id = ANY($2) AND closed_at IS NULL
                RETURNING id, client_id, cause || coalesce(' of ' || nullif(service, ''), '') AS what),
            done AS (INSERT INTO decision (caller, what, client_id) SELECT $1, 'close: ' || what, client_id FROM closed)
            SELECT id FROM closed";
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
