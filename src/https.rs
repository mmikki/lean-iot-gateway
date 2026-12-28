//! The port for services and other nodes: how many connections there may be, for how long (docs/https-port.md says why), and how
//! much memory their calls may take (docs/request-memory.md).
//! They prove themselves with a token (src/access.rs).

use crate::access::{Caller, Right};
use crate::node::Node;
use axum::Router;
use hyper::body::Incoming;
use hyper::server::conn::http1;
use hyper::service::{Service, service_fn};
use hyper_util::{rt::TokioIo, service::TowerToHyperService};
use std::collections::{BTreeMap, HashMap};
use std::io::{IoSlice, Result};
use std::net::IpAddr;
use std::pin::Pin;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock};
use std::task::{Context, Poll};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, watch};
use tokio::time::{Instant, sleep, sleep_until, timeout};
use tokio_rustls::TlsAcceptor;

/// Connections that owe a token. One more, and the oldest goes: if the new ones waited, a few strangers would shut everybody out.
pub const STRANGERS: usize = 500;
/// Connections of one service. Nodes have no limit: they share a name, and one that is refused can't deliver.
pub const EACH_SERVICE: usize = 100;
/// What the requests and answers of one service may have at once, in bytes, and those of all nodes together. More waits.
pub const FOR_A_SERVICE: usize = 16 << 20;
pub const FOR_THE_NODES: usize = 128 << 20;
const TO_GET_A_TURN: Duration = Duration::from_secs(30);
const NODES_TURN: Duration = Duration::from_secs(1); // the other node waits no longer: PEER_TIMEOUT in src/node.rs
const TO_SHOW_A_TOKEN: Duration = Duration::from_secs(10);
const TO_ASK: Duration = Duration::from_secs(30); // from the first byte of a request to its last
const TO_READ_ON: Duration = Duration::from_secs(30); // from one part of an answer to the next
const IDLE: Duration = Duration::from_secs(120); // longer than the 90 s that the other nodes keep one
const LONGEST_HEADER: usize = 64 << 10;

#[derive(Clone, Copy, PartialEq)]
enum Doing {
    Nothing { answered: bool }, // without a token so far
    Asking,
    Waiting, // for our answer
    Reading, // the answer, or idle after it
}

#[derive(Clone, Copy)]
struct Clock {
    doing: Doing,
    stuck: bool, // nobody takes what we write
    end: Option<Instant>,
}

pub struct Connection {
    number: u64,
    pub from: IpAddr,
    service: OnceLock<String>,
    share: OnceLock<Share>,
    clock: watch::Sender<Clock>,
}

/// The memory that a service, or all nodes, may take: a permit for each byte.
#[derive(Clone)]
struct Share {
    free: Arc<Semaphore>,
    size: usize,
    patience: Duration,
}

impl Share {
    fn new(size: usize, patience: Duration) -> Share {
        Share { free: Arc::new(Semaphore::new(size)), size, patience }
    }
}

/// Part of a share, until it is dropped.
pub type Memory = OwnedSemaphorePermit;

impl Connection {
    fn set(&self, doing: Doing, time: Option<Duration>) {
        self.clock.send_replace(Clock { doing, stuck: false, end: time.map(|t| Instant::now() + t) });
    }

    fn has_token(&self) -> bool {
        !matches!(self.clock.borrow().doing, Doing::Nothing { .. })
    }

    /// The whole request is here. What we do with it has time limits of its own.
    pub fn asked(&self) {
        self.set(Doing::Waiting, None);
    }

    /// So many bytes of its share, if they are free and nobody waits. No bytes are always free.
    pub fn take(&self, bytes: usize) -> Option<Memory> {
        let share = self.share.get()?;
        share.free.clone().try_acquire_many_owned(bytes.min(share.size) as u32).ok()
    }

    /// The same, after those that came before. None if it takes too long.
    pub async fn wait_for(&self, bytes: usize) -> Option<Memory> {
        let (share, doing) = (self.share.get()?, self.clock.borrow().doing);
        self.set(Doing::Waiting, None);
        let turn = timeout(share.patience, share.free.clone().acquire_many_owned(bytes.min(share.size) as u32)).await;
        self.set(doing, (doing == Doing::Asking).then_some(TO_ASK)); // the rest of the request comes only now
        turn.ok()?.ok()
    }

    /// Something came from it.
    fn sent(&self) {
        if self.clock.borrow().doing == Doing::Reading {
            self.set(Doing::Asking, Some(TO_ASK));
        }
    }

    /// It took something of an answer.
    pub fn took(&self) {
        if self.has_token() {
            self.set(Doing::Reading, Some(IDLE));
        } else {
            self.clock.send_modify(|c| c.doing = Doing::Nothing { answered: true }); // and no more time for it
        }
    }

    /// It takes nothing at the moment.
    pub fn stuck(&self) {
        if self.has_token() && !self.clock.borrow().stuck {
            self.clock.send_modify(|c| (c.stuck, c.end) = (true, Some(Instant::now() + TO_READ_ON)));
        }
    }

    /// Until its time is up.
    pub async fn overdue(&self) {
        let mut clock = self.clock.subscribe();
        loop {
            let end = clock.borrow_and_update().end;
            tokio::select! {
                _ = async { sleep_until(end.unwrap()).await }, if end.is_some() => return,
                _ = clock.changed() => {}
            }
        }
    }
}

struct Lists {
    last: u64,
    open: usize,
    strangers: BTreeMap<u64, Arc<Connection>>, // the oldest first
    services: HashMap<String, (usize, Share)>, // their connections
    nodes: Share,
}

pub struct Connections(Mutex<Lists>);

impl Default for Connections {
    fn default() -> Connections {
        let nodes = Share::new(FOR_THE_NODES, NODES_TURN);
        Connections(Mutex::new(Lists { last: 0, open: 0, strangers: BTreeMap::new(), services: HashMap::new(), nodes }))
    }
}

impl Connections {
    fn lists(&self) -> MutexGuard<'_, Lists> {
        self.0.lock().unwrap()
    }

    pub fn open(&self) -> usize {
        self.lists().open
    }

    pub fn enter(&self, from: IpAddr) -> Arc<Connection> {
        let mut l = self.lists();
        l.last += 1;
        l.open += 1;
        let (doing, end) = (Doing::Nothing { answered: false }, Some(Instant::now() + TO_SHOW_A_TOKEN));
        let clock = watch::Sender::new(Clock { doing, stuck: false, end });
        let new = Arc::new(Connection { number: l.last, from, service: OnceLock::new(), share: OnceLock::new(), clock });
        if l.strangers.len() >= STRANGERS
            && let Some((_, oldest)) = l.strangers.pop_first()
        {
            oldest.set(Doing::Nothing { answered: false }, Some(Duration::ZERO));
        }
        l.strangers.insert(new.number, new.clone());
        new
    }

    /// It has shown a valid token. False if its service has too many connections already.
    pub fn admit(&self, c: &Connection, caller: &Caller) -> bool {
        let mut l = self.lists();
        if c.has_token() {
            return true;
        }
        if caller.may(Right::Node) {
            let _ = c.share.set(l.nodes.clone());
        } else {
            let n = l.services.get(&caller.name).map_or(0, |s| s.0);
            if n >= EACH_SERVICE || !l.strangers.contains_key(&c.number) {
                return false; // or it was the oldest just now, and is closing
            }
            let (n, share) =
                l.services.entry(caller.name.clone()).or_insert_with(|| (0, Share::new(FOR_A_SERVICE, TO_GET_A_TURN)));
            *n += 1;
            let _ = c.share.set(share.clone());
            let _ = c.service.set(caller.name.clone());
        }
        l.strangers.remove(&c.number);
        c.set(Doing::Asking, Some(TO_ASK));
        true
    }

    pub fn leave(&self, c: &Connection) {
        let mut l = self.lists();
        l.open -= 1;
        l.strangers.remove(&c.number);
        if let Some(service) = c.service.get()
            && let Some((n, _)) = l.services.get_mut(service)
        {
            *n -= 1;
            if *n == 0 {
                l.services.remove(service);
            }
        }
    }
}

/// Tells the connection's clock what moves. Inside the TLS, so that only what the caller says counts.
struct Watched<S>(S, Arc<Connection>);

impl<S> Watched<S> {
    fn wrote(&self, result: Poll<Result<usize>>) -> Poll<Result<usize>> {
        match result {
            Poll::Ready(Ok(1..)) => self.1.took(),
            Poll::Ready(_) => {}
            Poll::Pending => self.1.stuck(),
        }
        result
    }
}

impl<S: AsyncRead + Unpin> AsyncRead for Watched<S> {
    fn poll_read(mut self: Pin<&mut Self>, cx: &mut Context<'_>, buffer: &mut ReadBuf<'_>) -> Poll<Result<()>> {
        let before = buffer.filled().len();
        let result = Pin::new(&mut self.0).poll_read(cx, buffer);
        if buffer.filled().len() > before {
            self.1.sent();
        }
        result
    }
}

impl<S: AsyncWrite + Unpin> AsyncWrite for Watched<S> {
    fn poll_write(mut self: Pin<&mut Self>, cx: &mut Context<'_>, data: &[u8]) -> Poll<Result<usize>> {
        let result = Pin::new(&mut self.0).poll_write(cx, data);
        self.wrote(result)
    }
    fn poll_write_vectored(mut self: Pin<&mut Self>, cx: &mut Context<'_>, data: &[IoSlice<'_>]) -> Poll<Result<usize>> {
        let result = Pin::new(&mut self.0).poll_write_vectored(cx, data);
        self.wrote(result)
    }
    fn is_write_vectored(&self) -> bool {
        self.0.is_write_vectored()
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Result<()>> {
        let result = Pin::new(&mut self.0).poll_flush(cx);
        if result.is_pending() {
            self.1.stuck();
        } else if self.1.clock.borrow().stuck {
            self.1.took();
        }
        result
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Result<()>> {
        Pin::new(&mut self.0).poll_shutdown(cx)
    }
}

async fn talk(stream: impl AsyncRead + AsyncWrite + Unpin, c: Arc<Connection>, api: Router) {
    let api = TowerToHyperService::new(api);
    let stream = TokioIo::new(Watched(stream, c.clone()));
    let service = service_fn(move |mut request: hyper::Request<Incoming>| {
        request.extensions_mut().insert(c.clone()); // for `check` in src/api.rs
        api.call(request)
    });
    let _ = http1::Builder::new().max_buf_size(LONGEST_HEADER).serve_connection(stream, service).await;
}

async fn serve_one(socket: TcpStream, tls: Option<TlsAcceptor>, c: Arc<Connection>, node: Arc<Node>, api: Router) {
    let _ = socket.set_nodelay(true);
    let work = async {
        match tls {
            None => talk(socket, c.clone(), api).await,
            Some(tls) => {
                if let Ok(stream) = tls.accept(socket).await {
                    talk(stream, c.clone(), api).await;
                }
            }
        }
    };
    let late = tokio::select! { _ = work => false, _ = c.overdue() => true };
    node.connections.leave(&c);
    // A load balancer may ask `/ready` and stay: that is no stranger.
    if late && c.clock.borrow().doing == (Doing::Nothing { answered: false }) {
        node.count("http_no_token", 1);
    }
}

pub async fn serve(tcp: TcpListener, tls: Option<TlsAcceptor>, node: Arc<Node>, api: Router) {
    loop {
        match tcp.accept().await {
            Ok((socket, from)) => {
                let c = node.connections.enter(from.ip());
                tokio::spawn(serve_one(socket, tls.clone(), c, node.clone(), api.clone()));
            }
            Err(e) => {
                node.cannot_accept(&e);
                sleep(Duration::from_millis(50)).await;
            }
        }
    }
}
