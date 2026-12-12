use crate::{random_key, Agent, Frame, Mode};
use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, Multipart, Query, State},
    http::{HeaderMap, StatusCode},
    response::{Html, IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::sync::Arc;
use subtle::ConstantTimeEq;

type Shared = Arc<Agent>;

pub fn routes(agent: Shared) -> Router {
    let mut router = Router::new()
        .route("/", get(index))
        .route("/health", get(health))
        .route("/api/v1/info", get(info))
        .route("/api/v1/preview", get(preview));
    router = match agent.mode {
        Mode::Managed => router.fallback(denied),
        Mode::Standalone(_) => router
            .route("/api/v1/display/image", post(upload))
            .route("/api/v1/display/clear", post(clear))
            .layer(DefaultBodyLimit::max(16 * 1024 * 1024 + 64 * 1024)),
    };
    router.with_state(agent)
}

async fn index(State(agent): State<Shared>) -> Html<String> {
    let controls = match agent.mode {
        Mode::Managed => "",
        Mode::Standalone(_) => include_str!("../templates/standalone.html"),
    };
    Html(include_str!("../templates/dashboard.html").replace("<!--LOCAL_CONTROLS-->", controls))
}

async fn denied(method: axum::http::Method) -> StatusCode {
    if method == axum::http::Method::GET {
        StatusCode::NOT_FOUND
    } else {
        StatusCode::FORBIDDEN
    }
}

async fn health(State(agent): State<Shared>) -> impl IntoResponse {
    // The panel has been probed before bind. A busy worker is already
    // supervised by the refresh deadline. A dead warm worker is unhealthy.
    let ready = agent
        .worker
        .try_lock()
        .map(|mut w| w.healthy())
        .unwrap_or(true);
    let status = if ready {
        StatusCode::OK
    } else {
        StatusCode::SERVICE_UNAVAILABLE
    };
    (
        status,
        Json(json!({"ready":ready,"revision":agent.info.revision,
                         "worker":ready,"resolution":agent.panel.resolution})),
    )
}

async fn info(State(agent): State<Shared>) -> Json<Value> {
    let mut data = serde_json::to_value(agent.info()).unwrap();
    data["managed"] = json!(matches!(agent.mode, Mode::Managed));
    if matches!(agent.mode, Mode::Managed) {
        // Keep reverse proxy prefixes. The agent's URL validator rejects
        // credentials, queries and fragments. Never include the pairing key.
        if let Ok(url) = crate::hub::configured_url() {
            data["hub_url"] = json!(url.as_str());
        }
    }
    data["status"] = json!(*agent.status.lock().unwrap());
    if let Some(receipt) = agent.store.current() {
        if matches!(agent.mode, Mode::Standalone(_)) {
            // Standalone panels have no hub to report the orientation after a restart.
            data["status"]["orientation"] = json!(if receipt.profile == "local-portrait" {
                "portrait"
            } else {
                "landscape"
            });
        }
        data["preview"] = json!(receipt.sha256);
        data["shown_at"] = json!(receipt.shown_at);
    }
    Json(data)
}

async fn preview(State(agent): State<Shared>) -> Response {
    match agent.store.preview() {
        Some(bytes) => (
            [
                (
                    "Content-Type",
                    if bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
                        "image/png"
                    } else {
                        "image/jpeg"
                    },
                ),
                ("Cache-Control", "private, no-store"),
            ],
            bytes,
        )
            .into_response(),
        None => StatusCode::NOT_FOUND.into_response(),
    }
}

fn authorize(agent: &Agent, headers: &HeaderMap) -> Result<(), StatusCode> {
    let Mode::Standalone(secret) = &agent.mode else {
        return Err(StatusCode::FORBIDDEN);
    };
    let key = headers
        .get("X-Inky-Key")
        .and_then(|s| s.to_str().ok())
        .or_else(|| {
            headers
                .get("Authorization")?
                .to_str()
                .ok()?
                .strip_prefix("Bearer ")
        })
        .unwrap_or("");
    if bool::from(key.as_bytes().ct_eq(secret.as_bytes())) {
        Ok(())
    } else {
        Err(StatusCode::UNAUTHORIZED)
    }
}

#[derive(Default, Deserialize)]
struct Options {
    #[serde(default)]
    portrait: bool,
}

async fn upload(
    State(agent): State<Shared>,
    headers: HeaderMap,
    Query(options): Query<Options>,
    mut form: Multipart,
) -> Result<Json<Value>, StatusCode> {
    authorize(&agent, &headers)?;
    let field = form
        .next_field()
        .await
        .map_err(|_| StatusCode::BAD_REQUEST)?
        .ok_or(StatusCode::BAD_REQUEST)?;
    if field.name() != Some("file") {
        return Err(StatusCode::BAD_REQUEST);
    }
    let bytes = field
        .bytes()
        .await
        .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE)?;
    if bytes.len() > 16 * 1024 * 1024 {
        return Err(StatusCode::PAYLOAD_TOO_LARGE);
    }
    show(agent, "upload", bytes, options.portrait).await
}

async fn clear(State(agent): State<Shared>, headers: HeaderMap) -> Result<Json<Value>, StatusCode> {
    authorize(&agent, &headers)?;
    show(agent, "clear", Bytes::new(), false).await
}

async fn show(
    agent: Shared,
    op: &'static str,
    bytes: Bytes,
    portrait: bool,
) -> Result<Json<Value>, StatusCode> {
    let frame = Frame {
        id: random_key().map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?,
        profile: if portrait { "local-portrait" } else { "local" }.into(),
        op,
        bytes,
        portrait,
    };
    // A disconnected browser must not interrupt the worker pipe or receipt commit.
    let result = tokio::spawn(async move { agent.display(frame).await })
        .await
        .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    match result {
        Ok(r) => Ok(Json(json!({"status":"ok","id":r.id}))),
        Err(e) => Err(match e.to_string().as_str() {
            "busy" => StatusCode::CONFLICT,
            "invalid_image" => StatusCode::BAD_REQUEST,
            _ => StatusCode::BAD_GATEWAY,
        }),
    }
}
