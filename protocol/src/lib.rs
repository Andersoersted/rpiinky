//! Shared device v1 WebSocket messages. Binary messages are a single prepared
//! JPEG or negotiated indexed PNG, only in response to Need for an Offer.
use serde::{Deserialize, Serialize};

pub const MAX_FRAME: usize = 8 * 1024 * 1024;
pub const MAX_TEXT: usize = 16 * 1024;
pub const HEARTBEAT_SECS: u64 = 60;
pub const PAIR_PATH: &str = "/device/v1/pair";
pub const CONNECT_PATH: &str = "/device/v1/connect";

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Metrics {
    pub cpu: f32,
    pub memory: f32,
    pub disk: f32,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DeviceInfo {
    pub hostname: String,
    pub model: String,
    pub resolution: [u32; 2],
    pub version: String,
    pub revision: String,
    pub inky_version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub indexed_format: Option<String>,
    pub os: String,
    pub metrics: Metrics,
    pub address: String,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ClientMessage {
    Hello {
        info: DeviceInfo,
        shown: Option<String>,
    },
    Heartbeat {
        metrics: Metrics,
    },
    Need {
        id: String,
    },
    Ack {
        id: String,
        sha256: String,
        matched: bool,
    },
    Failed {
        id: String,
        reason: String,
    },
    Result {
        id: String,
        status: String,
    },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum ServerMessage {
    Ready {
        orientation: String,
    },
    Offer {
        id: String,
        sha256: String,
        size: usize,
        force: bool,
        resolution: [u32; 2],
        profile: String,
    },
    Reboot {
        id: String,
    },
    Update {
        id: String,
        manifest: String,
    },
}

pub fn valid_id(value: &str) -> bool {
    (1..=128).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}

pub fn valid_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{from_value, json, to_value};

    #[test]
    fn wire_examples() {
        let offer = json!({"type":"offer", "id":"a-2", "sha256":"a".repeat(64), "size":42,
            "force":false,"resolution":[800,480],"profile":"v1"});
        let msg = from_value::<ServerMessage>(offer.clone()).unwrap();
        assert_eq!(to_value(msg).unwrap(), offer);
        assert_eq!(
            to_value(ClientMessage::Need { id: "a-2".into() }).unwrap(),
            json!({"type":"need","id":"a-2"})
        );
        assert!(from_value::<ClientMessage>(json!({"type":"ack","id":"x"})).is_err());
        assert!(from_value::<ServerMessage>(json!({"type":"ignore"})).is_err());
        assert!(!valid_digest(&"A".repeat(64)));
        assert!(!valid_id("../unsafe"));
    }
}
