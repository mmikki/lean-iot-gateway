//! Mutual TLS: who may connect, the server's certificate, which can be replaced
//! while devices stay connected, and the limit on new handshakes.

use crate::store::{Result, why};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::client::legacy::connect::HttpConnector;
use rustls::client::danger::HandshakeSignatureValid;
use rustls::crypto::aws_lc_rs::default_provider;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, UnixTime, pem::PemObject};
use rustls::server::danger::{ClientCertVerified, ClientCertVerifier};
use rustls::server::{ClientHello, NoServerSessionStorage, ResolvesServerCert, WebPkiClientVerifier};
use rustls::sign::CertifiedKey;
use rustls::{
    CertificateError, ClientConfig, DigitallySignedStruct, DistinguishedName, RootCertStore, ServerConfig, SignatureScheme,
};
use std::net::SocketAddr;
use std::sync::{Arc, RwLock};
use std::time::Duration;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::mpsc;
use tokio::time::{Instant, sleep, sleep_until, timeout};
use tokio_rustls::{TlsAcceptor, server::TlsStream};
use x509_parser::oid_registry::OID_X509_SERIALNUMBER;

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
            Err(e) => eprintln!("keeping the old certificate: {}", why(&*e)),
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

/// rustls answers a certificate with a false or unknown signature with the alert `decrypt_error`. lean-c-iot-client doesn't take
/// that for a refusal, and would soon try again. This makes it `bad_certificate`.
fn refusal(e: rustls::Error) -> rustls::Error {
    #[allow(deprecated)] // rustls may still use the ones without a context
    match e {
        rustls::Error::InvalidCertificate(
            CertificateError::BadSignature
            | CertificateError::UnsupportedSignatureAlgorithm
            | CertificateError::UnsupportedSignatureAlgorithmContext { .. }
            | CertificateError::UnsupportedSignatureAlgorithmForPublicKeyContext { .. },
        ) => CertificateError::BadEncoding.into(),
        other => other,
    }
}

/// Besides the chain, checks that the certificate names one device. Here, and not after the handshake, so
/// that the device gets an alert. It then waits for minutes, not seconds, before it tries again.
#[derive(Debug)]
struct DeviceVerifier(Arc<dyn ClientCertVerifier>);

impl ClientCertVerifier for DeviceVerifier {
    fn verify_client_cert(
        &self,
        cert: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        now: UnixTime,
    ) -> std::result::Result<ClientCertVerified, rustls::Error> {
        let verified = self.0.verify_client_cert(cert, intermediates, now).map_err(refusal)?;
        serial_number(cert).map(|_| verified).ok_or(CertificateError::ApplicationVerificationFailure.into()) // access_denied
    }

    // The rest is as it was.
    fn offer_client_auth(&self) -> bool {
        self.0.offer_client_auth()
    }
    fn client_auth_mandatory(&self) -> bool {
        self.0.client_auth_mandatory()
    }
    fn root_hint_subjects(&self) -> &[DistinguishedName] {
        self.0.root_hint_subjects()
    }
    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> std::result::Result<HandshakeSignatureValid, rustls::Error> {
        self.0.verify_tls12_signature(message, cert, dss)
    }
    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> std::result::Result<HandshakeSignatureValid, rustls::Error> {
        self.0.verify_tls13_signature(message, cert, dss)
    }
    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.0.supported_verify_schemes()
    }
}

/// Lets in only devices with a certificate from `client_ca` that has one good serial number in its subject.
pub fn acceptor(certificate: Arc<Certificate>, client_ca: &str) -> Result<TlsAcceptor> {
    let provider = Arc::new(default_provider());
    let check = WebPkiClientVerifier::builder_with_provider(Arc::new(roots(client_ca)?), provider.clone()).build()?;
    let mut config = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()?
        .with_client_cert_verifier(Arc::new(DeviceVerifier(check)))
        .with_cert_resolver(certificate);
    config.send_tls13_tickets = 0; // lean-c-iot-client doesn't resume sessions
    config.session_storage = Arc::new(NoServerSessionStorage {});
    Ok(TlsAcceptor::from(Arc::new(config)))
}

/// The way to the other nodes. Their addresses come from the database, so whoever can write there could name a computer of
/// their own: it gets this node's token only with a certificate from `ca`.
pub fn peers(ca: &str, insecure: bool) -> Result<HttpsConnector<HttpConnector>> {
    let mut tcp = HttpConnector::new();
    tcp.set_nodelay(true);
    tcp.enforce_http(false);
    let roots = if ca.is_empty() { RootCertStore::empty() } else { roots(ca)? };
    let config = ClientConfig::builder_with_provider(Arc::new(default_provider()))
        .with_safe_default_protocol_versions()?
        .with_root_certificates(roots)
        .with_no_client_auth();
    let builder = HttpsConnectorBuilder::new().with_tls_config(config);
    let builder = if insecure { builder.https_or_http() } else { builder.https_only() };
    Ok(builder.enable_http1().wrap_connector(tcp))
}

/// HTTPS for services and other nodes. They prove themselves with a token (src/access.rs).
pub struct Https {
    ready: mpsc::Receiver<(TlsStream<TcpStream>, SocketAddr)>,
    address: SocketAddr,
}

impl Https {
    pub fn new(tcp: TcpListener, certificate: Arc<Certificate>) -> Result<Https> {
        let mut config = ServerConfig::builder_with_provider(Arc::new(default_provider()))
            .with_safe_default_protocol_versions()?
            .with_no_client_auth()
            .with_cert_resolver(certificate);
        config.alpn_protocols = vec![b"http/1.1".to_vec()];
        let acceptor = TlsAcceptor::from(Arc::new(config));
        let address = tcp.local_addr()?;
        let (done, ready) = mpsc::channel(16);
        tokio::spawn(async move {
            loop {
                let Ok((socket, from)) = tcp.accept().await else {
                    sleep(Duration::from_millis(50)).await;
                    continue;
                };
                let (acceptor, done) = (acceptor.clone(), done.clone());
                tokio::spawn(async move {
                    // each by itself: a slow one holds up nobody
                    let _ = socket.set_nodelay(true);
                    if let Ok(Ok(stream)) = timeout(Duration::from_secs(10), acceptor.accept(socket)).await {
                        let _ = done.send((stream, from)).await;
                    }
                });
            }
        });
        Ok(Https { ready, address })
    }
}

impl axum::serve::Listener for Https {
    type Io = TlsStream<TcpStream>;
    type Addr = SocketAddr;

    async fn accept(&mut self) -> (Self::Io, Self::Addr) {
        match self.ready.recv().await {
            Some(x) => x,
            None => std::future::pending().await, // never: the task above has no end
        }
    }

    fn local_addr(&self) -> std::io::Result<SocketAddr> {
        Ok(self.address)
    }
}

/// The device's identity: the serialNumber of the certificate's subject (T3 in docs/compatibility.md).
/// It isn't the certificate's own serial number.
pub fn serial_number(der: &[u8]) -> Option<String> {
    let (_, cert) = x509_parser::parse_x509_certificate(der).ok()?;
    let names: Vec<&[u8]> = cert.subject().iter_by_oid(&OID_X509_SERIALNUMBER).map(|a| a.attr_value().data).collect();
    the_one(&names).map(str::to_string)
}

/// None unless there is exactly one, and it can be a level of a topic. The client has the same rule.
pub fn the_one<'a>(names: &[&'a [u8]]) -> Option<&'a str> {
    let [name] = names else { return None };
    let good = |c: &u8| c.is_ascii_alphanumeric() || b"._:-".contains(c);
    if !(1..=64).contains(&name.len()) || !name.iter().all(good) {
        return None;
    }
    std::str::from_utf8(name).ok()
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
