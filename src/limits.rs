//! What a device may do before the back end has released it: register, and take its configuration, its
//! maintenance and its firmware, as in lean-c-iot-client's cloud guide, section 2. And report how it is.
//! And how much any device may send, and any service to the devices: docs/limits.md.

use crate::access::Right;
use std::collections::HashMap;
use std::hash::{BuildHasher, RandomState};
use std::time::{Duration, Instant};

/// A topic without its d2c/{serial}/ or c2d/{serial}/.
pub fn below(topic: &str) -> &str {
    topic.splitn(3, '/').nth(2).unwrap_or_default()
}

/// Below d2c/{serial}/.
pub fn may_send(topic: &str) -> bool {
    topic == "register" || topic == "health" || topic == "fw/get" || topic.starts_with("cfg/")
}

/// Below c2d/{serial}/.
pub fn may_receive(topic: &str) -> bool {
    topic == "register/ack" || topic == "maint" || topic.starts_with("cfg/") || topic.starts_with("fw/")
}

/// What a kind of device may send. The table `kind` in schema.sql says what each number means.
#[derive(Clone, Debug, PartialEq)]
pub struct Limits {
    pub kind: String,
    pub alarm_messages: f64,
    pub alarm_bytes: f64,
    pub alarm_s: f64,
    pub alarm_day: f64,
    pub slow_messages: f64,
    pub slow_bytes: f64,
    pub hold_s: f64,
    pub hold_day: f64,
    pub held_day: f64,
    pub reconnects: f64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Cause {
    Rate,       // more than expected, minute after minute
    Day,        // more than expected in a day
    Reconnects, // it connects again and again
    HeldFlood,  // held, and it floods what a held device may send
    Flood,      // slowed down, and it doesn't stop
    DayFlood,   // far too much in a day
    // About a service: it sends more than it may, to all devices together or to one
    Commands,
    CommandsToOne,
    Orders,
    OrdersToOne,
    Changes,
    ChangesToOne,
    ConfigurationToOne,
}
use Cause::*;

impl Cause {
    pub fn name(self) -> &'static str {
        match self {
            Rate => "rate",
            Day => "day",
            Reconnects => "reconnects",
            HeldFlood => "held_flood",
            Flood => "flood",
            DayFlood => "day_flood",
            Commands => "commands",
            CommandsToOne => "commands_to_one",
            Orders => "orders",
            OrdersToOne => "orders_to_one",
            Changes => "changes",
            ChangesToOne => "changes_to_one",
            ConfigurationToOne => "configuration_to_one",
        }
    }

    /// The device is crazy: it is held at once.
    pub fn holds(self) -> bool {
        matches!(self, Flood | DayFlood)
    }
}

#[derive(Debug, PartialEq)]
pub struct Alarm {
    pub cause: Cause,
    pub seen: f64,
    pub allowed: f64,
}

#[derive(Clone, Copy, PartialEq)]
pub enum Sent {
    Firmware, // a question for a piece of it: many a second are normal
    Health,   // how it is. Counted apart, so that no other flood of a held device can silence it
    Control,  // what else a held device may send
    Other,
}

#[derive(Debug, Default, PartialEq)]
pub struct Verdict {
    pub wait: Duration, // before reading on
    pub drop: bool,
    pub alarms: Vec<Alarm>,
}

const ROW: f64 = 200.0; // what a message takes in the database besides its content, or many empty ones would cost nothing
const WINDOWS: f64 = 10.0; // so many in a row must be over the limit: catching up after an outage is no reason for an alarm

/// How much one device has sent. It outlives the connection, or a crazy device would only have to connect again.
pub struct Meter {
    at: Instant,
    messages: f64, // what it may still send at once. Below zero, it has to wait
    bytes: f64,
    waited: f64,                      // seconds, before the next packet was read
    asked: bool,                      // that packet was a question for firmware
    strain: f64,                      // seconds slowed down, less those that it wasn't
    window: (Instant, f64, f64, f64), // since when, messages, bytes, and how many windows before were over the limit
    connects: (Instant, f64),
    pub day: u64,
    today: f64,
    held_today: [f64; 2], // the second: its health
    raised: Vec<Cause>,   // today, of those about a day
    limited: bool,
}

impl Meter {
    pub fn new(now: Instant, day: u64) -> Meter {
        Meter {
            at: now,
            messages: f64::MAX, // cut to what the kind allows
            bytes: f64::MAX,
            waited: 0.0,
            asked: false,
            strain: 0.0,
            window: (now, 0.0, 0.0, 0.0),
            connects: (now, 0.0),
            day,
            today: 0.0,
            held_today: [0.0; 2],
            raised: Vec::new(),
            limited: false,
        }
    }

    /// A release is a new beginning: or a repaired device would be held again for what it sent before.
    pub fn set_released(&mut self, released: bool) {
        if released && self.limited {
            let (connects, messages, bytes) = (self.connects, self.messages, self.bytes);
            *self = Meter { connects, messages, bytes, ..Meter::new(self.at, self.day) };
        }
        self.limited = !released;
    }

    pub fn connected(&mut self, l: &Limits, now: Instant) -> Option<Alarm> {
        let (since, n) = &mut self.connects;
        if (now - *since).as_secs_f64() > l.alarm_s {
            (*since, *n) = (now, 0.0);
        }
        *n += 1.0;
        (*n == l.reconnects.ceil()).then_some(Alarm { cause: Reconnects, seen: *n, allowed: l.reconnects })
    }

    /// Everything it sends counts, whether it is stored or not. `day`: any number that changes at midnight.
    pub fn sent(&mut self, l: &Limits, now: Instant, day: u64, size: usize, what: Sent) -> Verdict {
        let size = size as f64 + ROW;
        let mut v = Verdict::default();
        let passed = (now - self.at).as_secs_f64();
        self.at = now;

        // Slow down: it saves up at most a second's worth.
        self.messages = (self.messages + passed * l.slow_messages).min(l.slow_messages) - 1.0;
        self.bytes = (self.bytes + passed * l.slow_bytes).min(l.slow_bytes) - size;
        let wait = (-self.messages / l.slow_messages).max(-self.bytes / l.slow_bytes).max(0.0);
        // How fast it would send isn't seen any more, only that it always has more.
        let slowed = self.waited.min(passed);
        // A fast update always has more too, and is no flood: its questions are not stored for long.
        let strained = if self.asked { 0.0 } else { slowed };
        self.strain = (self.strain + strained - (passed - slowed)).max(0.0);
        (self.waited, self.asked) = (wait, what == Sent::Firmware);
        v.wait = Duration::from_secs_f64(wait.min(3600.0));
        if self.strain >= l.hold_s {
            v.alarms.push(Alarm { cause: Flood, seen: self.strain, allowed: l.hold_s });
            self.strain = 0.0; // if it is released and goes on, it is held again
        }

        let (since, messages, bytes, over) = &mut self.window;
        let open = (now - *since).as_secs_f64();
        if open >= l.alarm_s / WINDOWS {
            let (m, b) = (*messages / open, *bytes / open);
            let many = m > l.alarm_messages;
            *over = if many || b > l.alarm_bytes { *over + 1.0 } else { 0.0 };
            if *over >= WINDOWS {
                let (seen, allowed) = if many { (m, l.alarm_messages) } else { (b, l.alarm_bytes) };
                v.alarms.push(Alarm { cause: Rate, seen, allowed });
                *over = 0.0;
            }
            (*since, *messages, *bytes) = (now, 0.0, 0.0);
        }
        if what != Sent::Firmware {
            *messages += 1.0;
            *bytes += size;
        }

        if day != self.day {
            (self.day, self.today, self.held_today) = (day, 0.0, [0.0; 2]);
            self.raised.clear();
        }
        self.today += size;
        if self.limited && what != Sent::Other {
            let held = &mut self.held_today[(what == Sent::Health) as usize];
            *held += size;
            v.drop = *held > l.held_day;
        }
        for (cause, seen, allowed) in [
            (Day, self.today, l.alarm_day),
            (DayFlood, self.today, l.hold_day),
            (HeldFlood, self.held_today[0].max(self.held_today[1]), l.held_day),
        ] {
            if seen > allowed && !self.raised.contains(&cause) {
                self.raised.push(cause);
                v.alarms.push(Alarm { cause, seen, allowed });
            }
        }
        v
    }
}

/// What a service sends to the devices, each counted by itself.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum What {
    Command,
    Order,         // for maintenance
    Change,        // of the configuration, or a question for it: the first time that the device gets it
    Configuration, // everything with the right `configure`, to one device: repeats and acknowledgements too
}
use What::*;

impl What {
    pub const ALL: [What; 4] = [Command, Order, Change, Configuration];

    /// The alarm when a service sends more of these than it may.
    pub fn too_many(self, to_one: bool) -> Cause {
        match (self, to_one) {
            (Command, false) => Commands,
            (Command, true) => CommandsToOne,
            (Order, false) => Orders,
            (Order, true) => OrdersToOne,
            (Change, false) => Changes,
            (Change, true) => ChangesToOne,
            (Configuration, _) => ConfigurationToOne,
        }
    }
}

/// What a message to a device counts as. The others have no limit, and why: docs/limits.md. Of the configuration, only the two
/// acknowledgements ask nothing of the device: whatever else comes below cfg/ is a change until somebody decides otherwise.
pub fn counted(topic: &str) -> Option<What> {
    match (below(topic), Right::to_send(below(topic))) {
        (_, Right::Command) => Some(Command),
        (_, Right::Maintain) => Some(Order),
        ("cfg/state/ack" | "cfg/audit/ack", _) => Some(Configuration),
        (_, Right::Configure) => Some(Change),
        _ => None,
    }
}

/// So many at once, and one more every so many seconds.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Share {
    pub at_once: f64,
    pub every_s: f64,
}

/// For each service, to one device and to all of them. The tables `sending_limit` and `configure_limit` in schema.sql.
pub type Shares = HashMap<(String, What), [Share; 2]>;

const AGAIN: Duration = Duration::from_secs(10); // a service that goes on is no news before that
const REPEATED: Duration = Duration::from_secs(600); // a change that is sent again within this is the same one

/// What each service may still send, as this node counts it. It outlives the devices' connections: a restart ends just that.
#[derive(Default)]
pub struct Sending {
    shares: Shares,
    left: HashMap<(String, What, String), (Instant, f64)>, // the last name is the device's, or empty for all of them
    changes: HashMap<u64, Instant>, // those sent, and when for the last time. By a hash that nobody outside can work out
    hash: RandomState,
    told: HashMap<(String, Cause), Instant>,
}

/// What a message took, to be given back if it reaches no device.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Taken {
    what: Option<What>,
    new: Option<u64>, // a change that wasn't sent before
}

/// Without a number of its own, a service has everybody's. Without that, nothing.
fn share(shares: &Shares, service: &str, what: What, client: &str) -> Share {
    let find = |name: &str| shares.get(&(name.into(), what));
    find(service).or_else(|| find("")).map_or(Share { at_once: 0.0, every_s: 1.0 }, |both| both[client.is_empty() as usize])
}

impl Share {
    fn left(&self, (at, left): (Instant, f64), now: Instant) -> f64 {
        (left + (now - at).as_secs_f64() / self.every_s).min(self.at_once)
    }
}

impl Sending {
    pub fn set(&mut self, shares: Shares) {
        self.shares = shares;
    }

    pub fn share(&self, service: &str, what: What, client: &str) -> Share {
        share(&self.shares, service, what, client)
    }

    /// Whether the service may send this message too: to all devices together, or to this one. If not, of what it has sent too many.
    ///
    /// A device stores a change once, however often it comes: it names the state that it is made for. And a back end sends it again until
    /// the device has reported it. So only a new one counts as a change. Repeats count as configuration.
    pub fn take_for(
        &mut self,
        service: &str,
        topic: &str,
        payload: &[u8],
        to_one: Option<&str>,
        now: Instant,
    ) -> Result<Taken, What> {
        let Some(what) = counted(topic) else { return Ok(Taken::default()) };
        let (client, mut taken) = (to_one.unwrap_or_default(), Taken { what: Some(what), new: None });
        if matches!(what, Command | Order) {
            return if self.take(service, what, client, now) { Ok(taken) } else { Err(what) };
        }
        let limited = what == Change && self.share(service, Change, client).at_once != f64::INFINITY;
        let same = limited.then(|| self.hash.hash_one((service, to_one, topic, payload)));
        taken.new = same.filter(|same| self.changes.get(same).is_none_or(|&at| now - at >= REPEATED));
        if taken.new.is_some() && !self.take(service, Change, client, now) {
            return Err(Change);
        }
        // To all of them it has no limit: after an outage every device needs its answers.
        if to_one.is_some() && !self.take(service, Configuration, client, now) {
            taken.what = None;
            self.give_back_for(service, taken, to_one);
            return Err(Configuration);
        }
        self.changes.extend(same.map(|same| (same, now)));
        Ok(taken)
    }

    /// It reached no device.
    pub fn give_back_for(&mut self, service: &str, taken: Taken, to_one: Option<&str>) {
        let client = to_one.unwrap_or_default();
        if let Some(what) = taken.what {
            self.give_back(service, if what == Change { Configuration } else { what }, client);
        }
        if let Some(same) = taken.new {
            self.changes.remove(&same);
            self.give_back(service, Change, client);
        }
    }

    /// Whether the service may send one more to this device, or to all of them if it is empty.
    pub fn take(&mut self, service: &str, what: What, client: &str, now: Instant) -> bool {
        let share = self.share(service, what, client);
        if share.at_once == f64::INFINITY {
            return true; // nothing to remember
        }
        let entry = self.left.entry((service.into(), what, client.into())).or_insert((now, f64::MAX));
        *entry = (now, share.left(*entry, now));
        let may = entry.1 >= 1.0;
        entry.1 -= may as u8 as f64;
        may
    }

    pub fn give_back(&mut self, service: &str, what: What, client: &str) {
        if let Some((_, left)) = self.left.get_mut(&(service.into(), what, client.into())) {
            *left += 1.0;
        }
    }

    /// Whether to raise this alarm: not at each call of a service that goes on and on.
    pub fn tell(&mut self, service: &str, cause: Cause, now: Instant) -> bool {
        let new = self.told.get(&(service.into(), cause)).is_none_or(|&t| now - t >= AGAIN);
        if new {
            self.told.insert((service.into(), cause), now);
        }
        new
    }

    /// Those that have all of their share again are like new ones. Returns how many are left.
    pub fn forget(&mut self, now: Instant) -> usize {
        let shares = &self.shares;
        self.left.retain(|(service, what, client), entry| {
            let share = share(shares, service, *what, client);
            share.left(*entry, now) < share.at_once
        });
        self.changes.retain(|_, at| now - *at < REPEATED);
        self.left.len() + self.changes.len()
    }
}
