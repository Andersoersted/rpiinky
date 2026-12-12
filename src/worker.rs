//! One Python child at a time. Never start a replacement until the former
//! process has exited, including on a broken pipe or a BUSY timeout.
use anyhow::{bail, ensure, Context, Result};
use inky_protocol::MAX_FRAME;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{path::PathBuf, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child, Command},
    time::timeout,
};

use crate::store::digest;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Panel {
    pub model: String,
    pub resolution: [u32; 2],
    pub inky_version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub indexed_format: Option<String>,
    controller: String,
    colour: String,
    rotation: i32,
}
impl Panel {
    pub fn fingerprint(&self) -> String {
        digest(&serde_json::to_vec(self).expect("serializable panel"))
    }
}

#[derive(Clone)]
pub struct Config {
    pub python: PathBuf,
    pub script: PathBuf,
    pub idle: Option<Duration>,
    pub timeout: Option<Duration>,
}

#[derive(Deserialize)]
struct Reply {
    ok: bool,
    panel: Option<Panel>,
    size: usize,
    error: Option<String>,
}

pub struct Worker {
    config: Config,
    child: Option<Child>,
    pub panel: Panel,
    last: std::time::Instant,
}

async fn exchange(
    child: &mut Child,
    op: &str,
    data: &[u8],
    portrait: bool,
) -> Result<(Reply, Vec<u8>)> {
    let input = child.stdin.as_mut().context("missing stdin")?;
    let header = serde_json::to_vec(&json!({"op":op,"size":data.len(),"portrait":portrait}))?;
    input.write_u32(header.len() as u32).await?;
    input.write_all(&header).await?;
    input.write_all(data).await?;
    input.flush().await?;
    let output = child.stdout.as_mut().context("missing stdout")?;
    let size = output.read_u32().await? as usize;
    ensure!((1..=4096).contains(&size), "Invalid panel response");
    let mut header = vec![0; size];
    output.read_exact(&mut header).await?;
    let reply: Reply = serde_json::from_slice(&header)?;
    ensure!(reply.size <= MAX_FRAME, "Oversized panel response");
    if !reply.ok {
        match reply.error.as_deref() {
            Some("invalid_image") => bail!("invalid_image"),
            _ => bail!("display_error"),
        }
    }
    let mut bytes = vec![0; reply.size];
    output.read_exact(&mut bytes).await?;
    Ok((reply, bytes))
}

async fn stop_child(mut child: Child) -> Result<()> {
    // Closing stdin lets a healthy worker release resources on EOF.
    drop(child.stdin.take());
    match timeout(Duration::from_secs(2), child.wait()).await {
        Ok(status) => {
            status?;
        }
        Err(_) => child.kill().await?,
    }
    Ok(())
}

impl Config {
    async fn start(&self) -> Result<(Child, Panel)> {
        let mut cmd = Command::new(&self.python);
        cmd.arg("-B")
            .arg("-u")
            .arg(&self.script)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true);
        // Keep enrollment and local control credentials out of the worker.
        for key in ["INKY_PAIRING_TOKEN", "INKY_LOCAL_TOKEN", "INKY_HUB_URL"] {
            cmd.env_remove(key);
        }
        let mut child = cmd.spawn().context("Cannot start panel worker")?;
        let probe = timeout(
            Duration::from_secs(45),
            exchange(&mut child, "probe", &[], false),
        )
        .await;
        if let Ok(Ok((
            Reply {
                panel: Some(panel),
                size: 0,
                ..
            },
            _,
        ))) = probe
        {
            if panel.resolution.iter().all(|n| (1..=4096).contains(n)) {
                return Ok((child, panel));
            }
        }
        stop_child(child).await?;
        bail!("Panel probe failed")
    }
    pub async fn probe(self) -> Result<Worker> {
        let (child, panel) = self.start().await?;
        let mut worker = Worker {
            config: self,
            child: Some(child),
            panel,
            last: std::time::Instant::now(),
        };
        if worker.idle() == Some(Duration::ZERO) {
            worker.stop().await?;
        }
        Ok(worker)
    }
}

impl Worker {
    pub fn idle_delay(&self, idle: Duration) -> Option<Duration> {
        self.child
            .as_ref()
            .map(|_| idle.saturating_sub(self.last.elapsed()))
    }

    pub fn healthy(&mut self) -> bool {
        match self.child.as_mut() {
            Some(child) => matches!(child.try_wait(), Ok(None)),
            None => self.config.idle.is_some(),
        }
    }
    pub fn idle(&self) -> Option<Duration> {
        self.child.as_ref().and(self.config.idle)
    }

    pub async fn stop(&mut self) -> Result<()> {
        if let Some(child) = self.child.take() {
            stop_child(child).await?;
        }
        Ok(())
    }

    pub async fn show(&mut self, op: &str, data: &[u8], portrait: bool) -> Result<Vec<u8>> {
        if !self.healthy() {
            self.stop().await?;
        }
        if self.child.is_none() {
            let (child, panel) = self.config.start().await?;
            if self.panel != panel {
                stop_child(child).await?;
                bail!("panel_changed")
            }
            self.child = Some(child);
        }
        let deadline =
            self.config
                .timeout
                .unwrap_or(Duration::from_secs(if self.panel.resolution[0] > 800 {
                    180
                } else {
                    120
                }));
        let child = self.child.as_mut().expect("started worker");
        let result = timeout(deadline, exchange(child, op, data, portrait)).await;
        if !matches!(result, Ok(Ok(_))) || self.idle() == Some(Duration::ZERO) {
            self.stop().await?;
        }
        let (_, preview) = result.context("display_timeout")??;
        ensure!(
            (op == "show") == preview.is_empty(),
            "Unexpected worker result"
        );
        self.last = std::time::Instant::now();
        Ok(preview)
    }
}
