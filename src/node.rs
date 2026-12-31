//! One gateway node: its devices, and the ways to the database and the other
//! nodes.

use crate::access::Access;
use crate::codec::{About, LONGEST_TYPE, Publish};
use crate::device::{Device, SHARED};
use crate::door::Door;
use crate::https::Connections;
use crate::limits::{self, Alarm, Limits, Meter, Sending, Sent, Taken, What};
use crate::store::{Lost, Raised, Registered, Result, Store, until_done, why};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::Request;
use hyper::header::AUTHORIZATION;
use hyper_rustls::HttpsConnector;
use hyper_util::client::legacy::{Client, connect::HttpConnector};
use hyper_util::rt::TokioExecutor;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::net::IpAddr;
use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime};
use tokio::sync::{Notify, OwnedSemaphorePermit, Semaphore};
use tokio::time::{sleep, timeout};
use tokio_rustls::TlsAcceptor;
use uuid::Uuid;

const BATCH: usize = 5_000; // messages stored at once
const BATCH_BYTES: usize = 8 << 20; // so that a slow database gets them done before its time limit
pub const QUESTION: usize = 1024; // bytes: ten times what a question for firmware takes
const OVERHEAD: usize = 256; // what a message takes besides its topic and payload
const PEER_TIMEOUT: Duration = Duration::from_secs(1); // a node this slow is as good as gone, and everyone waits for it
const PEER_AVOID: Duration = Duration::from_secs(6);

pub struct Message {
    pub device: Arc<Device>,
    pub publish: Publish,
    pub at: SystemTime,
    fate: Fate,
    room: OwnedSemaphorePermit, // in the buffer, free again when the message is stored
}

#[derive(Clone, Copy, PartialEq)]
enum Fate {
    Store, // unless the device is held
    Drop,  // a held device has sent too much even of what it may
    Asked, // a question for firmware, which goes another way: only to be acknowledged
}

impl Message {
    /// Not one that every device may send. Its topic is d2c/{serial}/..., which src/device.rs has checked.
    fn needs_release(&self) -> bool {
        !limits::may_send(limits::below(&self.publish.topic))
    }
}

pub struct Down {
    pub client: String,
    pub topic: String,
    pub payload: Vec<u8>,
    pub about: About,
}

/// A message on its way to another node: a list, with its bytes in hexadecimal. `about` only where there is something to say. So a node
/// from before 30 December 2026 can read the others.
#[derive(Serialize)]
#[serde(untagged)]
enum Passed<'a> {
    Alone(&'a str, &'a str, String),
    With(&'a str, &'a str, String, &'a About),
}

/// The same, as it arrives.
#[derive(Deserialize)]
pub struct Arrived(pub String, pub String, pub String, #[serde(default)] pub About);

pub type Outcome = Cow<'static, str>;
const TOO_MANY: Outcome = Cow::Borrowed("too_many"); // the service has sent its share

#[derive(Default)]
struct State {
    sockets: HashMap<Uuid, Arc<Device>>,
    devices: HashMap<String, Arc<Device>>, // by client ID, those the directory has
    epochs: HashMap<Uuid, Arc<Device>>,    // every one the directory has or is getting
    arrivals: HashMap<String, Arc<Device>>,
    departures: HashMap<Uuid, String>,
    waiting: VecDeque<Message>,
    lost: VecDeque<(u64, Lost)>, // devices with a will, and how many messages must be stored before it
    losing: usize,
    stored: u64,                                      // messages, since the start, or dropped on purpose
    storing: usize,                                   // taken from `waiting`, not yet stored
    questions: BTreeMap<String, (Bytes, SystemTime)>, // for firmware, by client ID, and when they came. Not yet in the database
    counts: BTreeMap<&'static str, usize>,
    complaints: HashMap<&'static str, (Option<Instant>, usize)>, // when each was last written, and how many weren't since
    silent: HashMap<String, Instant>,                            // nodes that didn't answer, and until when to leave them alone
    stopping: bool,
    kinds: HashMap<String, Arc<Limits>>,
    meters: HashMap<String, Arc<Mutex<Meter>>>, // by client ID, also of those that are gone since today
    alarms: Vec<Raised>,                        // not yet in the database
}

pub struct Settings {
    pub url: String, // where the other nodes find this one
    pub max_qos: u8,
    pub buffer_size: usize,
    pub tls: Option<TlsAcceptor>,
    pub peers: HttpsConnector<HttpConnector>,
    pub access: Access,
    pub door: Door,
}

pub struct Node {
    id: Uuid, // new for each process: a restarted node is another node
    pub store: Store,
    url: String,
    pub max_qos: u8,
    pub tls: Option<TlsAcceptor>,
    pub access: Access,
    pub door: Door,
    pub connections: Connections, // of services and other nodes
    http: Client<HttpsConnector<HttpConnector>, Full<Bytes>>,
    state: Mutex<State>,
    /// Never locked while `state` is, nor the other way round.
    sending: Mutex<Sending>,
    buffer: Arc<Semaphore>, // bytes free for messages that wait for the database
    buffer_size: usize,
    pub down: Arc<Semaphore>, // bytes free for messages that wait for devices
    wake_store: Notify,
    wake_questions: Notify,
    wake_directory: Notify,
    wake_lost: Notify,
    wake_alarms: Notify,
    reaping: AtomicBool,
}

/// Since 1970, UTC.
fn today() -> u64 {
    SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).map_or(0, |t| t.as_secs() / 86400)
}

fn is(entry: Option<&Arc<Device>>, device: &Arc<Device>) -> bool {
    entry.is_some_and(|d| Arc::ptr_eq(d, device))
}

impl Node {
    pub fn new(store: Store, settings: Settings) -> Node {
        let Settings { url, max_qos, buffer_size, tls, peers, access, door } = settings;
        let http = Client::builder(TokioExecutor::new()).build(peers);
        let (state, wake_store, wake_questions, wake_directory, wake_lost, wake_alarms) = Default::default();
        let buffer = Arc::new(Semaphore::new(buffer_size));
        let id = Uuid::new_v4();
        Node {
            id,
            store,
            url,
            max_qos,
            tls,
            access,
            door,
            connections: Connections::default(),
            http,
            state,
            sending: Mutex::default(),
            buffer,
            buffer_size,
            down: Arc::new(Semaphore::new(SHARED)),
            wake_store,
            wake_questions,
            wake_directory,
            wake_lost,
            wake_alarms,
            reaping: AtomicBool::new(false),
        }
    }

    pub async fn start(self: &Arc<Self>) -> Result<()> {
        self.state().kinds = self.store.kinds().await?;
        let shares = self.store.shares().await?;
        self.sending().set(shares);
        self.store.join(self.id, &self.url).await?;
        tokio::spawn(self.clone().storing());
        tokio::spawn(self.clone().asking());
        tokio::spawn(self.clone().raising());
        tokio::spawn(self.clone().watching());
        tokio::spawn(self.clone().directory());
        tokio::spawn(self.clone().losing());
        tokio::spawn(self.clone().heartbeat());
        tokio::spawn(self.clone().days());
        Ok(())
    }

    /// The parts are made a week ahead, so it may fail for days before a message can't be stored.
    async fn days(self: Arc<Self>) {
        loop {
            let problem = match self.store.message_days().await {
                Ok(0) => {
                    sleep(Duration::from_secs(3600)).await;
                    continue;
                }
                Ok(n) => format!("{n} old days not deleted: somebody reads them"),
                Err(e) => why(&*e),
            };
            eprintln!("message days: {problem}; trying again");
            sleep(Duration::from_secs(60)).await;
        }
    }

    fn state(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap()
    }

    fn sending(&self) -> MutexGuard<'_, Sending> {
        self.sending.lock().unwrap()
    }

    pub fn count(&self, what: &'static str, by: usize) {
        *self.state().counts.entry(what).or_default() += by;
    }

    pub fn unauthenticated(&self, from: IpAddr) {
        self.count("http_unauthenticated", 1);
        self.complain("token", format_args!("refused: a call without a valid token, from {from}"));
    }

    /// On either port. Most likely too many files are open.
    pub fn cannot_accept(&self, e: &std::io::Error) {
        self.complain("accept", format_args!("can't take a connection: {e}"));
    }

    /// Written once a second at most for each kind: a stranger mustn't fill the log.
    fn complain(&self, kind: &'static str, what: std::fmt::Arguments) {
        let (mut s, now) = (self.state(), Instant::now());
        let (last, more) = s.complaints.entry(kind).or_default();
        if last.is_some_and(|t| now - t < Duration::from_secs(1)) {
            *more += 1;
            return;
        }
        let since = if *more > 0 { format!(" ({more} more since the last such line)") } else { String::new() };
        (*last, *more) = (Some(now), 0);
        eprintln!("{what}{since}");
    }

    pub fn connected(&self, device: &Arc<Device>) {
        self.state().sockets.insert(device.epoch, device.clone());
    }

    pub fn stopping(&self) -> bool {
        self.state().stopping
    }

    pub async fn stop(&self) {
        self.state().stopping = true;
        self.close_all(0x8B); // the server is shutting down
        sleep(Duration::from_millis(200)).await;
        let end = Instant::now() + Duration::from_secs(8);
        loop {
            let left = {
                let s = self.state();
                s.waiting.len() + s.storing + s.lost.len() + s.losing
            };
            if left == 0 {
                break;
            }
            if Instant::now() > end {
                eprintln!("stopped with {left} messages not stored");
                break;
            }
            sleep(Duration::from_millis(50)).await;
        }
        if let Err(e) = self.store.leave(self.id).await {
            eprintln!("leaving: {}", why(&*e));
        }
    }

    fn close_all(&self, reason: u8) {
        let all: Vec<_> = self.state().sockets.values().cloned().collect();
        all.iter().for_each(|d| d.close(reason));
    }

    // From the devices

    /// Waits while the buffer is full. The device's connection isn't read meanwhile, so the device has to wait too:
    /// a refusal would make it drop the message.
    pub async fn store_message(&self, device: &Arc<Device>, publish: Publish, drop: bool) {
        self.enqueue(device, publish, if drop { Fate::Drop } else { Fate::Store }).await;
    }

    /// The message is worth more than its type.
    pub fn shorten(&self, about: &mut About) {
        if about.content_type.as_ref().is_some_and(|t| t.len() > LONGEST_TYPE) {
            self.count("up_type_dropped", 1);
            about.content_type = None;
        }
    }

    async fn enqueue(&self, device: &Arc<Device>, mut publish: Publish, fate: Fate) {
        let at = SystemTime::now();
        publish.payload = Bytes::copy_from_slice(&publish.payload); // or it keeps the whole block that it was read into
        self.shorten(&mut publish.about);
        let size =
            publish.topic.len() + publish.payload.len() + publish.about.content_type.as_ref().map_or(0, String::len) + OVERHEAD;
        let room = match self.buffer.clone().try_acquire_many_owned(size as u32) {
            Ok(room) => room,
            Err(_) => {
                self.count("up_waited", 1);
                self.buffer.clone().acquire_many_owned(size as u32).await.expect("never closed")
            }
        };
        self.state().waiting.push_back(Message { device: device.clone(), publish, at, fate, room });
        self.wake_store.notify_one();
    }

    /// One batch at a time: the slower the database, the larger the batches.
    async fn storing(self: Arc<Self>) {
        loop {
            let batch: Vec<Message> = {
                let mut s = self.state();
                let mut bytes = 0;
                let fits = |m: &&Message| {
                    bytes += m.room.num_permits();
                    bytes <= BATCH_BYTES
                };
                let n = s.waiting.iter().take(BATCH).take_while(fits).count();
                s.storing = n;
                s.waiting.drain(..n).collect()
            };
            if batch.is_empty() {
                self.wake_store.notified().await;
                continue;
            }
            // The back end releases a device, then tells it, and the device sends at once. This node may not have heard
            // of the release yet: so only the database's word drops a message.
            let doubtful: Vec<&str> =
                batch.iter().filter(|m| m.needs_release() && !m.device.released()).map(|m| m.device.client_id()).collect();
            let mut held = HashSet::new();
            if !doubtful.is_empty() {
                let released = until_done!("asking who is released", self.store.released(&doubtful));
                held.extend(doubtful.into_iter().filter(|&id| !released.contains(id)));
            }
            let messages = batch.iter().filter(|m| m.fate != Fate::Asked);
            let dropped = |m: &Message| m.fate == Fate::Drop || held.contains(m.device.client_id()) && m.needs_release();
            let (no, allowed): (Vec<&Message>, Vec<&Message>) = messages.partition(|m| dropped(m));
            if !allowed.is_empty() {
                until_done!("storing", self.store.add_messages(&allowed));
            }
            // Also those of held devices, which are dropped. They were on their way when the hold came, or the client, up to
            // release 0.7.0, sent them again after a lost connection. A refusal could keep it away for minutes.
            for m in &batch {
                if m.publish.qos > 0 {
                    m.device.puback(m.publish.packet_id, 0); // only now is it safe
                }
            }
            {
                let mut s = self.state();
                s.storing = 0;
                s.stored += batch.len() as u64;
                if !s.lost.is_empty() {
                    self.wake_lost.notify_one();
                }
            }
            self.count("up_stored", allowed.len());
            self.count("up_held", no.len());
        }
    }

    /// A question for a piece of firmware: docs/firmware.md. Only a device's newest matters.
    pub async fn ask(&self, device: &Arc<Device>, mut p: Publish, drop: bool) {
        if drop || p.payload.len() > QUESTION {
            self.count("fw_dropped", 1);
        } else {
            let question = Bytes::copy_from_slice(&p.payload);
            self.state().questions.insert(device.client_id().into(), (question, SystemTime::now()));
            self.wake_questions.notify_one();
        }
        if p.qos > 0 {
            // Acknowledged in its turn, as MQTT wants it. If the question is lost after that, the device asks again.
            p.payload = Bytes::new();
            self.enqueue(device, p, Fate::Asked).await;
        }
    }

    /// Apart from the messages: a service that holds up this table must not hold up those.
    async fn asking(self: Arc<Self>) {
        loop {
            let batch = std::mem::take(&mut self.state().questions);
            if batch.is_empty() {
                self.wake_questions.notified().await;
                continue;
            }
            until_done!("passing on questions for firmware", self.store.ask(&batch));
            self.count("fw_asked", batch.len());
        }
    }

    // Crazy devices: docs/limits.md

    fn limits(&self, kind: Option<&String>) -> Option<Arc<Limits>> {
        let s = self.state();
        kind.and_then(|k| s.kinds.get(k)).or_else(|| s.kinds.get("default")).cloned()
    }

    /// How long not to read from it, and whether to drop this one.
    pub fn sent(&self, d: &Device, size: usize, what: Sent, topic: &str) -> (Duration, bool) {
        let (Some(meter), Some(limits)) = (d.meter.get(), d.limits()) else { return Default::default() };
        let v = meter.lock().unwrap().sent(&limits, Instant::now(), today(), size, what);
        if !v.wait.is_zero() {
            self.count("up_slowed", 1);
        }
        self.raise(d, &limits, topic, v.alarms);
        (v.wait, v.drop)
    }

    fn raise(&self, d: &Device, limits: &Limits, topic: &str, alarms: impl IntoIterator<Item = Alarm>) {
        for alarm in alarms {
            let (client, kind, topic) = (d.client_id().into(), limits.kind.clone(), topic.chars().take(200).collect());
            self.state().alarms.push(Raised { client, service: String::new(), kind, topic, alarm });
            self.wake_alarms.notify_one();
        }
    }

    async fn raising(self: Arc<Self>) {
        loop {
            let batch: Vec<Raised> = {
                let mut s = self.state();
                let n = s.alarms.len().min(200);
                s.alarms.drain(..n).collect()
            };
            if batch.is_empty() {
                self.wake_alarms.notified().await;
                continue;
            }
            // Those that aren't open already. If the database is away, the devices stay slowed down.
            let new = until_done!("raising alarms", self.store.raise(&batch));
            for r in batch.iter().filter(|r| r.alarm.cause.holds()) {
                let device = self.state().devices.get(&r.client).cloned();
                if let Some(d) = device {
                    d.set_released(false);
                }
            }
            for i in new {
                let Raised { client, service, kind, topic, alarm: Alarm { cause, seen, allowed } } = &batch[i];
                let held = if cause.holds() { ", held" } else { "" };
                let who = if service.is_empty() { format!("{client} ({kind})") } else { format!("the service {service}") };
                eprintln!("alarm: {who}: {}, {seen:.0} instead of {allowed:.0}, topic {topic:?}{held}", cause.name());
                self.count("alarms", 1);
                self.count("alarms_held", cause.holds() as usize);
            }
            self.watch().await;
        }
    }

    /// What no single device shows.
    async fn watch(&self) {
        match self.store.watch().await {
            Ok(new) => new.iter().for_each(|cause| {
                eprintln!("ALARM for the whole fleet: {cause}");
                self.count("alarms", 1);
            }),
            Err(e) => eprintln!("watching the fleet: {}", why(&*e)),
        }
    }

    async fn watching(self: Arc<Self>) {
        loop {
            self.watch().await;
            let today = today();
            self.state().meters.retain(|_, m| Arc::strong_count(m) > 1 || m.lock().unwrap().day == today);
            self.sending().forget(Instant::now());
            sleep(Duration::from_secs(60)).await;
        }
    }

    // Who is connected

    pub fn arrived(&self, d: &Arc<Device>) {
        let earlier = {
            let mut s = self.state();
            let new = || Arc::new(Mutex::new(Meter::new(Instant::now(), today())));
            let _ = d.meter.set(s.meters.entry(d.client_id().into()).or_insert_with(new).clone());
            s.epochs.insert(d.epoch, d.clone());
            s.arrivals.insert(d.client_id().into(), d.clone())
        };
        if let Some(earlier) = earlier {
            earlier.close(0x8E); // twice in one batch
        }
        self.wake_directory.notify_one();
    }

    pub fn gone(&self, d: &Arc<Device>) {
        let mut s = self.state();
        s.sockets.remove(&d.epoch);
        if s.epochs.remove(&d.epoch).is_none() {
            return; // never registered, or taken over: the row isn't ours
        }
        if is(s.devices.get(d.client_id()), d) {
            s.devices.remove(d.client_id());
        }
        if is(s.arrivals.get(d.client_id()), d) {
            s.arrivals.remove(d.client_id());
        } else if s.stopping {
            // We have sent it away. It comes back.
        } else if d.leaves_will() {
            let before = s.stored + (s.storing + s.waiting.len()) as u64;
            s.lost.push_back((before, Lost { client: d.client_id().into(), epoch: d.epoch, at: SystemTime::now() }));
            self.wake_lost.notify_one();
        } else {
            s.departures.insert(d.epoch, d.client_id().into());
            self.wake_directory.notify_one();
        }
    }

    async fn directory(self: Arc<Self>) {
        loop {
            self.wake_directory.notified().await;
            let gone = std::mem::take(&mut self.state().departures);
            if !gone.is_empty() {
                until_done!("unregistering", self.store.unregister(&gone));
            }
            let new = std::mem::take(&mut self.state().arrivals);
            if !new.is_empty() {
                self.register(new).await;
            }
        }
    }

    /// Stores the wills of devices that are gone without a goodbye, each after the device's own messages. Apart from the directory: while
    /// the database takes no message, devices must still get in.
    async fn losing(self: Arc<Self>) {
        loop {
            let batch: Vec<Lost> = {
                let mut s = self.state();
                let n = s.lost.iter().take(BATCH).take_while(|(before, _)| *before <= s.stored).count();
                s.losing = n;
                s.lost.drain(..n).map(|(_, lost)| lost).collect()
            };
            if batch.is_empty() {
                self.wake_lost.notified().await;
                continue;
            }
            let wills = until_done!("storing wills", self.store.lose(&batch));
            self.state().losing = 0;
            self.count_wills(wills);
        }
    }

    fn count_wills(&self, [stored, held]: [usize; 2]) {
        self.count("wills_stored", stored);
        self.count("wills_held", held);
    }

    async fn register(self: &Arc<Self>, new: HashMap<String, Arc<Device>>) {
        let epochs: BTreeMap<String, _> = new.iter().map(|(i, d)| (i.clone(), (d.epoch, d.take_will()))).collect();
        let Registered { replaced, blocked, released, kinds } = until_done!("registering", self.store.register(self.id, &epochs));
        for (id, d) in new {
            if blocked.contains(&id) {
                self.state().epochs.remove(&d.epoch); // it has no row
                self.count("blocked", 1);
                d.refuse(0x87, 5);
                continue;
            }
            d.set_released(released.contains(&id));
            if let (Some(limits), Some(meter)) = (self.limits(kinds.get(&id)), d.meter.get()) {
                let alarm = meter.lock().unwrap().connected(&limits, Instant::now());
                self.raise(&d, &limits, "", alarm);
                d.set_limits(limits);
            }
            let here = {
                let mut s = self.state();
                let here = s.epochs.contains_key(&d.epoch);
                if here {
                    s.devices.insert(id, d.clone());
                } else {
                    // It left while we registered it. Perhaps losing() has looked for its row before there was one.
                    s.departures.insert(d.epoch, id);
                    self.wake_directory.notify_one();
                }
                here
            };
            if here {
                d.accept(self.max_qos);
            }
        }
        let mut by_node: HashMap<String, Vec<Uuid>> = HashMap::new();
        for (url, epoch) in replaced {
            by_node.entry(url).or_default().push(epoch);
        }
        self.take_over(&by_node.remove(&self.url).unwrap_or_default());
        for (url, epochs) in by_node {
            let node = self.clone();
            tokio::spawn(async move { node.tell::<Value>(&url, "taken-over", &epochs).await });
        }
    }

    /// These connections' devices have newer ones.
    pub fn take_over(&self, epochs: &[Uuid]) {
        for epoch in epochs {
            let device = {
                let mut s = self.state();
                let device = s.epochs.remove(epoch);
                if let Some(d) = &device {
                    if is(s.devices.get(d.client_id()), d) {
                        s.devices.remove(d.client_id());
                    }
                    *s.counts.entry("taken_over").or_default() += 1;
                }
                device
            };
            if let Some(d) = device {
                d.close(0x8E);
            }
        }
    }

    async fn heartbeat(self: Arc<Self>) {
        let mut beats = 0;
        loop {
            match self.beat().await {
                Ok(()) => {
                    beats += 1;
                    // Just after the database was away, every node looks dead: give them time before removing any.
                    if beats > 5 && !self.reaping.swap(true, Relaxed) {
                        tokio::spawn(self.clone().reap()); // with many wills it takes longer than a heartbeat may
                    }
                }
                Err(e) => {
                    beats = 0;
                    eprintln!("heartbeat: {}", why(&*e));
                }
            }
            sleep(Duration::from_secs(2)).await;
        }
    }

    async fn reap(self: Arc<Self>) {
        match self.store.reap().await {
            Ok(wills) => self.count_wills(wills),
            Err(e) => eprintln!("removing dead nodes: {}", why(&*e)),
        }
        self.reaping.store(false, Relaxed);
    }

    async fn beat(&self) -> Result<()> {
        if !self.store.beat(self.id).await? {
            eprintln!("the others gave this node up: its devices must connect again");
            let joined = self.store.join(self.id, &self.url).await;
            self.close_all(0x8B);
            joined?;
        }
        let kinds = self.store.kinds().await?;
        self.state().kinds = kinds;
        let shares = self.store.shares().await?;
        self.sending().set(shares);
        for (epoch, released, kind) in self.store.released_on(self.id).await? {
            let device = self.state().epochs.get(&epoch).cloned();
            if let (Some(d), Some(limits)) = (device, self.limits(kind.as_ref())) {
                d.set_released(released);
                d.set_limits(limits);
            }
        }
        for id in self.store.blocked_on(self.id).await? {
            let device = self.state().devices.get(&id).cloned();
            if let Some(d) = device {
                self.count("blocked", 1);
                d.close(0x98); // administrative action
            }
        }
        Ok(())
    }

    // To the devices

    /// Whether the service may send this one too: to all devices, or to this one. What has no limit it may. If not, of what it sends too many.
    fn take(&self, service: &str, m: &Down, to_one: bool) -> std::result::Result<Taken, What> {
        self.sending().take_for(service, &m.topic, &m.payload, to_one.then_some(&m.client), Instant::now())
    }

    /// It reached no device.
    fn give_back(&self, service: &str, m: &Down, taken: Taken, to_one: bool) {
        self.sending().give_back_for(service, taken, to_one.then_some(&m.client));
    }

    /// The service has sent more than it may, so somebody must look at it.
    fn too_many(&self, service: &str, refused: &[(&Down, What)], to_one: bool) {
        self.count("down_too_many", refused.len());
        for what in What::ALL {
            let of_this = || refused.iter().filter(|(_, w)| *w == what).map(|(m, _)| m);
            let Some(first) = of_this().next() else { continue };
            let (to, cause) = (if to_one { first.client.as_str() } else { "" }, what.too_many(to_one));
            let allowed = {
                let mut sending = self.sending();
                if !sending.tell(service, cause, Instant::now()) {
                    continue;
                }
                sending.share(service, what, to).at_once
            };
            let more = of_this().filter(|m| !to_one || m.client == first.client).count();
            let alarm = Alarm { cause, seen: allowed + more as f64, allowed };
            let (service, topic) = (service.into(), first.topic.chars().take(200).collect());
            self.state().alarms.push(Raised { client: String::new(), service, kind: String::new(), topic, alarm });
            self.wake_alarms.notify_one();
        }
    }

    /// Sends each message through the node that has the client. `service`: whose they are, as it has only its share (docs/limits.md).
    pub async fn publish(&self, service: &str, messages: Vec<Down>) -> Result<Vec<Outcome>> {
        let may: Vec<std::result::Result<Taken, What>> = messages.iter().map(|m| self.take(service, m, false)).collect();
        let refused: Vec<(&Down, What)> = messages.iter().zip(&may).filter_map(|(m, may)| Some((m, may.err()?))).collect();
        self.too_many(service, &refused, false);
        let (messages, taken): (Vec<Down>, Vec<Taken>) =
            messages.into_iter().zip(&may).filter_map(|(m, may)| Some((m, may.ok()?))).unzip();
        let mut results: Vec<Outcome> = vec!["offline".into(); messages.len()];
        let done = self.pass_on(service, &messages, &mut results).await;
        // One whose fate is unknown may have arrived, so it counts.
        let in_vain = messages.iter().zip(taken).zip(&results).filter(|(_, r)| *r != "sent" && *r != "unknown");
        in_vain.for_each(|((m, taken), _)| self.give_back(service, m, taken, false));
        done?;
        let mut results = results.into_iter();
        Ok(may.iter().map(|may| if may.is_ok() { results.next().expect("one for each") } else { TOO_MANY }).collect())
    }

    /// After an error too, `results` says which were sent.
    async fn pass_on(&self, service: &str, messages: &[Down], results: &mut Vec<Outcome>) -> Result<()> {
        *results = self.deliver(service, messages).await?;
        let elsewhere: Vec<usize> = (0..messages.len()).filter(|&i| results[i] == "offline").collect();
        if elsewhere.is_empty() {
            return Ok(());
        }
        let clients: Vec<&str> = elsewhere.iter().map(|&i| messages[i].client.as_str()).collect();
        let owners = self.store.owners(&clients).await?;
        let mut by_node: HashMap<&str, Vec<usize>> = HashMap::new();
        {
            let (s, now) = (self.state(), Instant::now());
            for i in elsewhere {
                if let Some(url) = owners.get(&messages[i].client)
                    && *url != self.url
                    && s.silent.get(url).is_none_or(|&until| now > until)
                {
                    by_node.entry(url).or_default().push(i);
                }
            }
        }
        let answers = futures_util::future::join_all(by_node.into_iter().map(async |(url, indexes)| {
            let pass = |&i: &usize| {
                let (m, payload) = (&messages[i], hex::encode(&messages[i].payload));
                if m.about.is_nothing() {
                    Passed::Alone(&m.client, &m.topic, payload)
                } else {
                    Passed::With(&m.client, &m.topic, payload, &m.about)
                }
            };
            let body: Vec<_> = indexes.iter().map(pass).collect();
            (self.tell::<Vec<String>>(url, &format!("deliver?service={service}"), &body).await, indexes)
        }))
        .await;
        for (answer, indexes) in answers {
            // Unknown: it may have been sent, so sending it again here could deliver it twice.
            let answer = answer.filter(|a| a.len() == indexes.len()).unwrap_or_else(|| vec!["unknown".into(); indexes.len()]);
            for (i, r) in indexes.into_iter().zip(answer) {
                results[i] = r.into();
            }
        }
        Ok(())
    }

    /// Decides about all of them before it sends the first: an error means that nothing was sent.
    pub async fn deliver(&self, service: &str, messages: &[Down]) -> Result<Vec<Outcome>> {
        let targets: Vec<_> = {
            let s = self.state();
            messages.iter().map(|m| s.devices.get(&m.client).filter(|d| !d.closed()).cloned()).collect()
        };
        let needs_release = |m: &Down| !limits::may_receive(limits::below(&m.topic));
        let doubtful: Vec<&str> = messages
            .iter()
            .zip(&targets)
            .filter(|(m, d)| d.as_ref().is_some_and(|d| !d.released()) && needs_release(m))
            .map(|(m, _)| m.client.as_str())
            .collect();
        let mut held = HashSet::new();
        if !doubtful.is_empty() {
            let released = self.store.released(&doubtful).await?; // the database's word, as in storing()
            held.extend(doubtful.into_iter().filter(|&id| !released.contains(id)));
        }
        let mut refused = Vec::new();
        let results: Vec<Outcome> = messages
            .iter()
            .zip(targets)
            .map(|(m, d)| match d {
                None => "offline".into(),
                Some(_) if held.contains(m.client.as_str()) && needs_release(m) => "held".into(),
                Some(d) => match self.take(service, m, true) {
                    Err(what) => {
                        refused.push((m, what));
                        TOO_MANY
                    }
                    Ok(taken) => {
                        let outcome = d.send(&m.topic, &m.about, &m.payload);
                        if outcome != "sent" {
                            self.give_back(service, m, taken, true);
                        }
                        outcome.into()
                    }
                },
            })
            .collect();
        self.too_many(service, &refused, true);
        self.count("down_sent", results.iter().filter(|r| *r == "sent").count());
        self.count("down_held", results.iter().filter(|r| *r == "held").count());
        self.count("down_congested", results.iter().filter(|r| *r == "congested").count());
        Ok(results)
    }

    async fn tell<T: DeserializeOwned>(&self, url: &str, what: &str, data: &impl Serialize) -> Option<T> {
        let answer = async {
            let request = Request::post(format!("{url}/internal/{what}")).header(AUTHORIZATION, self.access.own());
            let request = request.body(serde_json::to_vec(data)?.into())?;
            let response = self.http.request(request).await?;
            if !response.status().is_success() {
                return Err(response.status().to_string().into());
            }
            Result::Ok(serde_json::from_slice(&response.into_body().collect().await?.to_bytes())?)
        };
        match timeout(PEER_TIMEOUT, answer).await {
            Ok(Ok(x)) => return Some(x),
            Ok(Err(e)) => eprintln!("{what} at {url}: {}", why(&*e)),
            Err(_) => {
                eprintln!("{what} at {url}: no answer");
                self.state().silent.insert(url.into(), Instant::now() + PEER_AVOID);
            }
        }
        None
    }

    pub fn stats(&self) -> Value {
        // Clock ticks are 1/100 s and pages 4 KiB on the Linux systems this runs on.
        let read = |file| std::fs::read_to_string(file).unwrap_or_default();
        let (statm, stat) = (read("/proc/self/statm"), read("/proc/self/stat"));
        let number = |s: Option<&str>| s.and_then(|x| x.parse::<u64>().ok()).unwrap_or_default();
        let after_name = stat.rsplit(')').next().unwrap_or_default();
        let cpu: u64 = after_name.split_whitespace().skip(11).take(2).map(|x| number(Some(x))).sum();
        let [unfinished, closed, refused] = self.door.counts();
        let s = self.state();
        let mut stats = json!({
            "unfinished": unfinished, "unfinished_closed": closed, "handshakes_refused": refused,
            "node": self.id, "devices": s.devices.len(), "sockets": s.sockets.len(), "waiting": s.waiting.len() + s.storing,
            "wills_waiting": s.lost.len() + s.losing,
            "http_connections": self.connections.open(),
            "waiting_bytes": self.buffer_size - self.buffer.available_permits(),
            "down_waiting_bytes": SHARED - self.down.available_permits(),
            "rss": number(statm.split_whitespace().nth(1)) * 4096, "cpu_s": cpu as f64 / 100.0,
        });
        for (k, v) in &s.counts {
            stats[*k] = json!(v);
        }
        stats
    }
}
