mod db;
mod model;
mod render;

use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post},
};
pub use db::dump;
use model::{Format, Options, Overlay};
use rusqlite::{Connection, OpenFlags};
use serde_json::json;
use std::{path::PathBuf, sync::Arc};
use tokio::sync::Semaphore;
use tower_http::{
    compression::CompressionLayer,
    cors::{Any, CorsLayer},
    trace::TraceLayer,
};

type Result<T> = std::result::Result<T, Error>;

enum Error {
    NotFound,
    Invalid(&'static str),
    Locked,
    Internal,
}

impl Error {
    fn internal(err: impl std::fmt::Display) -> Self {
        tracing::error!(%err, "request failed");
        Self::Internal
    }
}

impl From<rusqlite::Error> for Error {
    fn from(err: rusqlite::Error) -> Self {
        if let rusqlite::Error::SqliteFailure(code, message) = &err {
            if code.extended_code == rusqlite::ffi::SQLITE_CONSTRAINT_FOREIGNKEY {
                return Self::NotFound;
            }
            if message
                .as_deref()
                .is_some_and(|s| s.starts_with("ANTI_DEGRADE:"))
            {
                return Self::Locked;
            }
        }
        Self::internal(err)
    }
}

impl From<serde_json::Error> for Error {
    fn from(err: serde_json::Error) -> Self {
        Self::internal(err)
    }
}

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        let (status, name, message) = match self {
            Self::NotFound => (
                StatusCode::NOT_FOUND,
                "TrackNotFound",
                "Failed to find specified track",
            ),
            Self::Invalid(reason) => (StatusCode::BAD_REQUEST, "BadRequest", reason),
            Self::Locked => (
                StatusCode::CONFLICT,
                "OverlayLocked",
                "Cannot overwrite a human-locked overlay",
            ),
            Self::Internal => (
                StatusCode::INTERNAL_SERVER_ERROR,
                "InternalError",
                "Request failed",
            ),
        };
        (
            status,
            Json(json!({"statusCode":status.as_u16(),"name":name,"message":message})),
        )
            .into_response()
    }
}

#[derive(Clone)]
struct Database {
    path: PathBuf,
    access: OpenFlags,
    slots: Arc<Semaphore>,
}

impl Database {
    // Keep synchronous SQLite calls and rendering off Tokio's async workers.
    // One transaction provides a consistent snapshot throughout a search.
    async fn run<T: IntoResponse + Send + 'static>(
        self,
        f: impl FnOnce(&Connection) -> Result<T> + Send + 'static,
    ) -> Result<Response> {
        let permit = self.slots.acquire_owned().await.map_err(Error::internal)?;
        tokio::task::spawn_blocking(move || {
            let _permit = permit;
            let mut conn = Connection::open_with_flags(self.path, self.access)?;
            conn.execute_batch("PRAGMA foreign_keys=ON; PRAGMA synchronous=NORMAL;")?;
            let tx = conn.transaction()?;
            let result = f(&tx)?;
            tx.commit()?;
            Ok(result.into_response())
        })
        .await
        .map_err(Error::internal)?
    }
}

pub fn app(path: PathBuf) -> std::result::Result<Router, Box<dyn std::error::Error>> {
    db::initialize(&path)?;
    let writes = Router::new()
        .route("/api/tracks/{id}/overlays", post(save))
        .route("/api/overlays/{id}", post(save));
    Ok(serve(path, OpenFlags::SQLITE_OPEN_READ_WRITE, writes))
}

/// For a server that strangers can reach. The write routes do not exist here,
/// and SQLite itself refuses to change the file.
pub fn read_only_app(path: PathBuf) -> std::result::Result<Router, Box<dyn std::error::Error>> {
    db::check(&path)?;
    Ok(serve(path, OpenFlags::SQLITE_OPEN_READ_ONLY, Router::new()))
}

fn serve(path: PathBuf, access: OpenFlags, writes: Router<Database>) -> Router {
    let state = Database {
        path,
        access,
        slots: Arc::new(Semaphore::new(16)),
    };
    Router::new()
        .route("/api/health", get(async || Json(json!({"status":"ok"}))))
        .route("/api/stats", get(stats))
        .route("/api/get", get(get_track))
        .route("/api/get/{id}", get(get_id))
        .route("/api/get-by-id", get(get_track))
        .route("/api/lyrics", get(lyrics))
        .route("/api/search", get(search))
        .merge(writes)
        .with_state(state)
        .layer(
            CorsLayer::new()
                .allow_origin(Any)
                .allow_methods([Method::GET]),
        )
        .layer(CompressionLayer::new().gzip(true))
        .layer(TraceLayer::new_for_http())
}

async fn stats(State(db): State<Database>) -> Result<Response> {
    db.run(|conn| db::stats(conn).map(Json)).await
}

fn accepts_ttml(headers: &HeaderMap) -> bool {
    headers
        .get_all(header::ACCEPT)
        .iter()
        .filter_map(|h| h.to_str().ok())
        .flat_map(|s| s.split(','))
        .any(|entry| {
            let mut fields = entry.split(';').map(str::trim);
            fields
                .next()
                .is_some_and(|mime| mime.eq_ignore_ascii_case("application/ttml+xml"))
                && !fields
                    .any(|p| p.strip_prefix("q=").and_then(|s| s.parse::<f32>().ok()) == Some(0.0))
        })
}

async fn get_track(
    State(db): State<Database>,
    Query(opt): Query<Options>,
    headers: HeaderMap,
) -> Result<Response> {
    let default = if accepts_ttml(&headers) {
        Format::Ttml
    } else {
        Format::Json
    };
    respond(db, opt, default).await
}

async fn get_id(
    state: State<Database>,
    Path(id): Path<i64>,
    Query(mut opt): Query<Options>,
    headers: HeaderMap,
) -> Result<Response> {
    opt.id = Some(id);
    get_track(state, Query(opt), headers).await
}

async fn lyrics(State(db): State<Database>, Query(opt): Query<Options>) -> Result<Response> {
    respond(db, opt, Format::Ttml).await
}

async fn respond(db: Database, opt: Options, default: Format) -> Result<Response> {
    db.run(move |conn| {
        let id = match opt.id {
            Some(id) => id,
            None => db::lookup(conn, &opt)?,
        };
        let track = db::load(conn, id, &opt)?;
        let mut response = match opt.format.unwrap_or(default) {
            Format::Json => Json(render::json_track(&track, &opt)).into_response(),
            Format::Ttml => (
                [(header::CONTENT_TYPE, "application/ttml+xml; charset=utf-8")],
                render::ttml(&track, &opt),
            )
                .into_response(),
            Format::Plain => render::plain(&track).into_response(),
            Format::Lrc => render::lrc(&track, &opt).into_response(),
        };
        response
            .headers_mut()
            .append(header::VARY, header::HeaderValue::from_static("Accept"));
        Ok(response)
    })
    .await
}

async fn search(State(db): State<Database>, Query(opt): Query<Options>) -> Result<Response> {
    db.run(move |conn| {
        let mut tracks = Vec::new();
        for id in db::search(conn, &opt)? {
            tracks.push(render::json_track(&db::load(conn, id, &opt)?, &opt));
        }
        Ok(Json(tracks))
    })
    .await
}

async fn save(
    State(db): State<Database>,
    Path(id): Path<i64>,
    Json(overlay): Json<Overlay>,
) -> Result<Response> {
    db.run(move |conn| db::save(conn, id, overlay).map(Json))
        .await
}
