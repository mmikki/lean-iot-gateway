//! PostgreSQL: the messages, and the directory of who is connected where.
//! The tables are in schema.sql.

use crate::node::Message;
use deadpool_postgres::{Manager, Object, Pool, Transaction};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::IpAddr;
use std::pin::pin;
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
}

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

    pub async fn messages(&self, client: &str, limit: i64) -> Result<Vec<(i64, String, Vec<u8>, String)>> {
        let sql = "SELECT id, topic, payload, to_char(received_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') FROM message WHERE client_id = $1 ORDER BY id DESC LIMIT $2";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&client, &limit]).await?)?;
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
            Registered { replaced: old.iter().map(|r| (r.get(0), r.get(1))).collect(), blocked, released }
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

    /// With the record of who decided it, or not at all.
    pub async fn decide(&self, caller: &str, client: &str, d: Decision) -> Result<()> {
        // Whoever is shut out comes back limited: letting in and releasing are two decisions.
        let (what, statements): (_, &[&str]) = match d {
            Decision::Release => ("release", &["INSERT INTO released (client_id) VALUES ($1) ON CONFLICT DO NOTHING"]),
            Decision::Hold => ("hold", &["DELETE FROM released WHERE client_id = $1"]),
            Decision::ShutOut => (
                "shut out",
                &[
                    "INSERT INTO blocked (client_id) VALUES ($1) ON CONFLICT DO NOTHING",
                    "DELETE FROM released WHERE client_id = $1",
                ],
            ),
            Decision::LetIn => {
                ("let in", &["DELETE FROM blocked WHERE client_id = $1", "DELETE FROM released WHERE client_id = $1"])
            }
        };
        transaction!(self, |t| {
            for sql in statements {
                query(&t, sql, &[&client]).await?;
            }
            query(&t, "INSERT INTO decision (caller, what, client_id) VALUES ($1, $2, $3)", &[&caller, &what, &client]).await?;
        })
    }

    /// Those of these clients that are released.
    pub async fn released(&self, clients: &[&str]) -> Result<HashSet<String>> {
        let sql = "SELECT client_id FROM released WHERE client_id = ANY($1)";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&clients]).await?)?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Every connection of this node, and whether its device is released.
    pub async fn released_on(&self, node: Uuid) -> Result<Vec<(Uuid, bool)>> {
        let sql =
            "SELECT epoch, released.client_id IS NOT NULL FROM session LEFT JOIN released USING (client_id) WHERE node_id = $1";
        let rows = once!(self, |c| c.query(&c.prepare_cached(sql).await?, &[&node]).await?)?;
        Ok(rows.iter().map(|r| (r.get(0), r.get(1))).collect())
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
