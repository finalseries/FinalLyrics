use std::path::PathBuf;

use clap::Parser;
use finallyrics_server::{app, dump, read_only_app};

#[derive(Parser)]
#[command(version, about = "Serve and export a FinalLyrics SQLite library")]
enum Cli {
    /// Initialize the schema and serve the HTTP API.
    Serve {
        #[arg(long, default_value = "../data/lyrics.db")]
        db: PathBuf,
        #[arg(long, default_value = "127.0.0.1:3300")]
        bind: String,
        /// Only answer lookups: no write routes, and the database file is never changed.
        #[arg(long, env = "FINALLYRICS_READ_ONLY")]
        read_only: bool,
    },
    /// Compact an existing database into a standalone SQLite file.
    Dump {
        #[arg(long, default_value = "../data/lyrics.db")]
        db: PathBuf,
        #[arg(long)]
        output: PathBuf,
        #[arg(long)]
        overwrite: bool,
        /// Leave out local file paths, job records and replaced versions.
        #[arg(long)]
        public: bool,
    },
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt().init();
    match Cli::parse() {
        Cli::Serve {
            db,
            bind,
            read_only,
        } => {
            let router = if read_only {
                read_only_app(db)?
            } else {
                app(db)?
            };
            let listener = tokio::net::TcpListener::bind(bind).await?;
            tracing::info!("Listening on {}", listener.local_addr()?);
            axum::serve(listener, router)
                .with_graceful_shutdown(async {
                    let _ = tokio::signal::ctrl_c().await;
                })
                .await?;
        }
        Cli::Dump {
            db,
            output,
            overwrite,
            public,
        } => dump(&db, &output, overwrite, public)?,
    }
    Ok(())
}
