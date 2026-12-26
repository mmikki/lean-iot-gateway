//! The parsers and small rules alone. Everything else is tested from outside, in tests/.

use crate::access::{Right, parse};
use crate::codec::{Error::Malformed, *};
use crate::{limits, proxy_header, tls};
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
    let mut wrong = Vec::new();
    for x in &examples {
        let (data, version, name) =
            (unhex(&x["hex"]), x["version"].as_u64().unwrap_or(0) as u8, format!("{}: {}", x["kind"], x["name"]));
        let body = Bytes::from(data.clone());
        let got = match x["kind"].as_str().unwrap() {
            "connect" => read_connect(body)
                .map(|c| json!({"version": c.version, "client_id": c.client_id, "keepalive": c.keepalive, "max_packet": c.max_packet})),
            "publish" => read_publish(x["flags"].as_u64().unwrap() as u8, body, version).map(|p| {
                json!({"topic": p.topic, "payload": spaced(&p.payload), "qos": p.qos, "packet_id": p.packet_id, "retain": p.retain})
            }),
            "filters" => read_filters(body, version, x["options"].as_bool().unwrap())
                .map(|(packet_id, filters)| json!({"packet_id": packet_id, "filters": filters})),
            "proxy" => proxy_header::take(&mut BytesMut::from(&data[..])).map(|name| json!(name)),
            "write" => {
                if write_publish(x["topic"].as_str().unwrap(), &unhex(&x["payload"]), version) != data {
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
    let header = [proxy_header::SIGNATURE, b"\x21\x11\0\x1b", &[0; 12], b"\x20\0\x0c\x07\0\0\0\0\x22\0\x04SN-1"].concat();
    let good: [&[u8]; 5] = [
        b"\x10\x10\0\x04MQTT\x05\x02\0\x3c\0\0\x03dev",
        b"\x10\x1a\0\x04MQTT\x05\x02\0\x3c\x0a\x27\0\0\0\x64\x26\0\0\0\0\0\x03dev",
        b"\x32\x0a\0\x03a/b\0\x07\0xy",
        b"\x82\x09\0\x01\0\0\x03a/b\0",
        &header,
    ];
    assert_eq!(proxy_header::take(&mut BytesMut::from(&header[..])), Ok(Some("SN-1".into())));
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
        let _ = proxy_header::take(&mut BytesMut::from(&data[..]));
        let mut buffer = BytesMut::from(&data[..]);
        while let Ok(Some((first, body))) = take_packet(&mut buffer, 1 << 17) {
            let _ = read_connect(body.clone());
            for v in [V311, V5] {
                let _ = read_filters(body.clone(), v, true);
                let _ = read_filters(body.clone(), v, false);
                if let Ok(p) = read_publish(first & 15, body.clone(), v) {
                    let mut again = BytesMut::from(&write_publish(&p.topic, &p.payload, v)[..]);
                    let (_, body) = take_packet(&mut again, 1 << 28).unwrap().unwrap();
                    let q = read_publish(0, body, v).unwrap();
                    assert_eq!((q.topic, q.payload), (p.topic, p.payload));
                }
            }
        }
    }
    println!("{n} inputs");
}
