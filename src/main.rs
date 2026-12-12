mod dashboard;
mod hub;
mod metrics;
mod store;
mod worker;

use anyhow::{bail, ensure, Context, Result};
use axum::body::Bytes;
use inky_protocol::DeviceInfo;
use std::{
    env, fs,
    net::SocketAddr,
    sync::{Arc, Mutex as StdMutex},
    time::{Duration, Instant},
};
use store::{digest, now, Receipt, Store};
use tokio::{
    net::TcpListener,
    sync::{Mutex, Notify},
};
use worker::{Panel, Worker};

enum Mode {
    Managed,
    Standalone(String),
}

struct Agent {
    mode: Mode,
    store: Store,
    panel: Panel,
    worker: Mutex<Worker>,
    worker_changed: Notify,
    metrics: StdMutex<metrics::Sampler>,
    status: StdMutex<Status>,
    info: DeviceInfo,
}

#[derive(Default, serde::Serialize)]
struct Status {
    connected: bool,
    last_contact: u64,
    orientation: String,
}

struct Frame {
    id: String,
    profile: String,
    op: &'static str,
    portrait: bool,
    bytes: Bytes,
}

impl Agent {
    fn info(&self) -> DeviceInfo {
        let mut info = self.info.clone();
        info.metrics = self.metrics.lock().unwrap().sample();
        info
    }

    async fn display(&self, frame: Frame) -> Result<Receipt> {
        let mut worker = match self.mode {
            Mode::Managed => self.worker.lock().await,
            Mode::Standalone(_) => self.worker.try_lock().context("busy")?,
        };
        self.store.write("refreshing", frame.id.as_bytes())?;
        let start = Instant::now();
        eprintln!("delivery={} event=worker_start", frame.id);
        let result = worker.show(frame.op, &frame.bytes, frame.portrait).await;
        self.worker_changed.notify_one();
        let converted = result?;
        eprintln!(
            "delivery={} event=worker_return elapsed_ms={}",
            frame.id,
            start.elapsed().as_millis()
        );
        let preview = if frame.op == "show" {
            frame.bytes
        } else {
            Bytes::from(converted)
        };
        let receipt = Receipt {
            id: frame.id,
            sha256: digest(&preview),
            png: preview.starts_with(b"\x89PNG\r\n\x1a\n"),
            panel: self.panel.fingerprint(),
            profile: frame.profile,
            shown_at: now(),
            matched: false,
        };
        self.store.commit(&receipt, Some(&preview))?;
        eprintln!(
            "delivery={} event=durable elapsed_ms={}",
            receipt.id,
            start.elapsed().as_millis()
        );
        Ok(receipt)
    }
}

fn setting(name: &str, default: &str) -> String {
    env::var(name).unwrap_or_else(|_| default.into())
}

fn random_key() -> Result<String> {
    use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes).map_err(|_| anyhow::anyhow!("Random source unavailable"))?;
    Ok(URL_SAFE_NO_PAD.encode(bytes))
}

fn read_info(panel: &Panel) -> DeviceInfo {
    let hostname = fs::read_to_string("/etc/hostname").unwrap_or_else(|_| "rpiinky".into());
    let os = fs::read_to_string("/etc/os-release").unwrap_or_default();
    let os = os
        .lines()
        .find_map(|s| s.strip_prefix("PRETTY_NAME="))
        .unwrap_or(env::consts::OS);
    DeviceInfo {
        hostname: hostname.trim().into(),
        model: panel.model.clone(),
        resolution: panel.resolution,
        version: format!("rpiinky {}", env!("CARGO_PKG_VERSION")),
        revision: setting("INKY_REVISION", env!("CARGO_PKG_VERSION")),
        inky_version: panel.inky_version.clone(),
        indexed_format: panel.indexed_format.clone(),
        os: os.trim_matches('"').into(),
        address: String::new(),
        metrics: Default::default(),
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    if env::args().nth(1).as_deref() == Some("--version") {
        println!("rpiinky {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    // Both HTTPS and WSS need the same TLS provider before the first connection.
    #[expect(
        deprecated,
        reason = "ring supports ARMv6 but lacks post-quantum algorithms"
    )]
    let provider = rustls::crypto::ring::default_provider();
    provider
        .install_default()
        .map_err(|_| anyhow::anyhow!("TLS provider already initialized"))?;
    let mode = match setting("INKY_MODE", "managed").as_str() {
        "managed" => Mode::Managed,
        "standalone" => {
            let token =
                env::var("INKY_LOCAL_TOKEN").context("Set INKY_LOCAL_TOKEN in standalone mode")?;
            ensure!(token.len() >= 16, "Standalone control key too short");
            Mode::Standalone(token)
        }
        _ => bail!("Invalid INKY_MODE"),
    };
    let bind: SocketAddr = setting("INKY_BIND", "0.0.0.0:80").parse()?;
    let store = Store(setting("INKY_STATE_DIR", "/var/lib/rpiinky").into());
    fs::create_dir_all(&store.0)?;
    let lease = fs::File::open(&store.0)?;
    lease
        .try_lock()
        .context("State directory is already in use")?;
    store.cleanup();
    let idle = match setting("INKY_WORKER_MODE", "warm").as_str() {
        "warm" => None,
        "on-demand" => Some(Duration::ZERO),
        "idle" => Some(Duration::from_secs(
            setting("INKY_WORKER_IDLE_SECS", "60").parse()?,
        )),
        _ => bail!("Invalid INKY_WORKER_MODE"),
    };
    let config = worker::Config {
        python: setting("INKY_PYTHON", "/opt/rpiinky/current/venv/bin/python").into(),
        script: setting("INKY_WORKER", "/opt/rpiinky/current/display_worker.py").into(),
        idle,
        timeout: env::var("INKY_REFRESH_TIMEOUT_SECS")
            .ok()
            .map(|s| s.parse::<u64>())
            .transpose()?
            .map(Duration::from_secs),
    };
    let worker = match config.probe().await {
        Ok(worker) => worker,
        Err(e) => {
            if matches!(mode, Mode::Managed) {
                hub::failed_probe(&store).await;
            }
            return Err(e);
        }
    };
    let panel = worker.panel.clone();
    let agent = Arc::new(Agent {
        mode,
        store,
        info: read_info(&panel),
        panel,
        worker: Mutex::new(worker),
        worker_changed: Notify::new(),
        metrics: Default::default(),
        status: Default::default(),
    });
    let listener = TcpListener::bind(bind).await?;
    eprintln!("rpiinky ready on {}", listener.local_addr()?);
    if let Some(duration) = idle.filter(|d| !d.is_zero()) {
        let agent = agent.clone();
        tokio::spawn(async move {
            loop {
                let mut worker = agent.worker.lock().await;
                match worker.idle_delay(duration) {
                    None => {
                        drop(worker);
                        agent.worker_changed.notified().await;
                    }
                    Some(Duration::ZERO) => {
                        if let Err(e) = worker.stop().await {
                            eprintln!("Failed to close worker: {e}");
                        }
                    }
                    Some(remaining) => {
                        drop(worker);
                        tokio::time::sleep(remaining).await;
                    }
                }
            }
        });
    }
    if matches!(agent.mode, Mode::Managed) {
        tokio::spawn(hub::run(agent.clone()));
    }
    axum::serve(listener, dashboard::routes(agent)).await?;
    Ok(())
}
