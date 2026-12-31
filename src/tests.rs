//! The parsers and small rules alone. Everything else is tested from outside, in tests/.

use crate::access::{Right, parse};
use crate::codec::{Error::Malformed, *};
use crate::door::{Door, Newcomer};
use crate::https::{Connection, Connections, EACH_SERVICE, FOR_A_SERVICE, FOR_THE_NODES, STRANGERS};
use crate::limits::{self, Cause, Limits, Meter, Sending, Sent, Share};
use crate::tls;
use bytes::{Bytes, BytesMut};
use serde_json::{Value, json};
use std::time::{Duration, Instant};

/// The examples in tests/packets.json. A new way to send something strange belongs there.
#[test]
fn packets() {
    let examples: Vec<Value> = serde_json::from_str(include_str!("../tests/packets.json")).unwrap();
    assert!(!examples.is_empty());
    let unhex = |v: &Value| hex::decode(v.as_str().unwrap().replace(' ', "")).unwrap();
    let spaced = |b: &[u8]| b.iter().map(|b| format!("{b:02x}")).collect::<Vec<_>>().join(" ");
    let about = |v: &Value| if v.is_null() { About::default() } else { serde_json::from_value(v.clone()).unwrap() };
    let mut wrong = Vec::new();
    for x in &examples {
        let (data, version, name) =
            (unhex(&x["hex"]), x["version"].as_u64().unwrap_or(0) as u8, format!("{}: {}", x["kind"], x["name"]));
        let body = Bytes::from(data.clone());
        let got = match x["kind"].as_str().unwrap() {
            "connect" => read_connect(body)
                .map(|c| {
                    let mut x = json!({"version": c.version, "client_id": c.client_id, "keepalive": c.keepalive, "max_packet": c.max_packet});
                    if let Some(w) = c.will {
                        x["will"] = json!({"topic": w.topic, "payload": spaced(&w.payload)});
                        if !w.about.is_nothing() {
                            x["will"]["about"] = json!(w.about);
                        }
                    }
                    x
                }),
            "publish" => read_publish(x["flags"].as_u64().unwrap() as u8, body, version).map(|p| {
                let mut x = json!({"topic": p.topic, "payload": spaced(&p.payload), "qos": p.qos, "packet_id": p.packet_id, "retain": p.retain});
                if !p.about.is_nothing() {
                    x["about"] = json!(p.about);
                }
                x
            }),
            "filters" => read_filters(body, version, x["options"].as_bool().unwrap())
                .map(|(packet_id, filters)| json!({"packet_id": packet_id, "filters": filters})),
            "write" => {
                if write_publish(x["topic"].as_str().unwrap(), &about(&x["about"]), &unhex(&x["payload"]), version) != data {
                    wrong.push(name);
                }
                continue;
            }
            other => panic!("{other}?"),
        };
        let got = got.unwrap_or_else(|e| json!(if e == Malformed { "malformed" } else { "version" }));
        if got != x["expect"] {
            wrong.push(format!("{name}: {got} instead of {}", x["expect"]));
        }
    }
    assert!(wrong.is_empty(), "{wrong:#?}");
}

/// What a device may do before its release. The cloud guide's list, and what is nearly on it.
#[test]
fn a_limited_device() {
    for (topic, send, receive) in [
        ("register", true, false),
        ("register/ack", false, true),
        ("register/", false, false),
        ("cfg/state", true, true),
        ("cfg", false, false),
        ("cfgs/x", false, false),
        ("config/x", false, false),
        ("maint", false, true),
        ("maint/x", false, false),
        ("health", true, false),
        ("health/x", false, false),
        ("healthy", false, false),
        ("fw/get", true, true),
        ("fw/x", false, true),
        ("fw/get/x", false, true),
        ("fw", false, false),
        ("telemetry", false, false),
        ("cmd", false, false),
        ("x/cfg/state", false, false),
        ("Register", false, false),
        ("", false, false),
    ] {
        assert_eq!((limits::may_send(topic), limits::may_receive(topic)), (send, receive), "{topic}");
    }
}

/// A device whose time passes as fast as the test likes, with the limits that schema.sql gives.
struct Sender {
    limits: Limits,
    meter: Meter,
    now: Instant,
    day: u64,
    alarms: Vec<(Cause, u64)>, // and after how many seconds
    start: Instant,
    dropped: usize,
}

impl Sender {
    fn new() -> Sender {
        let sql = include_str!("../schema.sql");
        let default = |name: &str| -> f64 {
            let line = sql.lines().find(|l| l.trim_start().starts_with(&format!("{name} ")) && l.contains("CHECK")).unwrap();
            line.split("DEFAULT").nth(1).unwrap().split_whitespace().next().unwrap().parse().unwrap()
        };
        let limits = Limits {
            kind: "default".into(),
            alarm_messages: default("alarm_messages"),
            alarm_bytes: default("alarm_bytes"),
            alarm_s: default("alarm_s"),
            alarm_day: default("alarm_day"),
            slow_messages: default("slow_messages"),
            slow_bytes: default("slow_bytes"),
            hold_s: default("hold_s"),
            hold_day: default("hold_day"),
            held_day: default("held_day"),
            reconnects: default("reconnects"),
        };
        let now = Instant::now();
        Sender { limits, meter: Meter::new(now, 1), now, day: 1, alarms: vec![], start: now, dropped: 0 }
    }

    /// `n` messages, each `every` seconds after the one before, or as soon as the gateway reads it.
    fn send(&mut self, n: usize, every: f64, size: usize, what: Sent) -> f64 {
        let (begin, mut due) = (self.now, self.now);
        for _ in 0..n {
            due += Duration::from_secs_f64(every);
            self.now = self.now.max(due);
            let v = self.meter.sent(&self.limits, self.now, self.day, size, what);
            let after = (self.now - self.start).as_secs();
            self.alarms.extend(v.alarms.iter().map(|a| (a.cause, after)));
            self.dropped += v.drop as usize;
            self.now += v.wait;
        }
        (self.now - begin).as_secs_f64()
    }

    fn causes(&self) -> Vec<Cause> {
        self.alarms.iter().map(|a| a.0).collect()
    }
}

#[test]
fn a_healthy_device_notices_no_limit() {
    let mut d = Sender::new();
    assert!((d.send(86_400, 1.0, 200, Sent::Other) - 86_400.0).abs() < 1.0); // a message each second, all day
    d.day += 1;
    let took = d.send(2_900, 0.0, 200, Sent::Other); // what it saved during an outage, at once
    assert!((55.0..60.0).contains(&took), "{took}");
    d.send(3_600, 1.0, 200, Sent::Other);
    d.send(20 * 1_800, 0.05, 80, Sent::Firmware); // an update for half an hour
    d.send(1, 0.0, 128 << 10, Sent::Other); // the largest message
    assert_eq!(d.alarms, []);
}

#[test]
fn a_crazy_device_is_held_in_a_minute() {
    for (size, stored) in [(0, 3_200), (200, 3_200), (10_000, 900), (128 << 10, 70)] {
        let mut d = Sender::new();
        while d.alarms.is_empty() {
            d.send(1, 0.0, size, Sent::Other);
            assert!(d.now - d.start < Duration::from_secs(70), "{size}");
        }
        assert!(d.causes() == [Cause::Flood] && d.alarms[0].1 >= 59, "{size}: {:?}", d.alarms);
        let mut again = Sender::new();
        again.send(stored, 0.0, size, Sent::Other);
        assert_eq!(again.causes(), [Cause::Flood], "{size}: it could store more than {stored}");
    }
}

/// The client's own limit, by default: 10 messages and 32 KB a second, and a minute's worth at once (its release 0.8.0). A loop in its
/// application is an alarm first, and a person has hours before it is held: docs/limits.md.
#[test]
fn a_loop_that_the_client_limits_itself() {
    for (size, day, held) in [(50, 18_000..22_000, 70_000..86_400), (3_276, 600..2_000, 5_000..7_200)] {
        let mut d = Sender::new();
        let took = d.send(600, 0.0, size, Sent::Other);
        assert!(took < 30.0 && d.alarms.is_empty(), "{size}: {took} {:?}", d.alarms);
        while !d.causes().contains(&Cause::DayFlood) {
            d.send(1, 0.1, size, Sent::Other);
        }
        let first = |cause| d.alarms.iter().find(|a| a.0 == cause).unwrap().1;
        assert!((590..700).contains(&first(Cause::Rate)), "{size}: {:?}", d.alarms);
        assert!(day.contains(&first(Cause::Day)) && held.contains(&first(Cause::DayFlood)), "{size}: {:?}", d.alarms);
        assert!(!d.causes().contains(&Cause::Flood), "{size}");
    }
}

/// It asks for the next piece as soon as it has one, and on a fast link that is as fast as the gateway lets it. It is slowed down all the
/// same. Whoever asks without end is found by the limits of a day.
#[test]
fn a_fast_update_is_no_flood() {
    let mut d = Sender::new();
    let took = d.send(4_000, 0.0, 80, Sent::Firmware); // 2 MB
    assert!((78.0..81.0).contains(&took) && d.alarms.is_empty(), "{took} {:?}", d.alarms);
    d.send(50 * 3_600 * 5, 0.0, 80, Sent::Firmware);
    assert_eq!(d.causes(), [Cause::Day, Cause::DayFlood]);
}

/// A few questions in between don't hide a flood, nor does an update make one of the device's normal messages.
#[test]
fn a_flood_during_an_update() {
    for (questions, messages, cause) in [(1, 1, vec![Cause::Flood]), (50, 1, vec![])] {
        let mut d = Sender::new();
        while d.alarms.is_empty() && d.now - d.start < Duration::from_secs(300) {
            d.send(questions, 0.0, 80, Sent::Firmware);
            d.send(messages, 0.0, 200, Sent::Other);
        }
        assert_eq!(d.causes(), cause, "{questions} {messages}");
    }
}

/// Whatever else a held device floods, its report still counts. But it can't be used for another flood.
#[test]
fn a_held_device_says_how_it_is() {
    let mut d = Sender::new();
    d.limits.alarm_messages = 1e9; // that alarm isn't the point here
    d.meter.set_released(false);
    d.send(5_010, 0.1, 800, Sent::Control); // 1,000 bytes each
    assert_eq!((d.dropped, d.causes()), (10, vec![Cause::HeldFlood]));
    d.send(5_000, 0.1, 800, Sent::Health);
    assert_eq!(d.dropped, 10);
    d.send(10, 0.1, 800, Sent::Health);
    assert_eq!((d.dropped, d.causes()), (20, vec![Cause::HeldFlood])); // one alarm is enough
    d.day += 1;
    d.send(5_010, 0.1, 800, Sent::Health);
    assert_eq!((d.dropped, d.causes()), (30, vec![Cause::HeldFlood; 2]));
}

/// Breaking the connection, or a moment's rest, doesn't help it. A real rest does.
#[test]
fn a_flood_with_pauses() {
    let mut d = Sender::new();
    for _ in 0..5 {
        d.send(1_000, 0.0, 200, Sent::Other); // 20 s
        d.now += Duration::from_secs(4);
    }
    assert_eq!(d.causes(), [Cause::Flood]);
    let mut d = Sender::new();
    for _ in 0..10 {
        d.send(1_000, 0.0, 200, Sent::Other);
        d.now += Duration::from_secs(300);
    }
    assert_eq!(d.alarms, []);
}

#[test]
fn an_alarm_needs_ten_minutes() {
    for (every, size, cause) in [(0.18, 100, vec![Cause::Rate]), (0.21, 100, vec![]), (1.0, 17_000, vec![Cause::Rate])] {
        let mut d = Sender::new();
        d.send((620.0 / every) as usize, every, size, Sent::Other);
        assert_eq!(d.causes(), cause, "{every} {size}");
    }
    let mut d = Sender::new();
    for _ in 0..10 {
        d.send(5 * 60 * 6, 1.0 / 6.0, 100, Sent::Other); // over it for 5 minutes, then normal for 2
        d.send(120, 1.0, 100, Sent::Other);
    }
    assert_eq!(d.alarms, []);
}

#[test]
fn a_day_is_a_day() {
    let mut d = Sender::new();
    d.limits.alarm_messages = 1e9;
    d.send(100, 0.4, 49_000, Sent::Other);
    d.limits.alarm_bytes = 1e9;
    d.send(1_100, 0.4, 49_800, Sent::Other); // 50,000 bytes each: 60 MB in all
    assert_eq!(d.causes(), [Cause::Day]); // once
    d.day += 1;
    d.send(900, 0.4, 49_800, Sent::Other);
    assert_eq!(d.causes(), [Cause::Day]);
    d.send(4_000, 0.4, 49_800, Sent::Other);
    assert_eq!(d.causes(), [Cause::Day, Cause::Day, Cause::DayFlood]);
}

/// What it may send while held has a limit too. A release is a new beginning, for all of it.
#[test]
fn held_and_released() {
    let mut d = Sender::new();
    d.meter.set_released(false);
    d.send(4_990, 0.1, 800, Sent::Control); // 1,000 bytes each
    d.limits.alarm_messages = 1e9; // that alarm isn't the point here
    d.alarms.clear();
    d.send(100, 0.1, 800, Sent::Other); // dropped by the node, and doesn't count for this limit
    assert_eq!((d.dropped, d.causes()), (0, vec![]));
    d.send(20, 0.1, 800, Sent::Firmware);
    assert_eq!((d.dropped, d.causes()), (10, vec![Cause::HeldFlood]));
    d.meter.set_released(true);
    d.send(20, 0.1, 800, Sent::Control);
    assert_eq!(d.dropped, 10);
    d.meter.set_released(true); // said again every 2 s: it changes nothing
    d.send(49_970, 0.1, 800, Sent::Other);
    assert_eq!(d.causes(), [Cause::HeldFlood]); // counted from the release
    d.send(200_000, 0.1, 800, Sent::Other);
    assert_eq!(d.causes(), [Cause::HeldFlood, Cause::Day, Cause::DayFlood]);
    d.meter.set_released(false);
    d.meter.set_released(true);
    d.send(200_001, 0.1, 800, Sent::Other); // again too much on the same day
    assert_eq!(d.causes()[3..], [Cause::Day, Cause::DayFlood]);
}

#[test]
fn connecting_again_and_again() {
    let mut d = Sender::new();
    let mut connect = |every, n| {
        (0..n)
            .filter_map(|_| {
                d.now += Duration::from_secs(every);
                d.meter.connected(&d.limits, d.now)
            })
            .count()
    };
    assert_eq!(connect(30, 200), 0); // as a bad network does: 20 in 10 minutes
    assert_eq!(connect(5, 60), 1);
}

/// Which right it takes to send. What is only close to a protected topic is protected too.
#[test]
fn rights_to_send() {
    for (topic, right) in [
        ("register/ack", Right::Register),
        ("register", Right::Register),
        ("cfg/change", Right::Configure),
        ("cfg", Right::Configure),
        ("config/telemetry", Right::Configure),
        ("maint", Right::Maintain),
        ("maint/x", Right::Maintain),
        ("fw/1.3.0/B/0", Right::Firmware),
        ("cmd", Right::Command),
        ("cfgs/x", Right::Command),
        ("x/maint", Right::Command),
        ("/maint", Right::Command),
        ("", Right::Command),
    ] {
        assert_eq!(Right::to_send(topic), right, "{topic}");
    }
}

/// Which topics each right reads: the answers to what it sends. A right that sends other things reads nothing.
#[test]
fn rights_to_read() {
    let reads = |rights: &str| {
        let callers = parse(&format!("x {} {rights}", "ab".repeat(32))).unwrap();
        callers.into_values().next().unwrap().reads()
    };
    let (settings, all) = (vec!["register", "cfg", "config"], vec!["register", "cfg", "config", "health"]);
    for (rights, topics) in [
        ("read", None),
        ("observe,read", None),
        ("register", Some(settings.clone())),
        ("configure", Some(settings.clone())),
        ("register,configure", Some(settings)),
        ("observe", Some(vec!["health"])),
        ("observe,configure", Some(all)),
        ("command,maintain,firmware,restrict,release,audit", Some(vec![])),
    ] {
        assert_eq!(reads(rights), topics, "{rights}");
    }
}

/// One mistake, and none of the file counts. The error never shows the line, which may hold a token.
#[test]
fn a_file_of_tokens() {
    let (a, b) = ("ab".repeat(32), "cd".repeat(32));
    let good = format!("# a comment\n\n  one {a} observe,restrict\nother-2 {b} node\n");
    let callers = parse(&good).unwrap();
    let one = &callers[&[0xab; 32]];
    assert!(one.name == "one" && one.may(Right::Observe) && one.may(Right::Restrict) && !one.may(Right::Release));
    assert!(callers[&[0xcd; 32]].may(Right::Node));
    let c = "ef".repeat(32);
    for bad in [
        String::new(),
        "# nothing".into(),
        format!("{good}secret-word"),
        format!("{good}x {c}"),
        format!("{good}x secret-word read"),
        format!("{good}x {} read", &c[2..]),
        format!("{good}x {}zz read", &c[2..]),
        format!("{good}x {a} read"), // twice the same
        format!("one {c} everything"),
        format!("one {c} read,"),
        format!("one {c} Read"),
        format!("one {c} read more"),
        format!("one {c} node,read"),
        format!("o\u{1b}ne {c} read"),
    ] {
        let e = parse(&bad).unwrap_err().to_string();
        assert!(!e.contains("secret-word") && !e.contains(&c), "{e}");
    }
}

/// One serial number, of the characters that the client allows.
#[test]
fn identity() {
    let longest = "AZaz09._:-".repeat(6) + "ABCD";
    for good in ["1", "SN-1", &longest] {
        assert_eq!(tls::the_one(&[good.as_bytes()]), Some(good));
    }
    assert_eq!(tls::the_one(&[]), None);
    assert_eq!(tls::the_one(&[b"SN-1", b"SN-2"]), None);
    assert_eq!(tls::the_one(&[b"SN-1", b""]), None); // an empty one counts too
    assert_eq!(tls::the_one(&[(longest + "E").as_bytes()]), None);
    for c in (0..=255).filter(|c: &u8| !c.is_ascii_alphanumeric() && !b"._:-".contains(c)) {
        assert_eq!(tls::the_one(&[&[b'S', c, b'1']]), None, "{c}");
    }
    assert_eq!(tls::the_one(&[b""]), None);
}

/// Whatever a stranger sends: no panic, and what we write we can read.
/// Changes good packets at random; it isn't guided by coverage.
#[test]
fn random_input() {
    let good: [&[u8]; 6] = [
        b"\x10\x21\0\x04MQTT\x05\x0e\0\x3c\0\0\x03dev\x07\x18\0\0\0\x05\x01\x01\0\x03a/b\0\x02xy",
        b"\x10\x10\0\x04MQTT\x05\x02\0\x3c\0\0\x03dev",
        b"\x10\x1a\0\x04MQTT\x05\x02\0\x3c\x0a\x27\0\0\0\x64\x26\0\0\0\0\0\x03dev",
        b"\x32\x0a\0\x03a/b\0\x07\0xy",
        b"\x30\x1a\0\x03a/b\x12\x01\x01\x02\0\0\x0e\x10\x03\0\x03a/b\x08\0\x02c/xy",
        b"\x82\x09\0\x01\0\0\x03a/b\0",
    ];
    let mut state = 88172645463325252u64;
    let mut random = move |n: usize| {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state as usize % n
    };
    let seconds = std::env::var("FUZZ_S").ok().and_then(|s| s.parse().ok()).unwrap_or(1);
    let (end, mut n) = (Instant::now() + Duration::from_secs(seconds), 0u64);
    while Instant::now() < end {
        n += 1;
        let mut data = good[random(good.len())].to_vec();
        for _ in 0..random(6) {
            let at = random(data.len());
            match random(4) {
                0 => data[at] = random(256) as u8,
                1 => data[at] ^= 1 << random(8),
                2 => data.insert(at, random(256) as u8),
                _ => data.truncate(at + 1),
            }
        }
        let mut buffer = BytesMut::from(&data[..]);
        while let Ok(Some((first, body))) = take_packet(&mut buffer, 1 << 17) {
            let _ = read_connect(body.clone());
            for v in [V311, V5] {
                let _ = read_filters(body.clone(), v, true);
                let _ = read_filters(body.clone(), v, false);
                if let Ok(p) = read_publish(first & 15, body.clone(), v) {
                    let about = if p.about.fits() { p.about } else { About::default() }; // as src/node.rs sees to
                    let mut again = BytesMut::from(&write_publish(&p.topic, &about, &p.payload, v)[..]);
                    let (_, body) = take_packet(&mut again, 1 << 28).unwrap().unwrap();
                    let q = read_publish(0, body, v).unwrap();
                    assert_eq!((q.topic, q.about, q.payload), (p.topic, about, p.payload));
                }
            }
        }
    }
    println!("{n} inputs");
}

/// The limits on the HTTPS port. The clock stands still, and jumps when everybody sleeps.
async fn closes_after(c: &Connection) -> Option<u64> {
    let start = tokio::time::Instant::now();
    tokio::time::timeout(Duration::from_secs(1000), c.overdue()).await.ok().map(|_| start.elapsed().as_secs())
}

#[tokio::test(start_paused = true)]
async fn a_connection_has_so_much_time() {
    let callers = parse(&format!("monitoring {} observe", "0".repeat(64))).unwrap();
    let (all, monitoring) = (Connections::default(), callers.values().next().unwrap());
    let c = all.enter([127, 0, 0, 1].into());
    tokio::time::advance(Duration::from_secs(4)).await;
    c.took(); // an answer without a token gives no more time
    c.stuck();
    assert_eq!(closes_after(&c).await, Some(6));
    let c = all.enter([127, 0, 0, 1].into());
    assert!(all.admit(&c, monitoring));
    assert_eq!(closes_after(&c).await, Some(30)); // for the rest of the request
    c.asked();
    assert_eq!(closes_after(&c).await, None); // while we work on it
    c.took();
    assert_eq!(closes_after(&c).await, Some(120)); // idle
    c.stuck();
    tokio::time::advance(Duration::from_secs(20)).await;
    c.stuck(); // still
    assert_eq!(closes_after(&c).await, Some(10));
    c.took(); // it reads on
    assert_eq!(closes_after(&c).await, Some(120));
}

#[tokio::test(start_paused = true)]
async fn the_oldest_stranger_goes_and_a_service_has_its_share() {
    let line = |name, digit: &str, right| format!("{name} {} {right}\n", digit.repeat(64));
    let callers = parse(&(line("one", "1", "read") + &line("two", "2", "read") + &line("nodes", "3", "node"))).unwrap();
    let [one, two, nodes] = ["one", "two", "nodes"].map(|n| callers.values().find(|c| c.name == n).unwrap().clone());
    let all = Connections::default();
    let new = || all.enter([127, 0, 0, 1].into());
    let mut strangers: Vec<_> = (0..STRANGERS).map(|_| new()).collect();
    assert_eq!(closes_after(&strangers[0]).await, Some(10));
    strangers.push(new());
    assert_eq!(closes_after(&strangers[0]).await, Some(0));
    assert!(!all.admit(&strangers[0], &one)); // too late
    strangers.iter().for_each(|c| all.leave(c));
    assert_eq!(all.open(), 0);

    let of_one: Vec<_> = (0..EACH_SERVICE).map(|_| new()).collect();
    assert!(of_one.iter().all(|c| all.admit(c, &one)));
    let late = new();
    assert!(!all.admit(&late, &one) && all.admit(&of_one[0], &one)); // it was let in already
    assert!(all.admit(&new(), &two));
    assert!((0..EACH_SERVICE + 1).all(|_| all.admit(&new(), &nodes)));
    all.leave(&of_one[0]);
    assert!(all.admit(&late, &one));
}

#[tokio::test(start_paused = true)]
async fn a_service_waits_for_its_own_memory() {
    let line = |name, digit: &str, right| format!("{name} {} {right}\n", digit.repeat(64));
    let callers = parse(&(line("one", "1", "read") + &line("two", "2", "read") + &line("nodes", "3", "node"))).unwrap();
    let all = Connections::default();
    let connect = |name| {
        let c = all.enter([127, 0, 0, 1].into());
        assert!(all.admit(&c, callers.values().find(|c| c.name == name).unwrap()));
        c
    };
    let [one, again, two, node] = ["one", "one", "two", "nodes"].map(connect);
    assert!(all.enter([127, 0, 0, 1].into()).take(0).is_none()); // without a token
    let held = one.take(FOR_A_SERVICE - 10).unwrap();
    assert!(again.take(11).is_none() && again.take(10).is_some() && two.take(FOR_A_SERVICE).is_some());

    let start = tokio::time::Instant::now();
    let waits = async {
        let long = again.wait_for(20).await;
        (long.is_some(), start.elapsed().as_secs())
    };
    let meanwhile = async {
        tokio::time::sleep(Duration::from_secs(1)).await;
        assert!(one.take(5).is_none() && one.take(0).is_some()); // it doesn't pass the one that waits, unless it needs none
        assert_eq!(closes_after(&again).await, Some(29 + 30)); // no time for its request runs meanwhile
    };
    assert_eq!(tokio::join!(waits, meanwhile).0, (false, 30));
    drop(held);
    assert!(one.take(FOR_A_SERVICE * 2).is_some()); // more than there is: all of it
    let _held = node.take(FOR_THE_NODES).unwrap();
    let start = tokio::time::Instant::now();
    assert!(node.wait_for(1).await.is_none() && start.elapsed().as_secs() == 1);
}

/// Whether it was closed for somebody else.
async fn is_closed(n: &Newcomer) -> bool {
    tokio::time::timeout(Duration::ZERO, n.closed()).await.is_ok()
}

#[tokio::test(start_paused = true)]
async fn the_address_with_the_most_loses_its_oldest() {
    let door = Door::new(5, 0);
    let enter = |last| door.enter([10, 0, 0, last].into());
    let (device, stranger) = (enter(1), [enter(9), enter(9), enter(9), enter(9)]);
    assert_eq!(door.counts(), [5, 0, 0]);
    let late = enter(2); // another device: the stranger pays
    assert!(is_closed(&stranger[0]).await && !is_closed(&device).await && !is_closed(&late).await);
    let more = enter(9); // and for its own
    assert!(is_closed(&stranger[1]).await && !is_closed(&more).await && !is_closed(&device).await);
    [&stranger[2], &stranger[3], &more].iter().for_each(|n| door.leave(n));
    let others: Vec<_> = (3..7).map(enter).collect(); // each has one: the oldest of all goes
    assert!(is_closed(&device).await && !is_closed(&late).await && !is_closed(&others[0]).await);
    assert_eq!(door.counts(), [5, 3, 0]);
    door.leave(&stranger[0]); // again: no harm
    others.iter().chain([&late]).for_each(|n| door.leave(n));
    assert_eq!(door.counts()[0], 0);
}

#[tokio::test(start_paused = true)]
async fn handshakes_go_to_each_address_in_turn() {
    let door = std::sync::Arc::new(Door::new(1000, 10));
    let start = tokio::time::Instant::now();
    let order = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let come = |last: u8| {
        let (door, order, n) = (door.clone(), order.clone(), door.enter([10, 0, 0, last].into()));
        let kept = n.clone();
        tokio::spawn(async move {
            door.turn(&n).await;
            order.lock().unwrap().push((last, start.elapsed().as_millis() / 100));
        });
        kept
    };
    let stranger: Vec<_> = (0..80).map(|_| come(9)).collect(); // 8 seconds of work: the line is full
    tokio::task::yield_now().await;
    let devices = [come(1), come(1), come(2)];
    tokio::task::yield_now().await;
    assert_eq!(door.counts(), [80, 0, 3]); // the stranger's newest went
    assert!(is_closed(&stranger[79]).await && is_closed(&stranger[77]).await && !is_closed(&stranger[76]).await);
    for n in &devices {
        assert!(!is_closed(n).await);
    }
    let giver = door.clone();
    tokio::spawn(async move { giver.run().await });
    tokio::time::sleep(Duration::from_secs(20)).await;
    let order = order.lock().unwrap();
    assert_eq!(order[..6].iter().map(|x| x.0).collect::<Vec<_>>(), [9, 1, 2, 9, 1, 9]);
    assert_eq!(order.len(), 80);
    assert!((78..=80).contains(&order[79].1), "{:?}", order[79]); // ten a second
}

#[tokio::test(start_paused = true)]
async fn without_a_rate_there_is_no_line() {
    let door = Door::new(1000, 0);
    let n = door.enter([10, 0, 0, 1].into());
    assert!(tokio::time::timeout(Duration::ZERO, door.turn(&n)).await.is_ok());
}

/// With numbers for everybody, and of its own for the service `stop`.
fn sending() -> Sending {
    let share = |at_once, every_s| Share { at_once, every_s };
    let mut s = Sending::default();
    s.set(
        [
            (("".into(), Right::Command), [share(10.0, 1.0), share(1000.0, 0.01)]),
            (("".into(), Right::Maintain), [share(6.0, 3600.0), share(100.0, 6.0)]),
            (("stop".into(), Right::Command), [share(2.0, 1.0), share(f64::INFINITY, 1.0)]),
        ]
        .into(),
    );
    s
}

#[test]
fn a_service_sends_its_share_and_then_slowly() {
    let (mut s, start) = (sending(), Instant::now());
    let mut many = |service: &str, right, client: &str, after: f64| {
        (0..5000).filter(|_| s.take(service, right, client, start + Duration::from_secs_f64(after))).count()
    };
    assert_eq!([many("a", Right::Command, "d1", 0.0), many("a", Right::Command, "d1", 0.0)], [10, 0]);
    assert_eq!([many("a", Right::Command, "d2", 0.0), many("b", Right::Command, "d1", 0.0)], [10, 10]); // each its own
    assert_eq!([many("a", Right::Command, "d1", 0.9), many("a", Right::Command, "d1", 1.1)], [0, 1]);
    assert_eq!([many("a", Right::Command, "d1", 5.2), many("a", Right::Command, "d1", 1e6)], [4, 10]); // never more than that
    assert_eq!([many("a", Right::Maintain, "d1", 1e6), many("a", Right::Maintain, "d1", 1e6 + 7201.0)], [6, 2]);
    assert_eq!([many("a", Right::Command, "", 0.0), many("a", Right::Command, "", 1.0)], [1000, 100]);
    assert_eq!([many("stop", Right::Command, "d1", 0.0), many("stop", Right::Command, "", 0.0)], [2, 5000]);
    assert_eq!(many("stop", Right::Maintain, "d1", 0.0), 6); // where it has none of its own, everybody's
    assert_eq!(many("a", Right::Configure, "d1", 0.0), 0); // no number, nothing
}

#[test]
fn what_reached_no_device_is_given_back() {
    let (mut s, now) = (sending(), Instant::now());
    for _ in 0..100 {
        assert!(s.take("a", Right::Command, "d", now));
        s.give_back("a", Right::Command, "d");
    }
    s.give_back("a", Right::Command, "d"); // once too often is no way to more
    assert_eq!((0..20).filter(|_| s.take("a", Right::Command, "d", now)).count(), 10);
}

/// Or a node would remember every device that it ever had.
#[test]
fn a_full_share_is_forgotten() {
    let (mut s, start) = (sending(), Instant::now());
    for d in 0..100 {
        assert!(s.take("a", Right::Command, &d.to_string(), start) && s.take("a", Right::Maintain, &d.to_string(), start));
    }
    assert!(s.take("stop", Right::Command, "", start)); // it has no limit, so there is nothing to remember
    assert_eq!(s.forget(start), 200);
    assert_eq!(s.forget(start + Duration::from_secs(2)), 100);
    assert_eq!(s.forget(start + Duration::from_secs(3601)), 0);
}

#[test]
fn a_service_that_goes_on_is_one_alarm_in_a_while() {
    let (mut s, start) = (sending(), Instant::now());
    let told = (0..60).filter(|&t| s.tell("a", Cause::Commands, start + Duration::from_secs(t))).count();
    assert_eq!(told, 6);
    assert!(s.tell("a", Cause::Orders, start) && s.tell("b", Cause::Commands, start));
}

#[test]
fn what_is_counted() {
    let of = |topic: &str| limits::counted(&format!("c2d/SN-1/{topic}"));
    for (topic, right) in
        [("cmd", Right::Command), ("actuators/1", Right::Command), ("maint", Right::Maintain), ("maint/x", Right::Maintain)]
    {
        assert_eq!(of(topic), Some(right), "{topic}");
    }
    for topic in ["cfg/change", "config/x", "register/ack", "fw/1/A/0"] {
        assert_eq!(of(topic), None, "{topic}");
    }
}
