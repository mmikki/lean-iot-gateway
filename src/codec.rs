//! The part of MQTT 3.1.1 and 5 the gateway needs.

use bytes::{Buf, Bytes, BytesMut};
use serde::{Deserialize, Serialize};

pub const CONNECT: u8 = 1;
pub const CONNACK: u8 = 2;
pub const PUBLISH: u8 = 3;
pub const PUBACK: u8 = 4;
pub const SUBSCRIBE: u8 = 8;
pub const SUBACK: u8 = 9;
pub const UNSUBSCRIBE: u8 = 10;
pub const UNSUBACK: u8 = 11;
pub const PINGREQ: u8 = 12;
pub const PINGRESP: u8 = 13;
pub const DISCONNECT: u8 = 14;
pub const V311: u8 = 4;
pub const V5: u8 = 5;

#[derive(Debug, PartialEq)]
pub enum Error {
    Malformed,
    Version,
    TooLarge,
}
use Error::Malformed;

pub struct Connect {
    pub version: u8,
    pub client_id: String,
    pub keepalive: u16,
    pub max_packet: usize, // the largest packet the client takes; 0: no limit
    pub will: Option<Will>,
}

/// What a device wants to be said when it is gone without a goodbye. Its QoS and whether to retain it say how to pass it on over MQTT,
/// and nobody gets it that way here.
pub struct Will {
    pub topic: String,
    pub about: About,
    pub payload: Bytes,
}

/// What MQTT 5 says about a message, as far as it is passed on. The names are those that services and nodes see: docs/messages.md.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct About {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content_type: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub text: bool, // the sender says that the payload is UTF-8. Nobody has checked it
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expires_s: Option<u32>,
}

/// Of a content type, in bytes: as much as lean-c-iot-client takes (IOTC_CONTENT_TYPE_MAX).
pub const LONGEST_TYPE: usize = 64;

impl About {
    pub fn is_nothing(&self) -> bool {
        *self == About::default()
    }

    /// What a service or a node may ask to send.
    pub fn fits(&self) -> bool {
        self.content_type.as_ref().is_none_or(|t| t.len() <= LONGEST_TYPE && !t.contains('\0')) && self.expires_s != Some(0)
    }

    /// As MQTT 5's properties, for a PUBLISH. At most 74 bytes, so their length takes one.
    fn written(&self) -> Vec<u8> {
        let mut out = vec![0];
        if self.text {
            out.extend([0x01, 1]);
        }
        if let Some(s) = self.expires_s {
            out.push(0x02);
            out.extend(s.to_be_bytes());
        }
        if let Some(t) = &self.content_type {
            out.push(0x03);
            out.extend((t.len() as u16).to_be_bytes());
            out.extend(t.as_bytes());
        }
        out[0] = out.len() as u8 - 1;
        out
    }
}

pub struct Publish {
    pub topic: String,
    pub about: About,
    pub payload: Bytes,
    pub qos: u8,
    pub retain: bool,
    pub packet_id: u16,
}

/// Takes one whole packet from the front, or None if more bytes are needed.
pub fn take_packet(buffer: &mut BytesMut, limit: usize) -> Result<Option<(u8, Bytes)>, Error> {
    let mut size = 0;
    for i in 0..4 {
        let Some(&b) = buffer.get(1 + i) else { return Ok(None) };
        size |= ((b & 127) as usize) << (7 * i);
        if b < 128 {
            let start = 2 + i;
            if start + size > limit {
                return Err(Error::TooLarge);
            }
            if buffer.len() < start + size {
                return Ok(None);
            }
            let mut packet = buffer.split_to(start + size).freeze();
            let first = packet[0];
            packet.advance(start);
            return Ok(Some((first, packet)));
        }
    }
    Err(Malformed)
}

/// Reads a packet's body. Every step can fail, and says so with `?`.
pub struct Fields(pub Bytes);

impl Fields {
    pub fn take(&mut self, n: usize) -> Result<Bytes, Error> {
        if n > self.0.len() { Err(Malformed) } else { Ok(self.0.split_to(n)) }
    }
    pub fn u8(&mut self) -> Result<u8, Error> {
        Ok(self.take(1)?[0])
    }
    pub fn u16(&mut self) -> Result<u16, Error> {
        Ok(self.take(2)?.get_u16())
    }
    pub fn u32(&mut self) -> Result<u32, Error> {
        Ok(self.take(4)?.get_u32())
    }
    pub fn binary(&mut self) -> Result<Bytes, Error> {
        let n = self.u16()?;
        self.take(n as usize)
    }
    fn string(&mut self) -> Result<String, Error> {
        let s = String::from_utf8(self.binary()?.to_vec()).map_err(|_| Malformed)?;
        if s.contains('\0') { Err(Malformed) } else { Ok(s) }
    }
    fn packet_id(&mut self) -> Result<u16, Error> {
        match self.u16()? {
            0 => Err(Malformed),
            n => Ok(n),
        }
    }
    fn properties(&mut self) -> Result<Fields, Error> {
        let mut size = 0;
        for i in 0..4 {
            let b = self.u8()?;
            size |= ((b & 127) as usize) << (7 * i);
            if b < 128 {
                return Ok(Fields(self.take(size)?));
            }
        }
        Err(Malformed)
    }
}

pub fn read_connect(body: Bytes) -> Result<Connect, Error> {
    let mut f = Fields(body);
    let name = f.string()?;
    let version = f.u8()?;
    if name != "MQTT" || (version != V311 && version != V5) {
        return Err(Error::Version);
    }
    let flags = f.u8()?;
    let (will, qos, retain) = (flags & 4 != 0, flags >> 3 & 3, flags & 0x20 != 0);
    if flags & 1 != 0 || qos == 3 || !will && (qos != 0 || retain) {
        return Err(Malformed);
    }
    let keepalive = f.u16()?;
    let mut max_packet = 0;
    if version == V5 {
        let mut p = f.properties()?;
        while !p.0.is_empty() {
            match p.u8()? {
                0x17 | 0x19 => drop(p.u8()?),
                0x21 | 0x22 => drop(p.u16()?),
                0x11 => drop(p.u32()?),
                0x27 => max_packet = p.u32()? as usize,
                0x15 | 0x16 => drop(p.binary()?),
                0x26 => drop((p.binary()?, p.binary()?)),
                _ => return Err(Malformed),
            }
        }
    }
    let client_id = f.string()?;
    let will = if will {
        let about = if version == V5 { read_about(f.properties()?, true)? } else { About::default() };
        Some(Will { topic: f.string()?, about, payload: f.binary()? })
    } else {
        None
    };
    Ok(Connect { version, client_id, keepalive, max_packet, will }) // a user name and password after it aren't used
}

pub fn read_publish(flags: u8, body: Bytes, version: u8) -> Result<Publish, Error> {
    let mut f = Fields(body);
    let topic = f.string()?;
    let qos = flags >> 1 & 3;
    let packet_id = match qos {
        0 => 0,
        3 => return Err(Malformed),
        _ => f.packet_id()?,
    };
    let about = if version == V5 { read_about(f.properties()?, false)? } else { About::default() };
    Ok(Publish { topic, about, payload: f.0, qos, retain: flags & 1 != 0, packet_id })
}

/// The three that are passed on, each at most once. The others are read, so that these are found, and dropped. A topic alias (0x23)
/// isn't one of them: CONNACK allows none. A will may ask for a delay (0x18), but never one that outlives the session, and here that
/// ends with the connection.
fn read_about(mut p: Fields, will: bool) -> Result<About, Error> {
    let (mut content_type, mut text, mut expires_s) = (None, None, None);
    while !p.0.is_empty() {
        let again = match p.u8()? {
            0x01 => text
                .replace(match p.u8()? {
                    0 => false,
                    1 => true,
                    _ => return Err(Malformed),
                })
                .is_some(),
            0x02 => expires_s.replace(p.u32()?).is_some(),
            0x03 => content_type.replace(p.string()?).is_some(),
            0x18 if will => p.u32().map(|_| false)?,
            0x08 | 0x09 => p.binary().map(|_| false)?,
            0x26 => p.binary().and(p.binary()).map(|_| false)?,
            _ => return Err(Malformed),
        };
        if again {
            return Err(Malformed);
        }
    }
    Ok(About { content_type, text: text.unwrap_or_default(), expires_s })
}

/// The packet identifier and topic filters of SUBSCRIBE (with options) or UNSUBSCRIBE.
pub fn read_filters(body: Bytes, version: u8, options: bool) -> Result<(u16, Vec<String>), Error> {
    let mut f = Fields(body);
    let packet_id = f.packet_id()?;
    if version == V5 {
        f.properties()?;
    }
    let mut filters = Vec::new();
    while !f.0.is_empty() {
        filters.push(f.string()?);
        if options {
            f.u8()?;
        }
    }
    if filters.is_empty() { Err(Malformed) } else { Ok((packet_id, filters)) }
}

pub fn packet(kind: u8, flags: u8, parts: &[&[u8]]) -> Vec<u8> {
    let size: usize = parts.iter().map(|p| p.len()).sum();
    let mut out = Vec::with_capacity(size + 5);
    out.push(kind << 4 | flags);
    let mut n = size;
    loop {
        let b = (n & 127) as u8;
        n >>= 7;
        if n == 0 {
            out.push(b);
            break;
        }
        out.push(b | 128);
    }
    for p in parts {
        out.extend_from_slice(p);
    }
    out
}

/// MQTT 3.1.1 can't say anything `about` it.
pub fn write_publish(topic: &str, about: &About, payload: &[u8], version: u8) -> Vec<u8> {
    let properties = if version == V5 { about.written() } else { Vec::new() };
    packet(PUBLISH, 0, &[&(topic.len() as u16).to_be_bytes(), topic.as_bytes(), &properties, payload])
}
