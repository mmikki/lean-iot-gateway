//! The HTTP interface: for the back end, and for the other nodes.

use crate::access::{Caller, Right};
use crate::https::{Connection, Memory};
use crate::node::{Down, Node, Outcome};
use crate::store::{self, Decision};
use axum::body::{Body, HttpBody, to_bytes};
use axum::extract::{DefaultBodyLimit, Extension, Path, Query, Request, State};
use axum::http::StatusCode;
use axum::http::header::{AUTHORIZATION, CONNECTION, CONTENT_TYPE, EXPECT, WWW_AUTHENTICATE};
use axum::middleware::{Next, from_fn_with_state};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post, put};
use axum::{Json, Router};
use base64::{Engine, prelude::BASE64_STANDARD};
use bytes::Bytes;
use http_body_util::{BodyExt, LengthLimitError};
use serde::de::{DeserializeOwned, Error as _, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::error::Error;
use std::fmt;
use std::marker::PhantomData;
use std::sync::Arc;
use uuid::Uuid;

type App = State<Arc<Node>>;
type Who = Extension<Arc<Caller>>;
type From = Extension<Arc<Connection>>;
type Failure = (StatusCode, String);

// docs/request-memory.md says why these.
const LONGEST_REQUEST: usize = 8 << 20;
const LONGEST_FROM_A_NODE: usize = 20 << 20; // a batch of 8 MB, with its bytes in hexadecimal
const LONGEST_ANSWER: usize = 4 << 20; // of messages
const LONGEST_MESSAGE: usize = 128 << 10; // that a device can send
const MOST: usize = 1000; // in one request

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

/// A list, read no further than to the first that is too many: 8 MB can hold millions of tiny ones.
struct List<T>(Vec<T>);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for List<T> {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Reader<T>(PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for Reader<T> {
            type Value = List<T>;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("a list")
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut all: A) -> Result<List<T>, A::Error> {
                let mut list = Vec::new();
                while let Some(x) = all.next_element()? {
                    if list.len() == MOST {
                        return Err(A::Error::custom(format!("{MOST} at most")));
                    }
                    list.push(x);
                }
                Ok(List(list))
            }
        }
        d.deserialize_seq(Reader(PhantomData))
    }
}

/// The caller's turn to take so much memory: at once, or after its other calls.
async fn turn(node: &Node, connection: &Connection, bytes: usize) -> Result<Memory, Failure> {
    if let Some(memory) = connection.take(bytes) {
        return Ok(memory);
    }
    node.count("http_waited", 1);
    connection.wait_for(bytes).await.ok_or_else(|| {
        node.count("http_waited_in_vain", 1);
        (StatusCode::SERVICE_UNAVAILABLE, "this service has too much under way. Nothing of this call was done".into())
    })
}

#[derive(Deserialize)]
struct Order {
    client: String,
    topic: String,
    payload: Option<String>,
    payload_b64: Option<String>,
}

async fn publish(
    State(node): App,
    Extension(caller): Who,
    Extension(connection): From,
    body: Bytes,
) -> Result<Json<Vec<Outcome>>, Failure> {
    let List::<Order>(orders) = parse(body)?;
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
        let right = Right::to_send(&x.topic);
        if !caller.may(right) {
            return Err(forbidden(&node, &caller, right, &connection)); // and nothing of the batch is sent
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

/// An answer, and its memory until the last of it is written.
struct Held {
    answer: Vec<u8>,
    _memory: Memory,
}

impl AsRef<[u8]> for Held {
    fn as_ref(&self) -> &[u8] {
        &self.answer
    }
}

async fn messages(
    State(node): App,
    Extension(connection): From,
    Path(client): Path<String>,
    Query(q): Query<HashMap<String, String>>,
) -> Result<Response, Failure> {
    let limit = q.get("limit").map_or(Ok(20), |x| x.parse()).map_err(bad)?;
    if !(1..=1000).contains(&limit) {
        return Err(bad("limit: 1 to 1000"));
    }
    let mut memory = turn(&node, &connection, LONGEST_ANSWER.min(limit as usize * LONGEST_MESSAGE)).await?;
    let rows = node.store.messages(&client, limit, LONGEST_ANSWER as i64).await.map_err(failed)?;
    let row = |(id, topic, payload, at)| json!({"id": id, "topic": topic, "payload_b64": BASE64_STANDARD.encode::<Vec<u8>>(payload), "at": at});
    let answer = serde_json::to_vec(&rows.into_iter().map(row).collect::<Vec<_>>()).map_err(|e| failed(e.into()))?;
    drop(memory.split(memory.num_permits().saturating_sub(answer.len())));
    Ok(([(CONTENT_TYPE, "application/json")], Bytes::from_owner(Held { answer, _memory: memory })).into_response())
}

async fn client(State(node): App, Path(client): Path<String>) -> Result<Json<Value>, Failure> {
    let owners = node.store.owners(&[&client]).await.map_err(failed)?;
    Ok(Json(json!({"client": client, "node": owners.get(&client)})))
}

/// Release, hold, shut out or let in. The database keeps who did it.
async fn decide(node: Arc<Node>, caller: Arc<Caller>, client: String, d: Decision) -> Result<Json<Value>, Failure> {
    if node.store.decide(&caller.name, &[client], d).await.map_err(failed)? != [true] {
        return Err((StatusCode::CONFLICT, "the gateway holds it: close its alarms first".into()));
    }
    Ok(Json(match d {
        Decision::Release | Decision::Hold => json!({"released": d == Decision::Release}),
        Decision::ShutOut | Decision::LetIn => json!({"blocked": d == Decision::ShutOut}),
    }))
}

/// The same for many. An answer for each, in their order.
async fn decide_many(node: Arc<Node>, caller: Arc<Caller>, body: Bytes, d: Decision) -> Result<Json<Vec<Value>>, Failure> {
    let List::<String>(clients) = parse(body)?;
    if clients.iter().any(|c| c.is_empty() || c.contains(['/', '\0'])) {
        return Err(bad("bad client"));
    }
    let done = node.store.decide(&caller.name, &clients, d).await.map_err(failed)?;
    Ok(Json(done.into_iter().map(|done| json!(if done { "done" } else { "alarm" })).collect()))
}

async fn set_kind(
    State(node): App,
    Extension(caller): Who,
    Path((client, kind)): Path<(String, String)>,
) -> Result<Json<Value>, Failure> {
    if !node.store.set_kind(&caller.name, &client, &kind).await.map_err(failed)? {
        return Err((StatusCode::NOT_FOUND, "no such kind".into()));
    }
    Ok(Json(json!({"kind": kind})))
}

async fn alarms(State(node): App) -> Result<Json<Vec<Value>>, Failure> {
    let rows = node.store.alarms(1000).await.map_err(failed)?;
    rows.iter().map(|r| serde_json::from_str(r)).collect::<Result<_, _>>().map(Json).map_err(|e| failed(e.into()))
}

async fn close_alarms(State(node): App, Extension(caller): Who, body: Bytes) -> Result<Json<Vec<bool>>, Failure> {
    let List::<i64>(ids) = parse(body)?;
    let closed = node.store.close_alarms(&caller.name, &ids).await.map_err(failed)?;
    Ok(Json(ids.iter().map(|id| closed.contains(id)).collect()))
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

fn forbidden(node: &Node, caller: &Caller, right: Right, connection: &Connection) -> Failure {
    node.count("http_forbidden", 1);
    eprintln!("refused: {} has no right to {}, from {}", caller.name, right.name(), connection.from);
    (StatusCode::FORBIDDEN, format!("this needs the right `{}`", right.name()))
}

/// Many callers send the whole body before they read an answer. If nobody took it, they would see a broken connection instead.
async fn throw_away(mut body: Body, connection: Arc<Connection>) {
    while let Some(Ok(_)) = body.frame().await {}
    connection.took(); // from here on it is idle, and may ask again
}

/// The token, its right, and room in the memory, before anything of the body is read.
async fn check(
    State((node, right)): State<(Arc<Node>, Option<Right>)>,
    Extension(connection): From,
    mut request: Request,
    next: Next,
) -> Response {
    let token = request.headers().get(AUTHORIZATION).and_then(|h| h.to_str().ok()).and_then(|h| h.strip_prefix("Bearer "));
    let Some(caller) = token.and_then(|t| node.access.find(t)) else {
        node.unauthenticated(connection.from);
        return (StatusCode::UNAUTHORIZED, [(WWW_AUTHENTICATE, "Bearer")], "this needs a token").into_response();
    };
    if !node.connections.admit(&connection, &caller) {
        node.count("http_too_many", 1);
        return (StatusCode::SERVICE_UNAVAILABLE, [(CONNECTION, "close")], "this service has too many connections")
            .into_response();
    }
    if let Some(right) = right
        && !caller.may(right)
    {
        return forbidden(&node, &caller, right, &connection).into_response();
    }
    request.extensions_mut().insert(caller);
    let (parts, body) = request.into_parts();
    let longest = if right == Some(Right::Node) { LONGEST_FROM_A_NODE } else { LONGEST_REQUEST };
    let bytes = body.size_hint().exact().map_or(longest, |n| n as usize); // it needn't say how long it is
    let room = if bytes > longest {
        Err((StatusCode::PAYLOAD_TOO_LARGE, format!("{longest} bytes at most")))
    } else {
        turn(&node, &connection, bytes).await
    };
    let _memory = match room {
        Ok(memory) => memory,
        Err(why) => {
            if !parts.headers.contains_key(EXPECT) {
                tokio::spawn(throw_away(body, connection));
            }
            return why.into_response();
        }
    };
    let body = match to_bytes(body, longest).await {
        Ok(body) => body,
        Err(e) if e.source().is_some_and(|e| e.is::<LengthLimitError>()) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
        Err(e) => return bad(e).into_response(),
    };
    connection.asked();
    next.run(Request::from_parts(parts, body.into())).await
}

/// The back end's side. docs/security.md says why the rights are cut like this.
pub fn api(node: Arc<Node>) -> Router {
    let with = |right| from_fn_with_state((node.clone(), Some(right)), check);
    let decision = |d| async move |State(n): App, Extension(who): Who, Path(c): Path<String>| decide(n, who, c, d).await;
    let many = |d| async move |State(n): App, Extension(who): Who, body: Bytes| decide_many(n, who, body, d).await;
    let ready = async |State(node): App| if node.stopping() { StatusCode::SERVICE_UNAVAILABLE } else { StatusCode::OK };
    Router::new()
        // The right depends on each message's topic.
        .route("/publish", post(publish).route_layer(from_fn_with_state((node.clone(), None), check)))
        .route("/messages/{client}", get(messages).route_layer(with(Right::Read)))
        .route("/clients/{client}", get(client).route_layer(with(Right::Observe)))
        .route("/stats", get(async |State(n): App| Json(n.stats())).route_layer(with(Right::Observe)))
        // What makes a device safer needs less than what gives it more.
        .route("/released/{client}", put(decision(Decision::Release)).route_layer(with(Right::Release)))
        .route("/released/{client}", delete(decision(Decision::Hold)).route_layer(with(Right::Restrict)))
        .route("/blocked/{client}", put(decision(Decision::ShutOut)).route_layer(with(Right::Restrict)))
        .route("/blocked/{client}", delete(decision(Decision::LetIn)).route_layer(with(Right::Release)))
        .route("/release", post(many(Decision::Release)).route_layer(with(Right::Release)))
        .route("/hold", post(many(Decision::Hold)).route_layer(with(Right::Restrict)))
        .route("/shut-out", post(many(Decision::ShutOut)).route_layer(with(Right::Restrict)))
        .route("/let-in", post(many(Decision::LetIn)).route_layer(with(Right::Release)))
        .route("/kind/{client}/{kind}", put(set_kind).route_layer(with(Right::Release)))
        .route("/alarms", get(alarms).route_layer(with(Right::Observe)))
        .route("/alarms/close", post(close_alarms).route_layer(with(Right::Release)))
        .route("/internal/deliver", post(deliver).route_layer(with(Right::Node)))
        .route("/internal/taken-over", post(taken_over).route_layer(with(Right::Node)))
        .route("/ready", get(ready)) // for load balancers, which have no token
        .layer(DefaultBodyLimit::disable()) // `check` has one
        .with_state(node)
}
