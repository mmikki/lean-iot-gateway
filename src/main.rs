//! The gateway: its settings, and the loop that takes connections.
#![forbid(unsafe_code)]

mod access;
mod api;
mod codec;
mod device;
mod door;
mod https;
mod limits;
mod node;
mod store;
#[cfg(test)]
mod tests;
mod tls;

use node::{Node, Settings};
use std::sync::Arc;
use tokio::net::{TcpListener, TcpSocket};
use tokio::signal::unix::{SignalKind, signal};

#[tokio::main]
async fn main() -> std::process::ExitCode {
    match run().await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("lean-iot-gateway: {}", store::why(&*e));
            std::process::ExitCode::FAILURE
        }
    }
}

/// How many this process may have open. None if Linux doesn't say, or there is no limit.
fn open_files() -> Option<u64> {
    let limits = std::fs::read_to_string("/proc/self/limits").ok()?;
    limits.lines().find_map(|l| l.strip_prefix("Max open files"))?.split_whitespace().next()?.parse().ok()
}

async fn run() -> store::Result<()> {
    let env = |name: &str, otherwise: &str| std::env::var(name).ok().filter(|v| !v.is_empty()).unwrap_or(otherwise.into());
    // INSECURE=yes: for tests on one computer. Without it, whatever would be open is an error.
    let insecure = env("INSECURE", "") == "yes";
    match std::env::args().nth(1).as_deref() {
        None => {}
        // By the tables' owner, before the first start and after an update. The gateway itself has no right to.
        Some("create-tables") => {
            let store = store::Store::create_tables(&env("DB", ""), insecure).await?;
            warn(&store).await;
            return Ok(());
        }
        Some(_) => return Err("the only command is create-tables; without one, it runs the gateway".into()),
    }
    let needed = |name: &str, why: &str| match env(name, "") {
        none if none.is_empty() && !insecure => {
            Err(format!("{name} is missing: {why}. INSECURE=yes, for tests only, does without"))
        }
        value => Ok(value),
    };
    let port = env("HTTP_PORT", "8080");
    let certificate = |cert: String, key: &str| match cert {
        none if none.is_empty() => Ok(None),
        file => tls::Certificate::open(file, env(key, "")).map(Some),
    };
    // TLS_CERT, TLS_KEY, TLS_CLIENT_CA: files, for the devices.
    let for_devices = certificate(needed("TLS_CERT", "any device could pose as another")?, "TLS_KEY")?;
    let acceptor = for_devices.clone().map(|c| tls::acceptor(c, &env("TLS_CLIENT_CA", ""))).transpose()?;
    // HTTP_CERT, HTTP_KEY: for the services and the other nodes, not the certificate that devices see.
    // HTTP_CA: who signed the other nodes'.
    let for_services = certificate(needed("HTTP_CERT", "tokens could be read on their way")?, "HTTP_KEY")?;
    let peers = tls::peers(&needed("HTTP_CA", "another computer could pose as a node, and be sent its token")?, insecure)?;
    // TOKENS: who may do what. NODE_TOKEN: this node's own. Always needed.
    let access = access::Access::open(env("TOKENS", ""), env("NODE_TOKEN", ""))?;
    let scheme = if for_services.is_some() { "https" } else { "http" };
    let url = env("NODE_URL", &format!("{scheme}://127.0.0.1:{port}")); // where the others find it
    if !insecure && !url.starts_with("https://") {
        return Err("NODE_URL must begin with https://".into());
    }
    // HANDSHAKES: new ones a second. 0: no limit.
    let cores = std::thread::available_parallelism().map_or(1, |n| n.get());
    let rate = env("HANDSHAKES", &(cores * door::EACH_CORE).to_string()).parse::<u32>()? as usize;
    let files = open_files().unwrap_or(u64::MAX);
    let places = door::PLACES.min((files / 4) as usize); // the rest is for connected devices, and the services
    let settings = Settings {
        url,
        max_qos: env("MAX_QOS", "0").parse::<u8>()?.min(1),
        // BUFFER_MB: for messages that wait for the database. The largest message needs a part of one.
        buffer_size: env("BUFFER_MB", "64").parse::<usize>()?.clamp(1, 4095) << 20,
        tls: acceptor,
        peers,
        access,
        door: door::Door::new(places, rate),
    };
    let store = store::Store::open(&env("DB", ""), insecure).await?;
    let node = Arc::new(Node::new(store, settings));
    let web = TcpListener::bind(format!("0.0.0.0:{port}")).await?;
    let api = api::api(node.clone());
    let https = for_services.clone().map(tls::for_services).transpose()?;
    tokio::spawn(https::serve(web, https, node.clone(), api));
    node.start().await?;
    warn(&node.store).await;
    let mqtt = TcpSocket::new_v4()?; // not TcpListener::bind: its backlog is 1,024
    mqtt.set_reuseaddr(true)?;
    mqtt.bind(format!("0.0.0.0:{}", env("MQTT_PORT", "1883")).parse()?)?;
    let mqtt = mqtt.listen(4096)?;
    // Before SIGHUP can come: unhandled, it would end the process.
    let mut hup = signal(SignalKind::hangup())?;
    if files < 4096 {
        eprintln!("warning: it may open only {files} files, and each connection takes one: docs/running.md");
    }
    tokio::spawn({
        let node = node.clone();
        async move { node.door.run().await }
    });
    eprintln!("ready");
    let (mut term, mut int) = (signal(SignalKind::terminate())?, signal(SignalKind::interrupt())?);
    loop {
        tokio::select! {
            accepted = mqtt.accept() => match accepted {
                Ok((socket, from)) => {
                    let _ = socket.set_nodelay(true); // small packets go at once
                    let device = Arc::new(device::Device::new(node.door.enter(from.ip()), node.down.clone()));
                    node.connected(&device);
                    tokio::spawn(device::serve(node.clone(), device, socket));
                }
                Err(e) => {
                    node.cannot_accept(&e);
                    tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                }
            },
            _ = hup.recv() => {
                for_devices.iter().chain(&for_services).for_each(|c| c.reload());
                node.access.reload();
            }
            _ = term.recv() => break,
            _ = int.recv() => break,
        }
    }
    drop(mqtt);
    node.stop().await;
    Ok(())
}

/// Whoever is left from before, or uses the same database server for something else.
async fn warn(store: &store::Store) {
    match store.others().await {
        Ok(others) if others.is_empty() => {}
        Ok(others) => eprintln!(
            "warning: these database users can stop the gateway, whatever they may read: {}. See docs/running.md",
            others.join(", ")
        ),
        Err(e) => eprintln!("warning: can't tell who else uses the database server: {e}"),
    }
}
