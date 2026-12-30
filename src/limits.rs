//! What a device may do before the back end has released it: register, and take its configuration, its
//! maintenance and its firmware, as in lean-c-iot-client's cloud guide, section 2. And report how it is.
//! And how much any device may send: docs/limits.md.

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

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Cause {
    Rate,       // more than expected, minute after minute
    Day,        // more than expected in a day
    Reconnects, // it connects again and again
    HeldFlood,  // held, and it floods what a held device may send
    Flood,      // slowed down, and it doesn't stop
    DayFlood,   // far too much in a day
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
