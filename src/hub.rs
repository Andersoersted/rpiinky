//! Only outbound connections. Device credentials never travel in URLs.
use crate::{
    random_key, setting,
    store::{digest, now, Receipt, Store},
    Agent, Frame,
};
use anyhow::{bail, ensure, Context, Result};
use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use inky_protocol::{
    valid_digest, valid_id, ClientMessage as Client, ServerMessage as Server, CONNECT_PATH,
    HEARTBEAT_SECS, MAX_FRAME, MAX_TEXT, PAIR_PATH,
};
use serde_json::json;
use std::{
    env, fs,
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    net::{lookup_host, TcpStream, UdpSocket},
    time::{sleep, timeout},
};
use tokio_tungstenite::{
    connect_async_with_config,
    tungstenite::{client::IntoClientRequest, protocol::WebSocketConfig, Message},
    MaybeTlsStream, WebSocketStream,
};
use url::Url;

type Socket = WebSocketStream<MaybeTlsStream<TcpStream>>;
const IO_LIMIT: Duration = Duration::from_secs(20);

fn base_url(value: &str, insecure: bool) -> Result<Url> {
    let url = Url::parse(value)?;
    let local = url
        .host_str()
        .is_some_and(|s| matches!(s, "127.0.0.1" | "[::1]" | "localhost"));
    ensure!(
        url.scheme() == "https" || (url.scheme() == "http" && (insecure || local)),
        "HTTPS required outside an isolated test network"
    );
    ensure!(
        url.has_host()
            && url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none(),
        "Invalid hub URL"
    );
    Ok(url)
}

fn credentials(store: &Store, base: &Url) -> Result<String> {
    // Bind the device credential to its original endpoint. Changing the hub
    // requires an explicit new pairing, never a silent credential redirect.
    let origin = digest(base.as_str().as_bytes());
    if let Ok(record) = fs::read_to_string(store.path("device.key")) {
        let (bound, key) = record
            .split_once('\n')
            .context("Invalid device credential")?;
        ensure!(
            bound == origin && key.starts_with("dev_") && key.len() == 47 && valid_id(key),
            "Mismatched device credential"
        );
        return Ok(key.into());
    }
    ensure!(
        !store.path("device.key").try_exists()?,
        "Cannot read device credential"
    );
    let key = format!("dev_{}", random_key()?);
    store.write("device.key", format!("{origin}\n{key}").as_bytes())?;
    Ok(key)
}

fn pairing_client(deadline: Duration) -> Result<reqwest::Client> {
    // Match the native trust store (including SSL_CERT_FILE) used by the WSS
    // connection. Do not silently add a second, independent set of roots.
    let roots = rustls_native_certs::load_native_certs()
        .certs
        .iter()
        .map(|cert| reqwest::Certificate::from_der(cert.as_ref()))
        .collect::<Result<Vec<_>, _>>()?;
    Ok(reqwest::Client::builder()
        .tls_certs_only(roots)
        .no_proxy()
        .timeout(deadline)
        .redirect(reqwest::redirect::Policy::none())
        .build()?)
}

async fn pair(agent: &Agent, base: &Url, key: &str) -> Result<()> {
    let confirmation = digest(key.as_bytes());
    if fs::read_to_string(agent.store.path("paired"))
        .ok()
        .as_deref()
        == Some(&confirmation)
    {
        return Ok(());
    }
    let token = env::var("INKY_PAIRING_TOKEN").context("No invitation installed")?;
    ensure!(
        token.starts_with("pair_") && token.len() == 48 && valid_id(&token),
        "Invalid invitation"
    );
    let mut info = agent.info();
    let remote = lookup_host((
        base.host_str().unwrap().trim_matches(['[', ']']),
        base.port_or_known_default().unwrap(),
    ))
    .await?
    .next()
    .context("Hub not found")?;
    let any: IpAddr = if remote.is_ipv6() {
        Ipv6Addr::UNSPECIFIED.into()
    } else {
        Ipv4Addr::UNSPECIFIED.into()
    };
    let udp = UdpSocket::bind((any, 0)).await?;
    udp.connect(remote).await?;
    info.address = udp.local_addr()?.ip().to_string();
    let mut payload = serde_json::to_value(info)?;
    payload["phase"] = json!("ready");
    payload["device_hash"] = json!(confirmation);
    let response = pairing_client(IO_LIMIT)?
        .post(format!(
            "{}{PAIR_PATH}",
            base.as_str().trim_end_matches('/')
        ))
        .header("X-Inky-Key", token)
        .json(&payload)
        .send()
        .await?;
    // A previous POST might have consumed the invitation and lost its reply.
    // Only the authenticated socket handshake marks enrollment complete.
    ensure!(
        matches!(response.status().as_u16(), 200 | 401 | 409),
        "Invitation refused"
    );
    Ok(())
}

async fn send(socket: &mut Socket, msg: &Client) -> Result<()> {
    let data = serde_json::to_string(msg)?;
    ensure!(data.len() <= MAX_TEXT, "Oversized message");
    timeout(IO_LIMIT, socket.send(Message::Text(data.into()))).await??;
    Ok(())
}

async fn receive(socket: &mut Socket) -> Result<Message> {
    let message = socket.next().await.context("Hub disconnected")??;
    ensure!(
        !matches!(message, Message::Close(_)),
        "Hub closed connection"
    );
    if matches!(message, Message::Ping(_)) {
        timeout(IO_LIMIT, socket.flush()).await??;
    }
    Ok(message)
}

async fn binary(socket: &mut Socket) -> Result<Bytes> {
    loop {
        match receive(socket).await? {
            Message::Binary(b) => return Ok(b),
            Message::Ping(_) | Message::Pong(_) => continue,
            _ => bail!("Expected a binary frame"),
        }
    }
}

fn ack(r: Receipt) -> Client {
    Client::Ack {
        id: r.id,
        sha256: r.sha256,
        matched: r.matched,
    }
}

fn replay(
    agent: &Agent,
    id: &str,
    hash: &str,
    profile: &str,
    force: bool,
) -> Result<Option<Client>> {
    if let Some(mut r) = agent.store.confirmed(&agent.panel.fingerprint()) {
        if r.id == id {
            ensure!(
                r.sha256 == hash && r.profile == profile,
                "Conflicting delivery identifier"
            );
            return Ok(Some(ack(r)));
        }
        if !force && r.sha256 == hash && r.profile == profile {
            r.id = id.into();
            r.matched = true;
            agent.store.commit(&r, None)?;
            return Ok(Some(ack(r)));
        }
    }
    Ok(None)
}

async fn offer(agent: &Agent, socket: &mut Socket, msg: Server) -> Result<Client> {
    let Server::Offer {
        id,
        sha256,
        size,
        force,
        resolution,
        profile,
    } = msg
    else {
        bail!("Expected offer")
    };
    ensure!(valid_id(&id), "Invalid delivery id");
    eprintln!("delivery={id} event=offer");
    if !valid_digest(&sha256)
        || !(1..=MAX_FRAME).contains(&size)
        || resolution != agent.panel.resolution
        || profile.is_empty()
        || profile.len() > 256
    {
        return Ok(Client::Failed {
            id,
            reason: "invalid_offer".into(),
        });
    }
    if let Some(reply) = replay(agent, &id, &sha256, &profile, force)? {
        return Ok(reply);
    }
    send(socket, &Client::Need { id: id.clone() }).await?;
    let bytes = timeout(Duration::from_secs(45), binary(socket)).await??;
    if bytes.len() != size || digest(&bytes) != sha256 {
        return Ok(Client::Failed {
            id,
            reason: "digest_mismatch".into(),
        });
    }
    let frame = Frame {
        id: id.clone(),
        profile,
        op: "show",
        portrait: false,
        bytes,
    };
    // Keep serving WebSocket control frames during slow panel refreshes. If
    // the session ends, finish and persist this work before reconnecting.
    let display = agent.display(frame);
    tokio::pin!(display);
    let result = loop {
        tokio::select! {
            result=&mut display=>break result,
            incoming=receive(socket)=>match incoming {
                Ok(Message::Ping(_)|Message::Pong(_))=>(),
                _=>{let _=display.await; bail!("Interrupted during refresh")}
            }
        }
    };
    Ok(match result {
        Ok(r) => ack(r),
        Err(e) => {
            eprintln!("delivery={id} event=refresh_failed error={e}");
            Client::Failed {
                id,
                reason: "display_error".into(),
            }
        }
    })
}

// A repeated command is a request for the previous result. Never issue the
// reboot twice, even if its acknowledgement was lost.
#[derive(serde::Serialize, serde::Deserialize)]
struct Operation {
    id: String,
    command: String,
    requested: u64,
    boot: String,
}

fn boot_id() -> String {
    fs::read_to_string("/proc/sys/kernel/random/boot_id").unwrap_or_default()
}

fn maintenance(store: &Store, secure: bool, id: String, command: &str) -> Result<Client> {
    ensure!(valid_id(&id), "Invalid maintenance identifier");
    let mut status = "error";
    if secure {
        let path = store.path("maintenance.id");
        let previous: Option<Operation> = if path.try_exists()? {
            Some(serde_json::from_slice(&fs::read(path)?)?)
        } else {
            None
        };
        if let Some(prior) = previous.filter(|job| job.id == id) {
            ensure!(prior.command == command, "Conflicting command identifier");
            let restarted = boot_id() != prior.boot;
            let expired = now().saturating_sub(prior.requested) > 40 * 60;
            status = match fs::read_to_string(store.path("maintenance.result"))
                .unwrap_or_default()
                .trim()
            {
                "success" if command != "reboot" || restarted => "success",
                "error" => "error",
                _ if restarted || expired => "error",
                _ => "accepted",
            };
        } else if !store.path("maintenance.request").try_exists()? {
            let job = Operation {
                id: id.clone(),
                command: command.into(),
                requested: now(),
                boot: boot_id(),
            };
            store.remove("maintenance.result")?;
            store.write("maintenance.id", &serde_json::to_vec(&job)?)?;
            store.write("maintenance.request", format!("{command}\n").as_bytes())?;
            status = "accepted";
        }
    }
    Ok(Client::Result {
        id,
        status: status.into(),
    })
}

pub async fn failed_probe(store: &Store) {
    if store.path("paired").exists() {
        return;
    }
    let Ok(base) = base_url(
        &setting("INKY_HUB_URL", ""),
        setting("INKY_INSECURE_LAN", "0") == "1",
    ) else {
        return;
    };
    let Ok(token) = env::var("INKY_PAIRING_TOKEN") else {
        return;
    };
    if !token.starts_with("pair_") || !valid_id(&token) {
        return;
    }
    if let Ok(client) = pairing_client(Duration::from_secs(5)) {
        let _ = client
            .post(format!(
                "{}{PAIR_PATH}",
                base.as_str().trim_end_matches('/')
            ))
            .header("X-Inky-Key", token)
            .json(&json!({"phase":"display_error"}))
            .send()
            .await;
    }
}

async fn session(agent: &Agent, base: &Url, key: &str) -> Result<()> {
    timeout(IO_LIMIT, pair(agent, base, key)).await??;
    let secure = base.scheme() == "https";
    let mut endpoint = base.clone();
    endpoint
        .set_scheme(if secure { "wss" } else { "ws" })
        .map_err(|_| anyhow::anyhow!("Invalid scheme"))?;
    let mut request = format!("{}{CONNECT_PATH}", endpoint.as_str().trim_end_matches('/'))
        .into_client_request()?;
    request.headers_mut().insert("X-Inky-Key", key.parse()?);
    let config = WebSocketConfig::default()
        .max_message_size(Some(MAX_FRAME))
        .max_frame_size(Some(MAX_FRAME));
    let (mut socket, _) = timeout(
        IO_LIMIT,
        connect_async_with_config(request, Some(config), true),
    )
    .await??;
    let mut info = agent.info();
    info.address = socket.get_ref().get_ref().local_addr()?.ip().to_string();
    let shown = agent
        .store
        .confirmed(&agent.panel.fingerprint())
        .map(|r| r.id);
    send(&mut socket, &Client::Hello { info, shown }).await?;
    let mut ready = false;
    let mut last_input = Instant::now();
    let mut last_beat = Instant::now();
    loop {
        let period = Duration::from_secs(HEARTBEAT_SECS);
        let window = if ready {
            period.saturating_sub(last_beat.elapsed())
        } else {
            IO_LIMIT
        };
        let incoming = match timeout(window, receive(&mut socket)).await {
            Err(_) if ready && last_input.elapsed() < period * 2 => {
                last_beat = Instant::now();
                let metrics = agent.info().metrics;
                send(&mut socket, &Client::Heartbeat { metrics }).await?;
                if last_input.elapsed() >= period {
                    timeout(IO_LIMIT, socket.send(Message::Ping(Bytes::new()))).await??;
                }
                continue;
            }
            Err(_) => bail!("Hub did not reply"),
            Ok(result) => result?,
        };
        last_input = Instant::now();
        agent.status.lock().unwrap().last_contact = now();
        let data = match incoming {
            Message::Text(s) if s.len() <= MAX_TEXT => s,
            Message::Ping(_) | Message::Pong(_) => continue,
            _ => bail!("Unexpected hub message"),
        };
        let msg: Server = serde_json::from_str(&data)?;
        if let Server::Ready { orientation } = msg {
            if !ready {
                let proof = digest(key.as_bytes());
                if fs::read_to_string(agent.store.path("paired"))
                    .ok()
                    .as_deref()
                    != Some(&proof)
                {
                    agent.store.write("paired", proof.as_bytes())?;
                }
                ready = true;
            }
            let mut s = agent.status.lock().unwrap();
            s.orientation = orientation;
            s.connected = true;
            continue;
        }
        ensure!(ready, "Hub did not finish setup");
        let reply = match msg {
            Server::Offer { .. } => offer(agent, &mut socket, msg).await?,
            Server::Reboot { id } => maintenance(&agent.store, secure, id, "reboot")?,
            Server::Update { id, manifest } => {
                ensure!(valid_digest(&manifest), "Invalid manifest");
                maintenance(&agent.store, secure, id, &format!("update {manifest}"))?
            }
            Server::Ready { .. } => unreachable!(),
        };
        send(&mut socket, &reply).await?;
        last_input = Instant::now();
    }
}

pub async fn run(agent: Arc<Agent>) {
    let Ok(base) = base_url(
        &setting("INKY_HUB_URL", ""),
        setting("INKY_INSECURE_LAN", "0") == "1",
    ) else {
        eprintln!("No valid hub configured. Local dashboard remains read-only.");
        return;
    };
    let Ok(key) = credentials(&agent.store, &base) else {
        eprintln!("Device credential unavailable. Check the hub and state directory.");
        return;
    };
    let mut delay = 1;
    loop {
        let start = Instant::now();
        if session(&agent, &base, &key).await.is_err() {
            // WebSocket errors may contain headers or server-supplied payloads.
            eprintln!("Hub session ended. Retrying.");
        }
        agent.status.lock().unwrap().connected = false;
        if start.elapsed() > Duration::from_secs(60) {
            delay = 1
        }
        let jitter = getrandom::u32().unwrap_or_default() % 1000;
        sleep(Duration::from_millis(delay * 1000 + u64::from(jitter))).await;
        delay = (delay * 2).min(60);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn hub_url_and_credential_are_bound() {
        for s in [
            "https://user:pass@server",
            "http://server",
            "https://server/?token=1",
            "file:///tmp/url",
            "https://server/#fragment",
        ] {
            assert!(base_url(s, false).is_err());
        }
        assert!(base_url("http://server", true).is_ok());
        let dir = tempfile::tempdir().unwrap();
        let db = Store(dir.path().into());
        let base = base_url("https://server/path", false).unwrap();
        let first = credentials(&db, &base).unwrap();
        assert_eq!(first, credentials(&db, &base).unwrap());
        assert_eq!(
            fs::metadata(db.path("device.key"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        assert!(credentials(&db, &base_url("https://replacement/", false).unwrap()).is_err());
    }

    #[test]
    fn only_a_secure_maintenance_request_can_reach_the_helper() {
        let dir = tempfile::tempdir().unwrap();
        let db = Store(dir.path().into());
        let request = db.path("maintenance.request");
        let run = |secure| maintenance(&db, secure, "id-1".into(), "reboot").unwrap();
        let expected = |status: &str| Client::Result {
            id: "id-1".into(),
            status: status.into(),
        };
        assert_eq!(run(false), expected("error"));
        assert!(!request.exists());
        assert_eq!(run(true), expected("accepted"));
        assert_eq!(fs::read_to_string(&request).unwrap(), "reboot\n");
        fs::remove_file(&request).unwrap();
        assert_eq!(run(true), expected("accepted"));
        assert!(!request.exists());
        db.write("maintenance.result", b"error\n").unwrap();
        assert_eq!(run(true), expected("error"));
        assert!(!request.exists());
    }
}
