mod common;
mod xml;
use common::Fixture;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::process::Command;

#[tokio::test]
async fn health_stats_and_instrumentals() {
    let f = Fixture::new();
    assert_eq!(f.get("/api/health").await, json!({"status":"ok"}));
    assert_eq!(
        f.get("/api/stats").await,
        json!({
            "total_tracks":4,"instrumental_tracks":1,"timing_tiers":{"human_verified":1},
            "language_overlays":{"translation":2,"roman":1,"ruby":1}
        })
    );
    let track = f.get("/api/get/4").await;
    assert_eq!(track["instrumental"], true);
    assert!(track["plainLyrics"].is_null() && track["syncedLyrics"].is_null());
    assert!(
        track["ttmlLyrics"]
            .as_str()
            .unwrap()
            .contains("xml:lang=\"und\"")
    );
}

#[tokio::test]
async fn external_ids_precede_metadata_and_misses_fall_back() {
    let f = Fixture::new();
    for key in [
        "isrc=TEST123",
        "apple_music_id=apple1",
        "spotify_id=spot1",
        "ncm_id=123",
        "qq_id=qq1",
        "lrclib_id=987",
    ] {
        assert_eq!(
            f.get(&format!(
                "/api/get?{key}&track_name=Sunrise&artist_name=Duo"
            ))
            .await["id"],
            1
        );
    }
    assert_eq!(
        f.get("/api/get?isrc=unknown&track_name=Sunrise&artist_name=Duo")
            .await["id"],
        4
    );
    assert_eq!(f.get("/api/get-by-id?id=3").await["id"], 3);
    let (_, s) = f.request("/api/get/900", "*/*", None, 404).await;
    assert_eq!(
        serde_json::from_str::<Value>(&s).unwrap(),
        json!({"statusCode":404,"name":"TrackNotFound","message":"Failed to find specified track"})
    );
}

#[tokio::test]
async fn normalized_metadata_duration_and_ties() {
    let f = Fixture::new();
    // Full-width B, repeated whitespace, and German sharp s.
    let path = "/api/get?track_name=+%EF%BC%A2LUE++Sky+&artist_name=STRASSE";
    for (query, id) in [
        ("duration=98", 2),
        ("duration=103", 3),
        ("duration_ms=98000", 2),
        ("duration=100.5&album_name=STUDIO", 3),
        ("duration=100.49&album_name=Studio", 2),
        ("duration=100.501", 3),
        ("duration_ms=101000&duration=77", 3),
    ] {
        assert_eq!(f.get(&format!("{path}&{query}")).await["id"], id, "{query}");
    }
    for query in ["duration=97.999", "duration_ms=103001"] {
        f.request(&format!("{path}&{query}"), "*/*", None, 404)
            .await;
    }
    f.request(&format!("{path}&duration=NaN"), "*/*", None, 400)
        .await;
    assert_eq!(
        f.get("/api/get?track_name=Blue+Sky+(Radio+Edit)&artist_name=strasse")
            .await["id"],
        2
    );
    assert_eq!(
        f.get("/api/get?track_name=Sunrise&artist_name=Duo").await["id"],
        4
    );
}

#[tokio::test]
async fn search_fts_filters_and_limits() {
    let f = Fixture::new();
    let hits = f
        .get("/api/search?q=lig+du+mir&roman=false&lang=none")
        .await;
    assert_eq!(hits.as_array().unwrap().len(), 1);
    assert_eq!(hits[0], f.get("/api/get/1?lang=none&roman=false").await);
    let hits = f
        .get("/api/search?track_name=sky&artist_name=STRASSE&album_name=stu")
        .await;
    assert_eq!(hits[0]["id"], 3);
    assert_eq!(f.get("/api/search?q=%22*%3A").await, json!([]));
    f.db.execute_batch(
        "WITH RECURSIVE nums(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM nums WHERE n<55)
                        INSERT INTO tracks(title,title_norm,artist,artist_norm,duration_ms)
                        SELECT 'Count '||n, 'count '||n,'Test','test',1000 FROM nums",
    )
    .unwrap();
    for (suffix, n) in [("", 20), ("&limit=2", 2), ("&limit=999", 50)] {
        assert_eq!(
            f.get(&format!("/api/search?q=cou{suffix}"))
                .await
                .as_array()
                .unwrap()
                .len(),
            n
        );
    }
}

#[tokio::test]
async fn formats_negotiation_and_json_contract() {
    let f = Fixture::new();
    let t = f.get("/api/get/1").await;
    for (key,value) in json!({
        "id":1,"name":"Light & \"Glass\"","trackName":"Light & \"Glass\"","artistName":"Duo",
        "albumName":"Mirror","duration":123.456,"instrumental":false,"hasWordSync":true,
        "plainLyrics":"青 & <sky> (oh)\n朝\necho\nend",
        "syncedLyrics":"[00:18.32] 青 & <sky> (oh)\n[00:23.00] 朝\n[01:00.00] echo\n[01:05.00] end",
        "timingTier":"human_verified","timingSource":"local:ttml","lyricsSource":null,"semanticSource":"human",
        "overlaySources":{"translation:en":"llm:one","translation:zh-Hant":"human","roman:ja-Latn":"human"},
        "primaryLang":"ja","isrc":"TEST123"
    }).as_object().unwrap() { assert_eq!(&t[key],value,"{key}"); }
    assert!(t.get("ruby").is_none());
    for (path, accept) in [
        ("/api/lyrics?isrc=TEST123", "*/*"),
        ("/api/get/1?format=ttml", "application/json"),
        (
            "/api/get?qq_id=qq1",
            "text/plain, application/ttml+xml; charset=utf-8",
        ),
    ] {
        let (mime, text) = f.request(path, accept, None, 200).await;
        assert_eq!(mime, "application/ttml+xml; charset=utf-8");
        assert_eq!(text, t["ttmlLyrics"]);
    }
    for (path, accept) in [
        ("/api/lyrics?id=1&format=json", "application/ttml+xml"),
        ("/api/get/1?format=json", "application/ttml+xml"),
        ("/api/get/1", "application/ttml+xml;q=0"),
    ] {
        let (_, text) = f.request(path, accept, None, 200).await;
        assert_eq!(serde_json::from_str::<Value>(&text).unwrap(), t);
    }
    for (format, key) in [("plain", "plainLyrics"), ("lrc", "syncedLyrics")] {
        let (mime, text) = f
            .request(&format!("/api/get/1?format={format}"), "*/*", None, 200)
            .await;
        assert_eq!(mime, "text/plain; charset=utf-8");
        assert_eq!(text, t[key]);
    }
    let (_, lrc) = f
        .request("/api/get/1?format=lrc&lang=zh-Hant,en", "*/*", None, 200)
        .await;
    assert!(lrc.starts_with(
        "[00:18.32] 青 & <sky> (oh)\n[00:18.32] 天 (喔)\n[00:18.32] Sky & <lake> (ah)\n"
    ));
    f.request("/api/get/1?format=bad", "*/*", None, 400).await;
}

#[tokio::test]
async fn overlay_upsert_and_anti_degradation() {
    let f = Fixture::new();
    let path = "/api/tracks/1/overlays";
    let payload =
        json!({"lang_code":"en","overlay_type":"translation","lines_map":{"L1":"manual"}});
    f.request(path, "*/*", Some(payload.clone()), 200).await;
    let lock: i64 =
        f.db.query_row(
            "SELECT is_locked FROM language_overlays WHERE lang_code='en'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(lock, 1);
    for source in ["llm:x", "machine"] {
        let mut job = payload.clone();
        job["source"] = json!(source);
        job["lines_map"]["L1"] = json!("changed");
        job["is_locked"] = json!(true);
        f.request(path, "*/*", Some(job), 409).await;
    }
    let t = f.get("/api/get/1?lang=en").await;
    assert!(t["ttmlLyrics"].as_str().unwrap().contains(">manual<"));
    assert_eq!(t["overlaySources"]["translation:en"], "human");
    f.request("/api/tracks/99/overlays", "*/*", Some(payload.clone()), 404)
        .await;
    let mut bad = payload.clone();
    bad["lines_map"]["L1"] = json!(3);
    f.request(path, "*/*", Some(bad), 400).await;
    f.request("/api/overlays/1", "*/*", Some(payload), 200)
        .await;
}

#[test]
fn dump_is_standalone_and_requires_explicit_overwrite() {
    let f = Fixture::new();
    let db = f.dir.path().join("data/library.db");
    let out = f.dir.path().join("backup 'one'.sqlite");
    let run = |output: &std::path::Path, overwrite: bool| {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_finallyrics-server"));
        cmd.args(["dump", "--db"])
            .arg(&db)
            .arg("--output")
            .arg(output);
        if overwrite {
            cmd.arg("--overwrite");
        }
        cmd.output().unwrap()
    };
    let first = run(&out, false);
    assert!(first.status.success(), "{:?}", first);
    assert!(!run(&out, false).status.success());
    assert!(!run(&db, true).status.success());
    f.db.execute("UPDATE tracks SET title='NewTitle' WHERE id=1", [])
        .unwrap();
    let again = run(&out, true);
    assert!(again.status.success(), "{:?}", again);
    let exported =
        Connection::open_with_flags(&out, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    assert_eq!(
        exported
            .query_row("PRAGMA integrity_check", [], |r| r.get::<_, String>(0))
            .unwrap(),
        "ok"
    );
    assert_eq!(
        exported
            .query_row(
                "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH 'newt*'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        1
    );
    assert_eq!(
        exported
            .query_row("SELECT count(*) FROM language_overlays", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        4
    );
}

#[test]
fn public_dump_leaves_private_data_out() {
    let f = Fixture::new();
    // Long enough that leftovers would be found in the file even if the rows are gone.
    let secret = "/home/someone/private-folder/".repeat(200);
    f.db.execute(
        "UPDATE tracks SET audio_path=?1,audio_mtime_ns=5,audio_size_bytes=6,sidecar_ttml_path=?1 WHERE id=1",
        [&secret],
    )
    .unwrap();
    f.db.execute(
        "INSERT INTO pipeline_jobs(track_id,stage,error_msg) VALUES(1,'fetch_seed',?1)",
        [&secret],
    )
    .unwrap();
    f.db.execute(
        "UPDATE language_overlays SET lines_map_json=json_object('L1',?1) WHERE lang_code='en'",
        [&secret],
    )
    .unwrap();
    f.db.execute(
        "UPDATE language_overlays SET lines_map_json='{\"L1\":\"shown\"}' WHERE lang_code='en'",
        [],
    )
    .unwrap();
    let out = f.dir.path().join("public.sqlite");
    let done = Command::new(env!("CARGO_BIN_EXE_finallyrics-server"))
        .args(["dump", "--public", "--db"])
        .arg(f.dir.path().join("data/library.db"))
        .arg("--output")
        .arg(&out)
        .output()
        .unwrap();
    assert!(done.status.success(), "{done:?}");
    let bytes = std::fs::read(&out).unwrap();
    assert!(!bytes.windows(14).any(|w| w == b"private-folder"));
    let copy = Connection::open(&out).unwrap();
    let left: (i64, i64, i64, i64, String) = copy
        .query_row(
            "SELECT (SELECT count(*) FROM tracks),
                    (SELECT count(*) FROM tracks WHERE coalesce(audio_path,audio_mtime_ns,audio_size_bytes,sidecar_ttml_path) IS NOT NULL),
                    (SELECT count(*) FROM pipeline_jobs)+(SELECT count(*) FROM revision_history),
                    (SELECT count(*) FROM language_overlays),
                    (SELECT lines_map_json FROM language_overlays WHERE lang_code='en')",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .unwrap();
    assert_eq!(left, (4, 0, 0, 4, r#"{"L1":"shown"}"#.into()));
    // The library itself keeps everything.
    let kept: i64 =
        f.db.query_row(
            "SELECT count(*) FROM tracks WHERE audio_path IS NOT NULL",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(kept, 1);
}

#[tokio::test]
async fn read_only_answers_lookups_and_refuses_writes() {
    let mut f = Fixture::new();
    let out = f.dir.path().join("public.sqlite");
    finallyrics_server::dump(&f.dir.path().join("data/library.db"), &out, false, true).unwrap();
    let before = std::fs::read(&out).unwrap();
    f.router = finallyrics_server::read_only_app(out.clone()).unwrap();
    assert_eq!(f.get("/api/health").await, json!({"status":"ok"}));
    assert_eq!(f.get("/api/stats").await["total_tracks"], 4);
    assert_eq!(f.get("/api/get/1").await["id"], 1);
    assert_eq!(f.get("/api/search?q=light").await[0]["id"], 1);
    f.request(
        "/api/lyrics?track_name=Blue+Sky&artist_name=nobody",
        "*/*",
        None,
        404,
    )
    .await;
    for path in ["/api/tracks/1/overlays", "/api/overlays/1"] {
        let write = axum::http::Request::post(path)
            .header("content-type", "application/json")
            .body(axum::body::Body::from(
                r#"{"lang_code":"en","overlay_type":"translation","lines_map":{"L1":"x"}}"#,
            ))
            .unwrap();
        let answer = tower::ServiceExt::oneshot(f.router.clone(), write)
            .await
            .unwrap();
        assert_eq!(answer.status(), 404, "{path}");
    }
    assert_eq!(std::fs::read(&out).unwrap(), before);
    // Nothing is created for a path that is wrong.
    let missing = f.dir.path().join("missing.db");
    assert!(finallyrics_server::read_only_app(missing.clone()).is_err());
    assert!(!missing.exists());
}

#[tokio::test]
async fn older_database_gains_lyrics_source_and_history() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("old.db");
    let old = include_str!("../../sql/schema.sql")
        .lines()
        .filter(|l| !l.trim_start().starts_with("lyrics_source TEXT"))
        .collect::<Vec<_>>()
        .join("\n");
    let db = Connection::open(&path).unwrap();
    db.execute_batch(
        &old[..old
            .find("CREATE TABLE IF NOT EXISTS revision_history")
            .unwrap()],
    )
    .unwrap();
    // Opening twice also proves the upgrade is not repeated.
    drop(finallyrics_server::app(path.clone()).unwrap());
    drop(finallyrics_server::app(path).unwrap());
    db.execute_batch(
        "INSERT INTO tracks(id,title,title_norm,artist,artist_norm,duration_ms) VALUES(1,'a','a','b','b',1);
         INSERT INTO timing_tracks(track_id,timing_tier,tier_rank,timing_source,lyrics_source,raw_skeleton_json,lines_json)
         VALUES(1,'line_synced',1,'lrclib','lrclib','[]','[]');
         UPDATE timing_tracks SET lines_json='[1]';",
    )
    .unwrap();
    let kept: String = db
        .query_row(
            "SELECT json_extract(old_row_json,'$.lyrics_source') FROM revision_history",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(kept, "lrclib");
}
