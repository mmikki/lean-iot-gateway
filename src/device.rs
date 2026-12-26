//! One device's connection, from TLS to its end.

use crate::codec::{self as m, Error};
use crate::node::{Message, Node};
use crate::{proxy_header, tls};
use bytes::BytesMut;
use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, SystemTime};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::Notify;
use tokio::time::{Instant, timeout, timeout_at};
use uuid::Uuid;

const MAX_PACKET: usize = 128 * 1024;
const MAX_KEEPALIVE: u16 = 1200;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_UNSENT: usize = 256 * 1024; // bytes waiting for a slow device; more is dropped
const LAST_WORDS: Duration = Duration::from_secs(5); // to write them to a device that doesn't read

/// What CONNECT said.
struct Identity {
    version: u8,
    client_id: String,
    up: String,
    down: String,
    keepalive: u16,
    max_packet: usize,
}

#[derive(Default)]
struct State {
    unsent: Vec<u8>,
    writing: usize, // bytes the writer has taken and not yet written
    ready: bool,    // the directory has it: messages reach it
    closed: bool,
}

pub struct Device {
    pub epoch: Uuid,
    identity: OnceLock<Identity>,
    certified: OnceLock<String>, // the certificate's serial number, if TLS ends here
    released: AtomicBool,        // as this node last heard. Before it refuses anything, it asks the database
    state: Mutex<State>,
    wake: Notify,    // something to write, or closed
    closing: Notify, // for a writer that is stuck
    decided: Notify, // the directory has it, or it is closed
}

/// Why reading ended.
enum End {
    Over, // the device left, or we have closed it and said why
    Silent,
    Bad(Error),
    Because(u8),
}

impl From<Error> for End {
    fn from(e: Error) -> End {
        End::Bad(e)
    }
}

impl From<std::io::Error> for End {
    fn from(_: std::io::Error) -> End {
        End::Over
    }
}

/// Reads one packet and tells the node, until it is over.
pub async fn serve(node: Arc<Node>, device: Arc<Device>, socket: TcpStream) {
    let from_proxy = socket.peer_addr().is_ok_and(|a| node.proxies.contains(&a.ip()));
    if !node.proxies.is_empty() && !from_proxy {
        node.count("not_from_proxy", 1);
        return node.gone(&device);
    }
    if let Some(acceptor) = &node.tls {
        match timeout(CONNECT_TIMEOUT, acceptor.accept(socket).into_fallible()).await {
            Ok(Ok(stream)) => {
                let name = stream.get_ref().1.peer_certificates().and_then(|c| tls::serial_number(&c[0]));
                if let Some(name) = name {
                    let _ = device.certified.set(name);
                    return talk(node.clone(), device, stream).await;
                }
            }
            Ok(Err((_, mut socket))) => {
                node.count("tls_refused", 1);
                let _ = socket.shutdown().await;
                drain(&mut socket).await; // or the device may see a reset instead of the alert
            }
            Err(_) => {}
        }
        return node.gone(&device);
    }
    talk(node, device, socket).await
}

/// Closing with unread bytes resets the connection, and the device might
/// lose what we last said.
async fn drain(socket: &mut (impl AsyncRead + Unpin)) {
    let mut rest = [0; 1024];
    let _ = timeout(Duration::from_secs(1), async { while socket.read(&mut rest).await.is_ok_and(|n| n > 0) {} }).await;
}

/// MQTT, whether over TLS or not.
async fn talk(node: Arc<Node>, device: Arc<Device>, mut socket: impl AsyncRead + AsyncWrite + Unpin) {
    {
        let (from, to) = tokio::io::split(&mut socket);
        // Two halves of one task: a device that doesn't read can still be heard.
        let writer = device.write_all(to);
        tokio::pin!(writer);
        tokio::select! {
            end = device.read_all(&node, from) => {
                let reason = match end {
                    End::Over => 0,
                    End::Silent => { node.count("timed_out", 1); 0x8D }
                    End::Bad(Error::TooLarge) => 0x95,
                    End::Bad(_) => { node.count("malformed", 1); 0x81 }
                    End::Because(reason) => reason,
                };
                device.close(reason);
                writer.await;
            }
            _ = &mut writer => {}
        }
    }
    drain(&mut socket).await;
    node.gone(&device);
}

/// Waits until `take` finds something whole in the buffer.
async fn next<T>(
    from: &mut (impl AsyncRead + Unpin),
    buffer: &mut BytesMut,
    end: Instant,
    mut take: impl FnMut(&mut BytesMut) -> Result<Option<T>, Error>,
) -> Result<T, End> {
    loop {
        if let Some(x) = take(buffer)? {
            return Ok(x);
        }
        buffer.reserve(2048);
        match timeout_at(end, from.read_buf(buffer)).await {
            Err(_) => return Err(End::Silent),
            Ok(Ok(1..)) => {}
            Ok(_) => return Err(End::Over),
        }
    }
}

impl Device {
    pub fn new() -> Device {
        Device {
            epoch: Uuid::new_v4(),
            identity: OnceLock::new(),
            certified: OnceLock::new(),
            released: AtomicBool::new(false),
            state: Mutex::default(),
            wake: Notify::new(),
            closing: Notify::new(),
            decided: Notify::new(),
        }
    }

    /// Empty until CONNECT.
    pub fn client_id(&self) -> &str {
        self.identity.get().map_or("", |i| &i.client_id)
    }

    pub fn released(&self) -> bool {
        self.released.load(Relaxed)
    }

    pub fn set_released(&self, released: bool) {
        self.released.store(released, Relaxed);
    }

    fn version(&self) -> u8 {
        self.identity.get().map_or(0, |i| i.version)
    }

    async fn read_all(self: &Arc<Self>, node: &Arc<Node>, mut from: impl AsyncRead + Unpin) -> End {
        let Err(end) = self.read_packets(node, &mut from).await;
        end
    }

    async fn read_packets(
        self: &Arc<Self>,
        node: &Arc<Node>,
        from: &mut (impl AsyncRead + Unpin),
    ) -> Result<std::convert::Infallible, End> {
        let mut buffer = BytesMut::new();
        let end = Instant::now() + CONNECT_TIMEOUT;
        let mut certified = self.certified.get().cloned();
        if !node.proxies.is_empty() {
            certified = Some(next(from, &mut buffer, end, proxy_header::take).await?);
        }
        let (first, body) = next(from, &mut buffer, end, |b| m::take_packet(b, MAX_PACKET)).await?;
        if first >> 4 != m::CONNECT {
            return Err(End::Because(0x82));
        }
        let c = match m::read_connect(body) {
            Err(Error::Version) => {
                self.write(&m::packet(m::CONNACK, 0, &[&[0, 1]]));
                return Err(End::Over);
            }
            c => c?,
        };
        let keepalive = if c.keepalive == 0 { MAX_KEEPALIVE } else { c.keepalive.min(MAX_KEEPALIVE) };
        let client_id = match &certified {
            Some(name) if c.client_id.is_empty() => name.clone(),
            _ => c.client_id,
        };
        let wrong_name = certified.is_some_and(|name| name != client_id);
        let bad_name = client_id.is_empty() || client_id.chars().count() > 128 || client_id.contains(['/', '+', '#']);
        let i = self.identity.get_or_init(|| Identity {
            version: c.version,
            up: format!("d2c/{client_id}/"),
            down: format!("c2d/{client_id}/"),
            client_id,
            keepalive,
            max_packet: c.max_packet,
        });
        if wrong_name || bad_name {
            let (v5, v311) = if wrong_name { (0x87, 5) } else { (0x85, 2) };
            self.refuse(v5, v311);
            return Err(End::Over);
        }
        node.arrived(self);
        self.decided.notified().await;
        let silence = Duration::from_secs(keepalive as u64) * 3 / 2;
        loop {
            let (first, body) = next(from, &mut buffer, Instant::now() + silence, |b| m::take_packet(b, MAX_PACKET)).await?;
            if self.state.lock().unwrap().closed {
                return Err(End::Over); // what comes after we closed it doesn't count
            }
            self.packet(node, i, first, body)?;
        }
    }

    fn packet(self: &Arc<Self>, node: &Node, i: &Identity, first: u8, body: bytes::Bytes) -> Result<(), End> {
        match first >> 4 {
            m::PUBLISH => return self.publish(node, i, m::read_publish(first & 15, body, i.version)?),
            m::PINGREQ => self.write(&[m::PINGRESP << 4, 0]),
            m::SUBSCRIBE => {
                // A formality: libraries need the answer. The cloud addresses devices,
                // not topics, so nothing is stored. Another device's topics are refused.
                let no = if i.version == m::V5 { 0x87 } else { 0x80 };
                let (id, filters) = m::read_filters(body, i.version, true)?;
                let codes: Vec<u8> = filters.iter().map(|f| if f.starts_with(&i.down) { 0 } else { no }).collect();
                self.acknowledge(m::SUBACK, id, &codes);
            }
            m::UNSUBSCRIBE => {
                let (id, filters) = m::read_filters(body, i.version, false)?;
                self.acknowledge(m::UNSUBACK, id, &vec![0; if i.version == m::V5 { filters.len() } else { 0 }]);
            }
            m::DISCONNECT => return Err(End::Over),
            _ => return Err(End::Because(0x82)),
        }
        Ok(())
    }

    fn publish(self: &Arc<Self>, node: &Node, i: &Identity, p: m::Publish) -> Result<(), End> {
        if p.qos > node.max_qos {
            return Err(End::Because(0x9B)); // MQTT 3.1.1 can't be told why
        }
        if p.retain && i.version == m::V5 {
            return Err(End::Because(0x9A));
        }
        let (qos, id) = (p.qos, p.packet_id);
        let refused = if !p.topic.starts_with(&i.up) || p.topic.contains(['+', '#']) {
            node.count("up_refused", 1);
            0x87
        } else if !node.store_message(Message { device: self.clone(), publish: p, at: SystemTime::now() }) {
            node.count("up_dropped", 1);
            0x97
        } else {
            return Ok(());
        };
        if qos > 0 {
            self.puback(id, refused);
        }
        Ok(())
    }

    pub fn puback(&self, id: u16, reason: u8) {
        if reason == 0 {
            self.write(&m::packet(m::PUBACK, 0, &[&id.to_be_bytes()]));
        } else if self.version() == m::V5 {
            self.write(&m::packet(m::PUBACK, 0, &[&id.to_be_bytes(), &[reason]]));
        } else {
            self.close(0); // MQTT 3.1.1 has no refusal
        }
    }

    fn acknowledge(&self, kind: u8, id: u16, codes: &[u8]) {
        let properties: &[u8] = if self.version() == m::V5 { &[0] } else { &[] };
        self.write(&m::packet(kind, 0, &[&id.to_be_bytes(), properties, codes]));
    }

    /// The directory has it: from now on messages reach it.
    pub fn accept(&self, max_qos: u8) {
        let Some(i) = self.identity.get() else { return };
        let mut ack = vec![0, 0];
        if i.version == m::V5 {
            let mut props = vec![0x11, 0, 0, 0, 0]; // the session ends with the connection
            props.extend([0x24, max_qos, 0x25, 0]); // no retained messages
            props.push(0x27);
            props.extend((MAX_PACKET as u32).to_be_bytes());
            props.push(0x13);
            props.extend(i.keepalive.to_be_bytes());
            props.extend([0x29, 0, 0x2a, 0]); // no subscription IDs, no shared ones
            ack.push(props.len() as u8);
            ack.extend(props);
        }
        let mut s = self.state.lock().unwrap();
        if !s.closed {
            s.ready = true;
            s.unsent.extend(m::packet(m::CONNACK, 0, &[&ack]));
            self.wake.notify_one();
            self.decided.notify_one();
        }
    }

    pub fn refuse(&self, v5: u8, v311: u8) {
        let body: &[u8] = if self.version() == m::V5 { &[0, v5, 0] } else { &[0, v311] };
        self.write(&m::packet(m::CONNACK, 0, &[body]));
        self.close(0);
    }

    /// "sent" says that the bytes are on their way to the socket, never that they arrived.
    pub fn send(&self, topic: &str, payload: &[u8]) -> &'static str {
        let Some(i) = self.identity.get() else { return "offline" };
        let mut s = self.state.lock().unwrap();
        if s.closed || !s.ready {
            return "offline";
        }
        let data = m::write_publish(topic, payload, i.version);
        if i.max_packet > 0 && data.len() > i.max_packet {
            return "too_large";
        }
        if s.unsent.len() + s.writing + data.len() > MAX_UNSENT {
            return "congested";
        }
        s.unsent.extend(data);
        self.wake.notify_one();
        "sent"
    }

    fn write(&self, data: &[u8]) {
        let mut s = self.state.lock().unwrap();
        if !s.closed {
            s.unsent.extend(data);
            self.wake.notify_one();
        }
    }

    /// Ends it; an MQTT 5 device is told why.
    pub fn close(&self, reason: u8) {
        let mut s = self.state.lock().unwrap();
        if s.closed {
            return;
        }
        s.closed = true;
        if reason != 0 && s.ready && self.version() == m::V5 {
            s.unsent.extend(m::packet(m::DISCONNECT, 0, &[&[reason]]));
        }
        self.wake.notify_one();
        self.closing.notify_one();
        self.decided.notify_one();
    }

    /// Writes what the others leave in `unsent`, until it is closed.
    async fn write_all(&self, mut to: impl AsyncWrite + Unpin) {
        loop {
            let (data, closed) = {
                let mut s = self.state.lock().unwrap();
                let data = std::mem::take(&mut s.unsent);
                s.writing = data.len();
                (data, s.closed)
            };
            if data.is_empty() {
                if closed {
                    let _ = to.shutdown().await;
                    return;
                }
                self.wake.notified().await;
                continue;
            }
            let write = to.write_all(&data);
            tokio::pin!(write);
            let written = if closed {
                timeout(LAST_WORDS, write).await.is_ok_and(|r| r.is_ok())
            } else {
                tokio::select! {
                    biased;
                    r = &mut write => r.is_ok(),
                    _ = self.closing.notified() => timeout(LAST_WORDS, write).await.is_ok_and(|r| r.is_ok()),
                }
            };
            if !written {
                return self.close(0);
            }
        }
    }
}
