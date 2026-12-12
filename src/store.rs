//! Durable agent state. Only the single display actor writes receipts.
use std::{
    fs::{self, File, OpenOptions},
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{ensure, Result};
use inky_protocol::{valid_digest, valid_id};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

pub fn digest(bytes: &[u8]) -> String {
    use std::fmt::Write as _;
    let mut hex = String::with_capacity(64);
    for byte in Sha256::digest(bytes) {
        write!(hex, "{byte:02x}").expect("writing to a String cannot fail");
    }
    hex
}

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

#[derive(Clone, Debug)]
pub struct Store(pub PathBuf);

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Receipt {
    pub id: String,
    pub sha256: String,
    #[serde(default)]
    pub png: bool,
    pub panel: String,
    pub profile: String,
    pub shown_at: u64,
    pub matched: bool,
}

impl Store {
    pub fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }

    pub fn write(&self, name: &str, data: &[u8]) -> Result<()> {
        let tmp = self.path(&format!(".{name}.tmp"));
        let mut f = OpenOptions::new()
            .create(true)
            .truncate(true)
            .write(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
        fs::rename(tmp, self.path(name))?;
        File::open(&self.0)?.sync_all()?;
        Ok(())
    }

    pub fn remove(&self, name: &str) -> Result<()> {
        match fs::remove_file(self.path(name)) {
            Ok(()) => File::open(&self.0)?.sync_all()?,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
        }
        Ok(())
    }

    fn frame_name(receipt: &Receipt) -> String {
        let ext = if receipt.png { "png" } else { "jpg" };
        format!("frame-{}.{ext}", receipt.sha256)
    }

    pub fn current(&self) -> Option<Receipt> {
        let r: Receipt = serde_json::from_slice(&fs::read(self.path("current.json")).ok()?).ok()?;
        (valid_digest(&r.sha256) && valid_id(&r.id)).then_some(r)
    }

    pub fn preview(&self) -> Option<Vec<u8>> {
        let r = self.current()?;
        let data = fs::read(self.path(&Self::frame_name(&r))).ok()?;
        (digest(&data) == r.sha256).then_some(data)
    }

    pub fn confirmed(&self, panel: &str) -> Option<Receipt> {
        if self.path("refreshing").try_exists().unwrap_or(true) {
            return None;
        }
        let r = self.current()?;
        (r.panel == panel && digest(&fs::read(self.path(&Self::frame_name(&r))).ok()?) == r.sha256)
            .then_some(r)
    }

    pub fn commit(&self, r: &Receipt, frame: Option<&[u8]>) -> Result<()> {
        ensure!(
            valid_id(&r.id) && valid_digest(&r.sha256),
            "Invalid receipt"
        );
        if let Some(data) = frame {
            self.write(&Self::frame_name(r), data)?;
        }
        self.write("current.json", &serde_json::to_vec(r)?)?;
        self.remove("refreshing")?;
        self.cleanup();
        Ok(())
    }

    // Also remove orphaned frames left by power loss between rename operations.
    pub fn cleanup(&self) {
        let keep = self.current().map(|r| self.path(&Self::frame_name(&r)));
        if let Ok(files) = fs::read_dir(&self.0) {
            for entry in files.flatten() {
                let path = entry.path();
                if keep.as_deref() != Some(path.as_path()) && is_preview(&path) {
                    let _ = fs::remove_file(path);
                }
            }
        }
    }
}

fn is_preview(p: &Path) -> bool {
    p.file_name()
        .and_then(|s| s.to_str())
        .and_then(|s| s.strip_prefix("frame-"))
        .and_then(|s| s.strip_suffix(".jpg").or_else(|| s.strip_suffix(".png")))
        .is_some_and(valid_digest)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sha256_matches_the_wire_format() {
        assert_eq!(
            digest(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn ambiguous_refresh_preserves_preview_and_disables_skip() {
        let dir = tempfile::tempdir().unwrap();
        let db = Store(dir.path().into());
        let r = Receipt {
            id: "one".into(),
            sha256: digest(b"a"),
            png: false,
            panel: "p".into(),
            profile: "v1".into(),
            shown_at: now(),
            matched: false,
        };
        db.commit(&r, Some(b"a")).unwrap();
        assert_eq!(db.confirmed("p").unwrap().id, "one");
        assert!(db.confirmed("new-panel").is_none());
        db.write("refreshing", b"two").unwrap();
        assert_eq!(db.preview().unwrap(), b"a");
        assert!(db.confirmed("p").is_none());
        db.commit(&r, Some(b"a")).unwrap();
        fs::write(db.path(&Store::frame_name(&r)), b"bad").unwrap();
        assert!(db.confirmed("p").is_none());
        assert!(db.preview().is_none());
    }
}
