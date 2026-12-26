//! Mutual TLS: who may connect, the server's certificate, which can be replaced
//! while devices stay connected, and the limit on new handshakes.

use crate::store::Result;
use rustls::crypto::aws_lc_rs::default_provider;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
use rustls::server::{ClientHello, NoServerSessionStorage, ResolvesServerCert, WebPkiClientVerifier};
use rustls::sign::CertifiedKey;
use rustls::{ClientConfig, RootCertStore, ServerConfig};
use std::sync::{Arc, RwLock};
use std::time::Duration;
use tokio::time::{Instant, sleep_until};
use tokio_rustls::TlsAcceptor;

/// The server's certificate and key, read from files again on SIGHUP.
#[derive(Debug)]
pub struct Certificate {
    files: (String, String),
    current: RwLock<Arc<CertifiedKey>>,
}

impl Certificate {
    pub fn open(cert: String, key: String) -> Result<Arc<Certificate>> {
        let current = RwLock::new(read(&cert, &key)?);
        Ok(Arc::new(Certificate { files: (cert, key), current }))
    }

    /// For new connections. If the files are bad, the old certificate stays.
    pub fn reload(&self) {
        match read(&self.files.0, &self.files.1) {
            Ok(new) => *self.current.write().unwrap() = new,
            Err(e) => eprintln!("keeping the old certificate: {e}"),
        }
    }
}

fn read(cert: &str, key: &str) -> Result<Arc<CertifiedKey>> {
    let chain = CertificateDer::pem_file_iter(cert)?.collect::<std::result::Result<Vec<_>, _>>()?;
    Ok(Arc::new(CertifiedKey::from_der(chain, PrivateKeyDer::from_pem_file(key)?, &default_provider())?)) // checks that they match
}

impl ResolvesServerCert for Certificate {
    fn resolve(&self, _: ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        Some(self.current.read().unwrap().clone())
    }
}

fn roots(file: &str) -> Result<RootCertStore> {
    let mut roots = RootCertStore::empty();
    for c in CertificateDer::pem_file_iter(file)? {
        roots.add(c?)?;
    }
    Ok(roots)
}

/// For the way to the database: checks its certificate and name.
pub fn client(ca: &str) -> Result<ClientConfig> {
    Ok(ClientConfig::builder_with_provider(Arc::new(default_provider()))
        .with_safe_default_protocol_versions()?
        .with_root_certificates(roots(ca)?)
        .with_no_client_auth())
}

/// Lets in only devices with a certificate from `client_ca`.
pub fn acceptor(certificate: Arc<Certificate>, client_ca: &str) -> Result<TlsAcceptor> {
    let provider = Arc::new(default_provider());
    let check = WebPkiClientVerifier::builder_with_provider(Arc::new(roots(client_ca)?), provider.clone()).build()?;
    let mut config = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()?
        .with_client_cert_verifier(check)
        .with_cert_resolver(certificate);
    config.send_tls13_tickets = 0; // lean-c-iot-client doesn't resume sessions
    config.session_storage = Arc::new(NoServerSessionStorage {});
    Ok(TlsAcceptor::from(Arc::new(config)))
}

/// The device's name: the first common name. Must become the serialNumber: T3 in docs/compatibility.md.
pub fn common_name(der: &[u8]) -> Option<String> {
    let (_, cert) = x509_parser::parse_x509_certificate(der).ok()?;
    let name = cert.subject().iter_common_name().next()?.as_str().ok()?;
    (!name.is_empty()).then(|| name.to_string())
}

/// New connections a second; the others wait in the backlog. 0: no limit.
pub struct Pace {
    every: Duration,
    next: Instant,
}

impl Pace {
    pub fn new(rate: u32) -> Pace {
        Pace { every: Duration::from_secs(1).checked_div(rate).unwrap_or_default(), next: Instant::now() }
    }

    pub async fn turn(&self) {
        if !self.every.is_zero() {
            sleep_until(self.next).await;
        }
    }

    pub fn taken(&mut self) {
        // Timers are only good to a millisecond or so: let it catch up a little.
        self.next = self.next.max(Instant::now() - Duration::from_millis(20)) + self.every;
    }
}
