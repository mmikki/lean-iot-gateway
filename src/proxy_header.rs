//! The PROXY protocol, version 2, as HAProxy's send-proxy-v2-ssl-cn writes it.
//! For a load balancer that ends the TLS itself.

use crate::codec::{Error, Error::Malformed, Fields};
use bytes::BytesMut;

pub const SIGNATURE: &[u8] = b"\r\n\r\n\0\r\nQUIT\n";

/// The common name of the certificate HAProxy checked, or None if more bytes
/// are needed. Anything short of a checked certificate is an error.
pub fn take(buffer: &mut BytesMut) -> Result<Option<String>, Error> {
    if buffer.len() < 16 {
        return Ok(None);
    }
    let size = u16::from_be_bytes([buffer[14], buffer[15]]) as usize;
    let addresses = match buffer[13] {
        0x11 => 12, // TCP over IPv4
        0x21 => 36, // and IPv6
        _ => return Err(Malformed),
    };
    if &buffer[..12] != SIGNATURE || buffer[12] != 0x21 || size > 2048 {
        return Err(Malformed);
    }
    if buffer.len() < 16 + size {
        return Ok(None);
    }
    let mut f = Fields(buffer.split_to(16 + size).freeze());
    f.take(16 + addresses)?;
    while !f.0.is_empty() {
        let (kind, mut value) = (f.u8()?, Fields(f.binary()?));
        if kind != 0x20 {
            continue;
        }
        let (client, verify) = (value.u8()?, value.u32()?);
        if client & 1 == 0 || client & (2 | 4) == 0 || verify != 0 {
            break;
        }
        let mut names = Vec::new();
        while !value.0.is_empty() {
            let (kind, name) = (value.u8()?, value.binary()?);
            if kind == 0x22 {
                names.push(name);
            }
        }
        if let [name] = &names[..]
            && !name.is_empty()
        {
            return String::from_utf8(name.to_vec()).map(Some).map_err(|_| Malformed);
        }
        break;
    }
    Err(Malformed)
}
