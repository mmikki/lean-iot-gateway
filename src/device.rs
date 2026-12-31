//! One device's connection, from TLS to its end.

use crate::codec::{self as m, Error};
use crate::door::Newcomer;
use crate::limits::{self, Limits, Meter, Sent, may_send};
use crate::node::Node;
use crate::tls;
use bytes::{Bytes, BytesMut};
use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::{Notify, OwnedSemaphorePermit, Semaphore};
use tokio::time::{Instant, sleep, timeout, timeout_at};
use uuid::Uuid;

const MAX_PACKET: usize = 128 * 1024;
const MAX_KEEPALIVE: u16 = 1200;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
// Bytes waiting for a device that doesn't read, by accident or as an attack. docs/slow-devices.md says why these.
const MAX_UNSENT: usize = 256 * 1024; // for one; more is dropped
const OWN: usize = 8 * 1024; // it always has these. The rest comes from what all share
pub const SHARED: usize = 64 << 20;
const LONGEST_WILL: usize = 1024; // with its topic. The database keeps one for each device that is connected
const LAST_WORDS: Duration = Duration::from_secs(5); // to write them to a device that doesn't read
const ARRIVED: Duration = Duration::from_secs(30); // to read what a device sent before it closed, if it is slowed down

/// What CONNECT said.
struct Identity {
    version: u8,
    client_id: String,
    up: String,
    down: String,
    keepalive: u16,
    max_packet: usize,
}

impl Identity {
    /// It may publish only below its own d2c/{serial}/.
    fn owns(&self, topic: &str) -> bool {
        topic.starts_with(&self.up) && !topic.contains(['+', '#'])
    }
}

fn kind_of(topic: &str) -> Sent {
    match topic {
        "fw/get" => Sent::Firmware,
        "health" => Sent::Health,
        topic if may_send(topic) => Sent::Control,
        _ => Sent::Other,
    }
}

#[derive(Default)]
struct State {
    unsent: Vec<u8>,
    writing: usize,                     // bytes the writer has taken and not yet written
    answers: [usize; 2],                // how much of these two is our answers to what it sent
    room: Option<OwnedSemaphorePermit>, // for what is more than its own
    ready: bool,                        // the directory has it: messages reach it
    deaf: bool,                         // it takes nothing more. What it sent before that still counts
    closed: bool,
}

impl State {
    /// Takes from what all share what so many bytes need, or gives back what they don't.
    fn fit(&mut self, bytes: usize, shared: &Arc<Semaphore>) -> bool {
        let (needs, has) = (bytes.saturating_sub(OWN), self.room.as_ref().map_or(0, |r| r.num_permits()));
        if needs <= has {
            drop(self.room.as_mut().and_then(|r| r.split(has - needs)));
            return true;
        }
        let Ok(more) = shared.clone().try_acquire_many_owned((needs - has) as u32) else { return false };
        match &mut self.room {
            Some(room) => room.merge(more),
            None => self.room = Some(more),
        }
        true
    }
}

pub struct Device {
    pub epoch: Uuid,
    newcomer: Arc<Newcomer>,
    identity: OnceLock<Identity>,
    certified: OnceLock<String>,            // the certificate's serial number, if TLS ends here
    released: AtomicBool,                   // as this node last heard. Before it refuses anything, it asks the database
    pub meter: OnceLock<Arc<Mutex<Meter>>>, // from CONNECT on, the same for its next connection
    limits: Mutex<Option<Arc<Limits>>>,
    state: Mutex<State>,
    will: Mutex<Option<m::Will>>, // on its way to the database
    leaves_will: AtomicBool,      // it is there, and is to be said when the device is gone
    shared: Arc<Semaphore>,       // bytes free for all devices
    wake: Notify,                 // something to write, or closed
    taken: Notify,                // it took what was written
    closing: Notify,              // for a writer that is stuck
    decided: Notify,              // the directory has it, or it is closed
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
    let newcomer = device.newcomer.clone();
    tokio::select! {
        _ = shake_hands(node.clone(), device.clone(), socket) => {}
        _ = newcomer.closed() => {} // somebody else needs its place. Never once it is connected
    }
    node.door.leave(&newcomer);
    node.gone(&device);
    device.forget();
}

async fn shake_hands(node: Arc<Node>, device: Arc<Device>, socket: TcpStream) {
    if let Some(acceptor) = &node.tls {
        let handshake = async {
            // One that says nothing takes no turn.
            if matches!(socket.peek(&mut [0]).await, Ok(1..)) {
                node.door.turn(&device.newcomer).await;
            }
            acceptor.accept(socket).into_fallible().await
        };
        match timeout(CONNECT_TIMEOUT, handshake).await {
            Ok(Ok(stream)) => {
                let name = stream.get_ref().1.peer_certificates().and_then(|c| tls::serial_number(&c[0]));
                if let Some(name) = name {
                    let _ = device.certified.set(name);
                    talk(node.clone(), device, stream).await;
                }
            }
            Ok(Err((_, mut socket))) => {
                node.count("tls_refused", 1);
                let _ = socket.shutdown().await;
                drain(&mut socket).await; // or the device may see a reset instead of the alert
            }
            Err(_) => {}
        }
    } else {
        talk(node, device, socket).await;
    }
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
        let reader = device.read_all(&node, from);
        tokio::pin!(writer, reader);
        tokio::select! {
            end = &mut reader => {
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
            _ = &mut writer => {
                if device.deaf() {
                    // It has closed. Perhaps it said goodbye before that, or sent messages that we haven't read yet.
                    tokio::select! {
                        _ = timeout(ARRIVED, &mut reader) => {}
                        _ = device.closing.notified() => {} // it is back, or the node stops
                    }
                }
            }
        }
    }
    drain(&mut socket).await;
}

/// Nothing is read meanwhile, so the device has to wait too. A sleep of zero isn't free: it takes until the next millisecond.
async fn pause(wait: Duration) {
    if !wait.is_zero() {
        sleep(wait).await;
    }
}

/// Waits until a whole packet is in the buffer.
async fn next(from: &mut (impl AsyncRead + Unpin), buffer: &mut BytesMut, end: Instant) -> Result<(u8, Bytes), End> {
    loop {
        if let Some(x) = m::take_packet(buffer, MAX_PACKET)? {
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
    pub fn new(newcomer: Arc<Newcomer>, shared: Arc<Semaphore>) -> Device {
        Device {
            epoch: Uuid::new_v4(),
            newcomer,
            identity: OnceLock::new(),
            certified: OnceLock::new(),
            released: AtomicBool::new(false),
            meter: OnceLock::new(),
            limits: Mutex::default(),
            state: Mutex::default(),
            will: Mutex::default(),
            leaves_will: AtomicBool::new(false),
            shared,
            wake: Notify::new(),
            taken: Notify::new(),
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

    pub fn closed(&self) -> bool {
        self.state.lock().unwrap().closed
    }

    fn deaf(&self) -> bool {
        self.state.lock().unwrap().deaf
    }

    pub fn set_released(&self, released: bool) {
        self.released.store(released, Relaxed);
        if let Some(meter) = self.meter.get() {
            meter.lock().unwrap().set_released(released);
        }
    }

    pub fn take_will(&self) -> Option<m::Will> {
        self.will.lock().unwrap().take()
    }

    pub fn leaves_will(&self) -> bool {
        self.leaves_will.load(Relaxed)
    }

    pub fn limits(&self) -> Option<Arc<Limits>> {
        self.limits.lock().unwrap().clone()
    }

    pub fn set_limits(&self, limits: Arc<Limits>) {
        *self.limits.lock().unwrap() = Some(limits);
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
        let certified = self.certified.get().cloned();
        let (first, body) = next(from, &mut buffer, end).await?;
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
        node.door.leave(&self.newcomer);
        let will = c.will.and_then(|w| self.keep_will(node, i, w));
        node.arrived(self);
        self.decided.notified().await;
        if let Some((size, topic)) = will {
            // Whoever connects again and again would fill the database with them. Now, because its limits are known only now.
            let (wait, drop) = node.sent(self, size, kind_of(limits::below(&topic)), &topic);
            if drop {
                self.leaves_will.store(false, Relaxed);
            }
            pause(wait).await;
        }
        let silence = Duration::from_secs(keepalive as u64) * 3 / 2;
        loop {
            let (first, body) = next(from, &mut buffer, Instant::now() + silence).await?;
            if self.state.lock().unwrap().closed {
                return Err(End::Over); // what comes after we closed it doesn't count
            }
            self.packet(node, i, first, body).await?;
            // Whoever asks and doesn't take our answers has to wait too, or they would fill the memory.
            if timeout(silence, self.answers_taken()).await.is_err() {
                node.count("answers_not_taken", 1);
                return Err(End::Because(0x8D));
            }
        }
    }

    /// Returns its size and topic. One that can't be is left out, and the device may connect: refused, it might stay away for hours.
    fn keep_will(&self, node: &Node, i: &Identity, mut will: m::Will) -> Option<(usize, String)> {
        let size = will.topic.len() + will.payload.len();
        if !i.owns(&will.topic) || kind_of(limits::below(&will.topic)) == Sent::Firmware || size > LONGEST_WILL {
            node.count("wills_refused", 1);
            return None;
        }
        node.shorten(&mut will.about);
        will.payload = Bytes::copy_from_slice(&will.payload); // or it keeps the whole block that it was read into
        let topic = will.topic.clone();
        *self.will.lock().unwrap() = Some(will);
        self.leaves_will.store(true, Relaxed);
        Some((size, topic))
    }

    async fn answers_taken(&self) {
        while {
            let s = self.state.lock().unwrap();
            !s.closed && s.answers[0] + s.answers[1] > OWN
        } {
            self.taken.notified().await;
        }
    }

    /// It is gone. A message of it that waits for the database keeps this, but not what it didn't read.
    fn forget(&self) {
        *self.state.lock().unwrap() = State { closed: true, ..State::default() };
    }

    async fn packet(self: &Arc<Self>, node: &Node, i: &Identity, first: u8, body: Bytes) -> Result<(), End> {
        let size = body.len();
        if first >> 4 == m::PUBLISH {
            let p = m::read_publish(first & 15, body, i.version)?;
            let what = kind_of(p.topic.strip_prefix(&i.up).unwrap_or_default());
            let (wait, drop) = node.sent(self, size, what, &p.topic);
            if what == Sent::Firmware && p.qos <= node.max_qos && !p.retain {
                node.ask(self, p, drop).await;
            } else {
                self.publish(node, i, p, drop).await?;
            }
            pause(wait).await;
            return Ok(());
        }
        let (wait, _) = node.sent(self, size, Sent::Other, "");
        match first >> 4 {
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
            m::DISCONNECT => {
                // A goodbye, unless it gives another reason than the usual one: MQTT 5 has one just to ask for the will.
                if i.version != m::V5 || body.first().is_none_or(|&reason| reason == 0) {
                    self.leaves_will.store(false, Relaxed);
                }
                return Err(End::Over);
            }
            _ => return Err(End::Because(0x82)),
        }
        pause(wait).await;
        Ok(())
    }

    async fn publish(self: &Arc<Self>, node: &Node, i: &Identity, p: m::Publish, drop: bool) -> Result<(), End> {
        if p.qos > node.max_qos {
            return Err(End::Because(0x9B)); // MQTT 3.1.1 can't be told why
        }
        if p.retain && i.version == m::V5 {
            return Err(End::Because(0x9A));
        }
        if i.owns(&p.topic) {
            node.store_message(self, p, drop).await;
            return Ok(());
        }
        node.count("up_refused", 1);
        if p.qos > 0 {
            self.puback(p.packet_id, 0x87);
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
        if !s.closed && !s.deaf {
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
    pub fn send(&self, topic: &str, about: &m::About, payload: &[u8]) -> &'static str {
        let Some(i) = self.identity.get() else { return "offline" };
        let mut s = self.state.lock().unwrap();
        if s.closed || !s.ready {
            return "offline";
        }
        let data = m::write_publish(topic, about, payload, i.version);
        if i.max_packet > 0 && data.len() > i.max_packet {
            return "too_large";
        }
        let bytes = s.unsent.len() + s.writing + data.len();
        if bytes > MAX_UNSENT || !s.fit(bytes, &self.shared) {
            return "congested";
        }
        s.unsent.extend(data);
        self.wake.notify_one();
        "sent"
    }

    /// An answer. It is never dropped, so answers_taken() keeps them few.
    fn write(&self, data: &[u8]) {
        let mut s = self.state.lock().unwrap();
        if !s.closed && !s.deaf {
            s.unsent.extend(data);
            s.answers[0] += data.len();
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
                s.answers = [0, s.answers[0]];
                s.fit(data.len(), &self.shared); // what was written before is gone
                (data, s.closed)
            };
            self.taken.notify_one();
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
                return self.deafen();
            }
        }
    }

    /// Nothing can be written any more. Messages for it are refused from now on, and nobody waits until it takes our answers.
    fn deafen(&self) {
        let mut s = self.state.lock().unwrap();
        if !s.closed {
            *s = State { deaf: true, ..State::default() };
        }
        self.taken.notify_one();
    }
}
