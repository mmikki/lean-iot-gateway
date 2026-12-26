//! The gateway: its settings, its HTTP interface, and the loop that takes connections.
#![forbid(unsafe_code)]

mod codec;
mod device;
mod limits;
mod node;
mod proxy_header;
mod store;
#[cfg(test)]
mod tests;
mod tls;

use axum::extract::{DefaultBodyLimit, Path, Query, State};
use axum::http::StatusCode;
use axum::routing::{get, post, put};
use axum::{Json, Router};
use base64::{Engine, prelude::BASE64_STANDARD};
use bytes::Bytes;
use node::{Down, Node, Outcome};
use serde::Deserialize;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use std::collections::HashMap;
use std::sync::Arc;
use tokio::net::{TcpListener, TcpSocket};
use tokio::signal::unix::{SignalKind, signal};
use uuid::Uuid;

type App = State<Arc<Node>>;
type Failure = (StatusCode, String);

fn bad(why: impl ToString) -> Failure {
    (StatusCode::BAD_REQUEST, why.to_string())
}

fn failed(e: store::Error) -> Failure {
    (StatusCode::INTERNAL_SERVER_ERROR, e.to_string())
}

/// JSON whatever the Content-Type says, so that a caller can't get it wrong.
fn parse<T: DeserializeOwned>(body: Bytes) -> Result<T, Failure> {
    serde_json::from_slice(&body).map_err(bad)
}

#[derive(Deserialize)]
struct Order {
    client: String,
    topic: String,
    payload: Option<String>,
    payload_b64: Option<String>,
}

async fn publish(State(node): App, body: Bytes) -> Result<Json<Vec<Outcome>>, Failure> {
    let orders: Vec<Order> = parse(body)?;
    let read = |x: Order| {
        let topic = format!("c2d/{}/{}", x.client, x.topic);
        if x.client.is_empty()
            || x.topic.is_empty()
            || x.client.contains('/')
            || topic.contains(['+', '#', '\0'])
            || topic.len() > 65535
        {
            return Err(bad("bad client or topic"));
        }
        let payload = match (x.payload_b64, x.payload) {
            (Some(b), _) => BASE64_STANDARD.decode(b).map_err(bad)?,
            (None, Some(text)) => text.into_bytes(),
            _ => return Err(bad("no payload")),
        };
        Ok(Down { client: x.client, topic, payload })
    };
    let messages = orders.into_iter().map(read).collect::<Result<_, _>>()?;
    node.publish(messages).await.map(Json).map_err(failed)
}

async fn messages(
    State(node): App,
    Path(client): Path<String>,
    Query(q): Query<HashMap<String, String>>,
) -> Result<Json<Vec<Value>>, Failure> {
    let limit = q.get("limit").map_or(Ok(20), |x| x.parse()).map_err(bad)?;
    if !(1..=1000).contains(&limit) {
        return Err(bad("limit: 1 to 1000"));
    }
    let rows = node.store.messages(&client, limit).await.map_err(failed)?;
    Ok(Json(rows.into_iter().map(|(id, topic, payload, at)| {
        json!({"id": id, "topic": topic, "payload_b64": BASE64_STANDARD.encode(payload), "at": at})
    }).collect()))
}

async fn client(State(node): App, Path(client): Path<String>) -> Result<Json<Value>, Failure> {
    let owners = node.store.owners(&[&client]).await.map_err(failed)?;
    Ok(Json(json!({"client": client, "node": owners.get(&client)})))
}

async fn block(node: Arc<Node>, client: String, block: bool) -> Result<Json<Value>, Failure> {
    node.store.block(&client, block).await.map_err(failed)?;
    Ok(Json(json!({"blocked": block})))
}

async fn release(node: Arc<Node>, client: String, release: bool) -> Result<Json<Value>, Failure> {
    node.store.release(&client, release).await.map_err(failed)?;
    Ok(Json(json!({"released": release})))
}

async fn deliver(State(node): App, body: Bytes) -> Result<Json<Vec<Outcome>>, Failure> {
    let body: Vec<(String, String, String)> = parse(body)?;
    let read = |(client, topic, payload)| Ok(Down { client, topic, payload: hex::decode::<String>(payload).map_err(bad)? });
    let messages = body.into_iter().map(read).collect::<Result<Vec<_>, Failure>>()?;
    node.deliver(&messages).await.map(Json).map_err(failed)
}

async fn taken_over(State(node): App, body: Bytes) -> Result<Json<[u8; 0]>, Failure> {
    node.take_over(&parse::<Vec<Uuid>>(body)?);
    Ok(Json([]))
}

/// The cloud's side, over HTTP. No authentication: never expose it.
fn api(node: Arc<Node>) -> Router {
    let ready = async |State(node): App| if node.stopping() { StatusCode::SERVICE_UNAVAILABLE } else { StatusCode::OK };
    Router::new()
        .route("/publish", post(publish))
        .route("/messages/{client}", get(messages))
        .route("/clients/{client}", get(client))
        .route(
            "/blocked/{client}",
            put(async |State(n): App, Path(c): Path<String>| block(n, c, true).await)
                .delete(async |State(n): App, Path(c): Path<String>| block(n, c, false).await),
        )
        .route(
            "/released/{client}",
            put(async |State(n): App, Path(c): Path<String>| release(n, c, true).await)
                .delete(async |State(n): App, Path(c): Path<String>| release(n, c, false).await),
        )
        .route("/ready", get(ready))
        .route("/stats", get(async |State(n): App| Json(n.stats())))
        .route("/internal/deliver", post(deliver))
        .route("/internal/taken-over", post(taken_over))
        .layer(DefaultBodyLimit::max(64 << 20))
        .with_state(node)
}

#[tokio::main]
async fn main() -> Result<(), store::Error> {
    let env = |name: &str, otherwise: &str| std::env::var(name).ok().filter(|v| !v.is_empty()).unwrap_or(otherwise.into());
    let port = env("HTTP_PORT", "8080");
    let proxies = env("PROXY_FROM", "").split(',').filter(|p| !p.is_empty()).map(str::parse).collect::<Result<_, _>>()?;
    let store = store::Store::open(&env("DB", "")).await?;
    let max_qos = env("MAX_QOS", "0").parse::<u8>()?.min(1);
    // BUFFER_MB: for messages that wait for the database. The largest message needs a part of one.
    let buffer = (env("BUFFER_MB", "64").parse::<usize>()?.clamp(1, 4095)) << 20;
    // TLS_CERT, TLS_KEY, TLS_CLIENT_CA: files; without them there is no TLS. HANDSHAKES: new ones a second.
    let certificate = match env("TLS_CERT", "") {
        none if none.is_empty() => None,
        file => Some(tls::Certificate::open(file, env("TLS_KEY", ""))?),
    };
    let acceptor = certificate.clone().map(|c| tls::acceptor(c, &env("TLS_CLIENT_CA", ""))).transpose()?;
    let rate = env("HANDSHAKES", "0").parse()?;
    let mut pace = tls::Pace::new(rate);
    let node =
        Arc::new(Node::new(store, env("NODE_URL", &format!("http://127.0.0.1:{port}")), max_qos, buffer, proxies, acceptor)?);
    let web = TcpListener::bind(format!("0.0.0.0:{port}")).await?;
    tokio::spawn(axum::serve(web, api(node.clone())).into_future());
    node.start().await?;
    let mqtt = TcpSocket::new_v4()?; // not TcpListener::bind: its backlog is 1,024
    mqtt.set_reuseaddr(true)?;
    mqtt.bind(format!("0.0.0.0:{}", env("MQTT_PORT", "1883")).parse()?)?;
    let mqtt = mqtt.listen(if rate > 0 { (rate * 9).min(4096) } else { 4096 })?;
    // Before SIGHUP can come: unhandled, it would end the process.
    let mut hup = signal(SignalKind::hangup())?;
    eprintln!("ready");
    let (mut term, mut int) = (signal(SignalKind::terminate())?, signal(SignalKind::interrupt())?);
    loop {
        tokio::select! {
            accepted = async { pace.turn().await; mqtt.accept().await } => match accepted {
                Ok((socket, _)) => {
                    pace.taken();
                    let _ = socket.set_nodelay(true); // small packets go at once
                    let device = Arc::new(device::Device::new());
                    node.connected(&device);
                    tokio::spawn(device::serve(node.clone(), device, socket));
                }
                Err(e) => {
                    eprintln!("accepting: {e}");
                    tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                }
            },
            _ = hup.recv() => certificate.iter().for_each(|c| c.reload()),
            _ = term.recv() => break,
            _ = int.recv() => break,
        }
    }
    drop(mqtt);
    node.stop().await;
    Ok(())
}
