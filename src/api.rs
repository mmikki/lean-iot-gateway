//! The HTTP interface: for the back end, and for the other nodes.

use crate::access::{Caller, Right};
use crate::codec::{About, LONGEST_TYPE};
use crate::https::{Connection, Memory};
use crate::node::{Arrived, Down, Node, Outcome, QUESTION};
use crate::store::{self, Decision, Place};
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
    content_type: Option<String>,
    #[serde(default)]
    text: bool,
    expires_s: Option<u32>,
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
            return Err(forbidden(&node, &caller, &[right], &connection)); // and nothing of the batch is sent
        }
        let payload = match (x.payload_b64, x.payload) {
            (Some(b), _) => BASE64_STANDARD.decode(b).map_err(bad)?,
            (None, Some(text)) => text.into_bytes(),
            _ => return Err(bad("no payload")),
        };
        let about = About { content_type: x.content_type, text: x.text, expires_s: x.expires_s };
        if !about.fits() {
            return Err(bad(format!("content_type: at most {LONGEST_TYPE} bytes. expires_s: from 1")));
        }
        Ok(Down { client: x.client, topic, payload, about })
    };
    let messages = orders.into_iter().map(read).collect::<Result<_, _>>()?;
    node.publish(&caller.name, messages).await.map(Json).map_err(failed)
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

fn held(answer: Value, mut memory: Memory) -> Result<Response, Failure> {
    let answer = serde_json::to_vec(&answer).map_err(|e| failed(e.into()))?;
    drop(memory.split(memory.num_permits().saturating_sub(answer.len())));
    Ok(([(CONTENT_TYPE, "application/json")], Bytes::from_owner(Held { answer, _memory: memory })).into_response())
}

async fn messages(
    State(node): App,
    Extension(connection): From,
    Path(client): Path<String>,
    Query(q): Query<HashMap<String, String>>,
) -> Result<Response, Failure> {
    let limit = limit(&q, 20)?;
    let memory = turn(&node, &connection, LONGEST_ANSWER.min(limit as usize * LONGEST_MESSAGE)).await?;
    let rows = node.store.messages(&client, limit, LONGEST_ANSWER as i64).await.map_err(failed)?;
    let row = |(id, topic, payload, at, about)| {
        with(json!({"id": id, "topic": topic, "payload_b64": BASE64_STANDARD.encode::<Vec<u8>>(payload), "at": at}), about)
    };
    held(rows.into_iter().map(row).collect(), memory)
}

/// A message, and what its device said about it.
fn with(mut message: Value, about: About) -> Value {
    if let (Some(m), Ok(Value::Object(more))) = (message.as_object_mut(), serde_json::to_value(about)) {
        m.extend(more);
    }
    message
}

fn limit(q: &HashMap<String, String>, usual: i64) -> Result<i64, Failure> {
    let limit = q.get("limit").map_or(Ok(usual), |x| x.parse()).map_err(bad)?;
    if (1..=MOST as i64).contains(&limit) { Ok(limit) } else { Err(bad(format!("limit: 1 to {MOST}"))) }
}

/// Written as TXID-ID. Nothing: from the beginning.
fn place(text: &str) -> Result<Place, Failure> {
    let wrong = || bad("after: a place from an earlier answer, or `end`");
    if text.is_empty() {
        return Ok((0, 0));
    }
    let (txid, id) = text.split_once('-').ok_or_else(wrong)?;
    if !text.bytes().all(|c| c.is_ascii_digit() || c == b'-') {
        return Err(wrong());
    }
    Ok((txid.parse().map_err(|_| wrong())?, id.parse().map_err(|_| wrong())?))
}

/// What the devices sent, for one service after another: docs/messages.md. Each reads the answers to what it sends.
async fn inbox(
    State(node): App,
    Extension(caller): Who,
    Extension(connection): From,
    Query(q): Query<HashMap<String, String>>,
) -> Result<Response, Failure> {
    let limit = limit(&q, MOST as i64)?;
    let written = |(txid, id): Place| format!("{txid}-{id}");
    let after = match q.get("after").map_or("", String::as_str) {
        "end" => {
            let end = written(node.store.inbox_end().await.map_err(failed)?);
            return Ok(Json(json!({"messages": [], "next": end, "more": false, "missed": false})).into_response());
        }
        text => place(text)?,
    };
    // Whoever may read few topics makes the database look at many messages for one. So that takes as much of its share as a large answer.
    let topics = caller.reads();
    let most = if topics.is_some() { LONGEST_ANSWER } else { LONGEST_ANSWER.min(limit as usize * LONGEST_MESSAGE) };
    let memory = turn(&node, &connection, most).await?;
    let new = node.store.inbox(after, topics.as_deref(), limit, LONGEST_ANSWER as i64).await.map_err(failed)?;
    if new.ahead {
        return Err((
            StatusCode::CONFLICT,
            "this place is from another database. Was this one restored? Then begin at a new place".into(),
        ));
    }
    let message = |m: store::Stored| {
        let payload = BASE64_STANDARD.encode(m.payload);
        with(
            json!({"place": written(m.place), "client": m.client, "topic": m.topic, "payload_b64": payload, "at": m.at}),
            m.about,
        )
    };
    let messages: Vec<Value> = new.messages.into_iter().map(message).collect();
    held(json!({"messages": messages, "next": written(new.next), "more": new.more, "missed": new.missed}), memory)
}

/// Whoever has the files takes the questions, and they are gone: docs/firmware.md.
async fn questions(
    State(node): App,
    Extension(connection): From,
    Query(q): Query<HashMap<String, String>>,
) -> Result<Response, Failure> {
    let limit = limit(&q, MOST as i64)?;
    let memory = turn(&node, &connection, limit as usize * 2 * QUESTION).await?; // before they are taken: or they would be lost
    let taken = node.store.take_questions(limit).await.map_err(failed)?;
    let question =
        |(client, question, at)| json!({"client": client, "question_b64": BASE64_STANDARD.encode::<Vec<u8>>(question), "at": at});
    held(taken.into_iter().map(question).collect(), memory)
}

async fn decisions(State(node): App, Query(q): Query<HashMap<String, String>>) -> Result<Json<Vec<Value>>, Failure> {
    let after = q.get("after").map_or(Ok(0), |x| x.parse()).map_err(bad)?;
    let rows = node.store.decisions(after, limit(&q, MOST as i64)?).await.map_err(failed)?;
    rows.iter().map(|r| serde_json::from_str(r)).collect::<Result<_, _>>().map(Json).map_err(|e| failed(e.into()))
}

async fn client(State(node): App, Path(client): Path<String>) -> Result<Json<Value>, Failure> {
    let owners = node.store.owners(&[&client]).await.map_err(failed)?;
    let (released, blocked, kind) = node.store.about(&client).await.map_err(failed)?;
    Ok(Json(json!({"client": client, "node": owners.get(&client), "released": released, "blocked": blocked, "kind": kind})))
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

/// `service`: for whom. A node from before 31 December 2026 doesn't say it.
async fn deliver(State(node): App, Query(q): Query<HashMap<String, String>>, body: Bytes) -> Result<Json<Vec<Outcome>>, Failure> {
    let body: Vec<Arrived> = parse(body)?;
    let read = |Arrived(client, topic, payload, about)| {
        let payload = hex::decode(payload).map_err(bad)?;
        if about.fits() { Ok(Down { client, topic, payload, about }) } else { Err(bad("content_type or expires_s")) }
    };
    let messages = body.into_iter().map(read).collect::<Result<Vec<_>, Failure>>()?;
    node.deliver(q.get("service").map_or("", String::as_str), &messages).await.map(Json).map_err(failed)
}

async fn taken_over(State(node): App, body: Bytes) -> Result<Json<[u8; 0]>, Failure> {
    node.take_over(&parse::<Vec<Uuid>>(body)?);
    Ok(Json([]))
}

/// `rights`: any of these would do.
fn forbidden(node: &Node, caller: &Caller, rights: &[Right], connection: &Connection) -> Failure {
    let names = rights.iter().map(|r| r.name()).collect::<Vec<_>>();
    node.count("http_forbidden", 1);
    eprintln!("refused: {} has no right to {}, from {}", caller.name, names.join(" or "), connection.from);
    (StatusCode::FORBIDDEN, format!("this needs the right `{}`", names.join("` or `")))
}

/// Many callers send the whole body before they read an answer. If nobody took it, they would see a broken connection instead.
async fn throw_away(mut body: Body, connection: Arc<Connection>) {
    while let Some(Ok(_)) = body.frame().await {}
    connection.took(); // from here on it is idle, and may ask again
}

/// The token, its right, and room in the memory, before anything of the body is read.
async fn check(
    State((node, rights)): State<(Arc<Node>, &'static [Right])>,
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
    if !rights.is_empty() && !rights.iter().any(|&r| caller.may(r)) {
        return forbidden(&node, &caller, rights, &connection).into_response();
    }
    request.extensions_mut().insert(caller);
    let (parts, body) = request.into_parts();
    let longest = if rights == [Right::Node] { LONGEST_FROM_A_NODE } else { LONGEST_REQUEST };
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
    let any = |rights: &'static [Right]| from_fn_with_state((node.clone(), rights), check);
    let decision = |d| async move |State(n): App, Extension(who): Who, Path(c): Path<String>| decide(n, who, c, d).await;
    let many = |d| async move |State(n): App, Extension(who): Who, body: Bytes| decide_many(n, who, body, d).await;
    let ready = async |State(node): App| if node.stopping() { StatusCode::SERVICE_UNAVAILABLE } else { StatusCode::OK };
    Router::new()
        // The right depends on each message's topic.
        .route("/publish", post(publish).route_layer(any(&[])))
        .route("/messages/{client}", get(messages).route_layer(any(&[Right::Read])))
        .route("/clients/{client}", get(client).route_layer(any(&[Right::Observe, Right::Register, Right::Configure])))
        .route("/inbox", get(inbox).route_layer(any(&[Right::Read, Right::Register, Right::Configure, Right::Observe])))
        .route("/firmware/questions", post(questions).route_layer(any(&[Right::Firmware])))
        .route("/decisions", get(decisions).route_layer(any(&[Right::Audit])))
        .route("/stats", get(async |State(n): App| Json(n.stats())).route_layer(any(&[Right::Observe])))
        // What makes a device safer needs less than what gives it more.
        .route("/released/{client}", put(decision(Decision::Release)).route_layer(any(&[Right::Release])))
        .route("/released/{client}", delete(decision(Decision::Hold)).route_layer(any(&[Right::Restrict])))
        .route("/blocked/{client}", put(decision(Decision::ShutOut)).route_layer(any(&[Right::Restrict])))
        .route("/blocked/{client}", delete(decision(Decision::LetIn)).route_layer(any(&[Right::Release])))
        .route("/release", post(many(Decision::Release)).route_layer(any(&[Right::Release])))
        .route("/hold", post(many(Decision::Hold)).route_layer(any(&[Right::Restrict])))
        .route("/shut-out", post(many(Decision::ShutOut)).route_layer(any(&[Right::Restrict])))
        .route("/let-in", post(many(Decision::LetIn)).route_layer(any(&[Right::Release])))
        .route("/kind/{client}/{kind}", put(set_kind).route_layer(any(&[Right::Release])))
        .route("/alarms", get(alarms).route_layer(any(&[Right::Observe])))
        .route("/alarms/close", post(close_alarms).route_layer(any(&[Right::Release])))
        .route("/internal/deliver", post(deliver).route_layer(any(&[Right::Node])))
        .route("/internal/taken-over", post(taken_over).route_layer(any(&[Right::Node])))
        .route("/ready", get(ready)) // for load balancers, which have no token
        .layer(DefaultBodyLimit::disable()) // `check` has one
        .with_state(node)
}
