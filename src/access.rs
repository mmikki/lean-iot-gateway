//! Who may use the HTTP interface, and for what: docs/security.md. A caller is a service, never a person.
//!
//! The file of tokens has a line for each token, and never the token itself:
//!     NAME  SHA-256 OF THE TOKEN  RIGHT,RIGHT...
//! A caller may have two, so that one can be changed while the other works.

use crate::store::{Result, why};
use aws_lc_rs::digest::{SHA256, digest};
use hyper::header::HeaderValue;
use std::collections::HashMap;
use std::sync::{Arc, RwLock};

/// 256 random bits, in base64. Anything shorter was made by a person.
const SHORTEST: usize = 43;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Right {
    Observe,
    Read,
    Register,
    Configure,
    Command,
    Firmware,
    Maintain,
    Restrict,
    Release,
    Audit,
    Node,
}
use Right::*;

const NAMES: [(&str, Right); 11] = [
    ("observe", Observe),
    ("read", Read),
    ("register", Register),
    ("configure", Configure),
    ("command", Command),
    ("firmware", Firmware),
    ("maintain", Maintain),
    ("restrict", Restrict),
    ("release", Release),
    ("audit", Audit),
    ("node", Node),
];

impl Right {
    pub fn name(self) -> &'static str {
        NAMES.iter().find(|(_, r)| *r == self).map_or("", |(n, _)| n)
    }

    /// To send to a topic below c2d/{serial}/. Decided by its first level, so that nothing close to a
    /// configuration or an order passes as a command.
    pub fn to_send(topic: &str) -> Right {
        match topic.split('/').next().unwrap_or_default() {
            "register" => Register,
            "cfg" | "config" => Configure, // the client's reconciled and simple models
            "fw" => Firmware,
            "maint" => Maintain,
            _ => Command,
        }
    }
}

#[derive(Debug)]
pub struct Caller {
    pub name: String,
    rights: Vec<Right>,
}

impl Caller {
    pub fn may(&self, right: Right) -> bool {
        self.rights.contains(&right)
    }

    /// The first levels of the topics below d2c/{serial}/ that it may read: the answers to what it sends. None: all.
    pub fn reads(&self) -> Option<Vec<&'static str>> {
        if self.may(Read) {
            return None;
        }
        let mut topics = Vec::new();
        if self.may(Register) || self.may(Configure) {
            topics.extend(["register", "cfg", "config"]);
        }
        if self.may(Observe) {
            topics.push("health");
        }
        Some(topics)
    }
}

type Callers = HashMap<[u8; 32], Arc<Caller>>;

fn hash(token: &str) -> [u8; 32] {
    digest(&SHA256, token.as_bytes()).as_ref().try_into().expect("SHA-256 has 32 bytes")
}

/// All of it or nothing: half a list could leave out the line that somebody just corrected.
pub fn parse(file: &str) -> Result<Callers> {
    let mut callers = Callers::new();
    for (i, line) in file.lines().enumerate().filter(|(_, l)| !l.trim().is_empty() && !l.trim_start().starts_with('#')) {
        let wrong = |why: &str| format!("tokens, line {}: {why}", i + 1); // never the line: somebody may put a token there
        let [name, hash, rights] = line.split_whitespace().collect::<Vec<_>>()[..] else {
            return Err(wrong("expected a name, a hash and rights").into());
        };
        if !name.bytes().all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c)) {
            return Err(wrong("a name has only letters, digits, and - _ .").into());
        }
        let mut key = [0; 32];
        hex::decode_to_slice(hash, &mut key).map_err(|_| wrong("the hash must be 64 hexadecimal digits"))?;
        let find = |r: &str| NAMES.iter().find(|(n, _)| *n == r).map(|(_, r)| *r).ok_or_else(|| wrong("no such right"));
        let rights = rights.split(',').map(find).collect::<std::result::Result<Vec<_>, _>>()?;
        if rights.contains(&Node) && rights.len() > 1 {
            return Err(wrong("`node` can send anything, so it goes with no other right").into());
        }
        if callers.insert(key, Arc::new(Caller { name: name.into(), rights })).is_some() {
            return Err(wrong("the same token twice").into());
        }
    }
    if callers.is_empty() { Err("no tokens".into()) } else { Ok(callers) }
}

struct Current {
    callers: Callers,
    own: HeaderValue, // what this node says to the others
}

/// Read from files again on SIGHUP.
pub struct Access {
    tokens: String,
    own: String,
    current: RwLock<Current>,
}

impl Access {
    pub fn open(tokens: String, own: String) -> Result<Access> {
        let current = RwLock::new(read(&tokens, &own)?);
        Ok(Access { tokens, own, current })
    }

    /// If the files are bad, the old tokens stay.
    pub fn reload(&self) {
        match read(&self.tokens, &self.own) {
            Ok(new) => *self.current.write().unwrap() = new,
            Err(e) => eprintln!("keeping the old tokens: {}", why(&*e)),
        }
    }

    pub fn find(&self, token: &str) -> Option<Arc<Caller>> {
        // Looked up by its hash, so the time it takes says nothing about the right one.
        if token.len() < SHORTEST { None } else { self.current.read().unwrap().callers.get(&hash(token)).cloned() }
    }

    pub fn own(&self) -> HeaderValue {
        self.current.read().unwrap().own.clone()
    }
}

fn read(tokens: &str, own: &str) -> Result<Current> {
    let open = |setting: &str, file: &str| std::fs::read_to_string(file).map_err(|e| format!("{setting}, {file:?}: {e}"));
    let callers = parse(&open("TOKENS", tokens)?)?;
    let own = open("NODE_TOKEN", own)?;
    let own = own.trim();
    if own.len() < SHORTEST || !callers.get(&hash(own)).is_some_and(|c| c.may(Node)) {
        return Err("NODE_TOKEN isn't among the tokens with the right `node`".into());
    }
    let mut own = HeaderValue::from_str(&format!("Bearer {own}"))?;
    own.set_sensitive(true); // not in any debug output
    Ok(Current { callers, own })
}
