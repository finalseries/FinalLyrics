use crate::{
    Error, Result,
    model::{Options, Overlay, Track},
};
use caseless::Caseless;
use regex::Regex;
use rusqlite::{Connection, OpenFlags, OptionalExtension, params};
use serde_json::{Value, json};
use std::{collections::BTreeMap, path::Path, sync::LazyLock};
use unicode_normalization::UnicodeNormalization;

pub fn initialize(path: &Path) -> std::result::Result<(), Box<dyn std::error::Error>> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let conn = Connection::open(path)?;
    // CREATE TABLE IF NOT EXISTS cannot extend a database made by an older version.
    let outdated: bool = conn.query_row(
        "SELECT count(*)>0 AND sum(name='lyrics_source')=0 FROM pragma_table_info('timing_tracks')",
        [],
        |r| Ok(r.get::<_, Option<bool>>(0)?.unwrap_or(false)),
    )?;
    if outdated {
        conn.execute_batch("ALTER TABLE timing_tracks ADD COLUMN lyrics_source TEXT")?;
    }
    conn.execute_batch(include_str!("../../sql/schema.sql"))?;
    Ok(())
}

/// A read-only server cannot create or upgrade the tables, so say at once when they are missing.
pub fn check(path: &Path) -> std::result::Result<(), Box<dyn std::error::Error>> {
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    conn.query_row(
        "SELECT (SELECT count(lyrics_source) FROM timing_tracks), (SELECT count(*) FROM tracks_fts)",
        [],
        |_| Ok(()),
    )?;
    Ok(())
}

pub fn dump(
    db: &Path,
    output: &Path,
    overwrite: bool,
    public: bool,
) -> std::result::Result<(), Box<dyn std::error::Error>> {
    let source = db.canonicalize()?;
    if output.try_exists()? {
        if !overwrite {
            return Err("output exists (use --overwrite to replace it)".into());
        }
        if source == output.canonicalize()? {
            return Err("output must differ from source".into());
        }
    }
    let conn = Connection::open_with_flags(source, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let dir = output
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    std::fs::create_dir_all(dir)?;
    // Keep an existing backup intact even if VACUUM runs out of disk space.
    let tmp = tempfile::NamedTempFile::new_in(dir)?.into_temp_path();
    conn.execute(
        "VACUUM INTO ?1",
        [tmp.to_str().ok_or("output path is not UTF-8")?],
    )?;
    if public {
        let copy = Connection::open(&tmp)?;
        // VACUUM again: deleted rows otherwise stay readable in the file's free pages.
        copy.execute_batch(
            "UPDATE tracks SET audio_path=NULL, audio_mtime_ns=NULL, audio_size_bytes=NULL,
                 sidecar_ttml_path=NULL;
             DELETE FROM pipeline_jobs;
             DELETE FROM revision_history;
             VACUUM;",
        )?;
        copy.close().map_err(|(_, err)| err)?;
    }
    if overwrite {
        tmp.persist(output)?;
    } else {
        tmp.persist_noclobber(output)?;
    }
    Ok(())
}

fn normalize(text: &str) -> String {
    text.nfkc()
        .default_case_fold()
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn relaxed(norm: &str) -> String {
    static FEAT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$").unwrap());
    static PARENS: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[(\[【][^)\]】]*[)\]】]").unwrap());
    PARENS
        .replace_all(&FEAT.replace(norm, ""), " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

pub fn lookup(conn: &Connection, opt: &Options) -> Result<i64> {
    for (col, val) in [
        ("isrc", &opt.isrc),
        ("apple_music_id", &opt.apple_music_id),
        ("spotify_id", &opt.spotify_id),
        ("ncm_id", &opt.ncm_id),
        ("qq_id", &opt.qq_id),
        ("lrclib_id", &opt.lrclib_id),
    ] {
        if !val.trim().is_empty() {
            let sql = format!("SELECT id FROM tracks WHERE {col} = ?1 ORDER BY id LIMIT 1");
            if let Some(id) = conn
                .query_row(&sql, [val.trim()], |r| r.get(0))
                .optional()?
            {
                return Ok(id);
            }
        }
    }
    let title = normalize(&opt.track_name);
    let artist = normalize(&opt.artist_name);
    let album = normalize(&opt.album_name);
    if title.is_empty() || artist.is_empty() {
        return Err(Error::NotFound);
    }
    let ms = opt
        .duration_ms
        .map(|ms| ms as f64)
        .or_else(|| opt.duration.map(|d| d * 1000.));
    if ms.is_some_and(|d| !d.is_finite() || d < 0.0 || d >= i64::MAX as f64) {
        return Err(Error::Invalid("Invalid duration"));
    }
    let duration = ms.map(|d| d.round() as i64);
    // Use the composite title/artist index first. Only scan this artist's
    // remaining candidates for relaxed matches if there is no exact hit.
    let mut exact = conn.prepare_cached(
        "SELECT id FROM tracks WHERE title_norm=?1 AND artist_norm=?2
         AND (?3 IS NULL OR duration_ms BETWEEN ?3-2000 AND ?3+2000)
         ORDER BY abs(duration_ms-?3), (?4!='' AND album_norm=?4) DESC, id LIMIT 1",
    )?;
    if let Some(id) = exact
        .query_row(params![title, artist, duration, album], |r| r.get(0))
        .optional()?
    {
        return Ok(id);
    }
    let target = relaxed(&title);
    if !target.is_empty() {
        let mut stmt = conn.prepare_cached(
            "SELECT id,title_norm FROM tracks WHERE artist_norm=?1
             AND (?2 IS NULL OR duration_ms BETWEEN ?2-2000 AND ?2+2000)
             ORDER BY abs(duration_ms-?2), (?3!='' AND album_norm=?3) DESC, id",
        )?;
        let mut rows = stmt.query(params![artist, duration, album])?;
        while let Some(r) = rows.next()? {
            if relaxed(&r.get::<_, String>(1)?) == target {
                return Ok(r.get(0)?);
            }
        }
    }
    Err(Error::NotFound)
}

pub fn search(conn: &Connection, opt: &Options) -> Result<Vec<i64>> {
    let limit = opt.limit.unwrap_or(20).min(50);
    let mut ids = Vec::new();
    if !opt.q.trim().is_empty() {
        // Quote individual tokens so user punctuation never becomes FTS syntax.
        let expr = opt
            .q
            .split(|c: char| !c.is_alphanumeric())
            .filter(|s| !s.is_empty())
            .map(|s| format!("\"{s}\"*"))
            .collect::<Vec<_>>()
            .join(" AND ");
        if expr.is_empty() {
            return Ok(ids);
        }
        let mut stmt = conn.prepare_cached(
            "SELECT rowid FROM tracks_fts WHERE tracks_fts MATCH ?1 ORDER BY rank, rowid LIMIT ?2",
        )?;
        ids = stmt
            .query_map(params![expr, limit], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?;
    } else if !opt.track_name.trim().is_empty() {
        let mut stmt = conn.prepare_cached(
            "SELECT id FROM tracks WHERE instr(title_norm,?1) AND instr(artist_norm,?2)
             AND instr(album_norm,?3) ORDER BY title_norm=?1 DESC, id LIMIT ?4",
        )?;
        ids = stmt
            .query_map(
                params![
                    normalize(&opt.track_name),
                    normalize(&opt.artist_name),
                    normalize(&opt.album_name),
                    limit
                ],
                |r| r.get(0),
            )?
            .collect::<rusqlite::Result<_>>()?;
    }
    Ok(ids)
}

pub fn load(conn: &Connection, id: i64, opt: &Options) -> Result<Track> {
    let mut stmt = conn.prepare_cached(
        "SELECT t.title, t.artist, t.album, t.duration_ms, t.instrumental, t.primary_lang,
         t.isrc, t.apple_music_id, t.spotify_id, t.ncm_id, t.qq_id,
         s.timing_tier, s.timing_source, s.lyrics_source, s.semantic_source, coalesce(s.has_word_sync,0) AS has_word_sync,
         coalesce(s.lines_json,'[]') AS lines_json, coalesce(s.agents_json,'[]') AS agents_json
         FROM tracks t LEFT JOIN timing_tracks s ON t.id=s.track_id WHERE t.id=?1")?;
    let mut rows = stmt.query([id])?;
    let r = rows.next()?.ok_or(Error::NotFound)?;
    Ok(Track {
        id,
        title: r.get("title")?,
        artist: r.get("artist")?,
        album: r.get("album")?,
        duration_ms: r.get("duration_ms")?,
        instrumental: r.get("instrumental")?,
        primary_lang: r.get("primary_lang")?,
        isrc: r.get("isrc")?,
        apple_music_id: r.get("apple_music_id")?,
        spotify_id: r.get("spotify_id")?,
        ncm_id: r.get("ncm_id")?,
        qq_id: r.get("qq_id")?,
        timing_tier: r.get("timing_tier")?,
        timing_source: r.get("timing_source")?,
        lyrics_source: r.get("lyrics_source")?,
        semantic_source: r.get("semantic_source")?,
        has_word_sync: r.get("has_word_sync")?,
        lines: serde_json::from_str(&r.get::<_, String>("lines_json")?)?,
        agents: serde_json::from_str(&r.get::<_, String>("agents_json")?)?,
        overlays: overlays(conn, id, opt)?,
    })
}

fn overlays(conn: &Connection, id: i64, opt: &Options) -> Result<Vec<Overlay>> {
    let langs = opt
        .lang
        .as_deref()
        .map(|s| s.split(',').map(str::trim).collect::<Vec<_>>());
    let mut stmt = conn.prepare_cached(
        "SELECT lang_code,overlay_type,source,lines_map_json FROM language_overlays
         WHERE track_id=?1 ORDER BY overlay_type,lang_code",
    )?;
    let mut rows = stmt.query([id])?;
    let mut selected = Vec::new();
    while let Some(r) = rows.next()? {
        let lang_code: String = r.get(0)?;
        let overlay_type: String = r.get(1)?;
        let pos = match overlay_type.as_str() {
            "roman" if opt.roman.unwrap_or(true) => 0,
            "ruby" if opt.ruby => usize::MAX,
            "translation" => match &langs {
                None => 1,
                Some(langs) => {
                    let Some(index) = langs.iter().position(|l| {
                        !l.eq_ignore_ascii_case("none") && l.eq_ignore_ascii_case(&lang_code)
                    }) else {
                        continue;
                    };
                    index + 1
                }
            },
            _ => continue,
        };
        selected.push((
            pos,
            Overlay {
                lang_code,
                overlay_type,
                source: r.get(2)?,
                lines_map: serde_json::from_str(&r.get::<_, String>(3)?)?,
            },
        ));
    }
    selected.sort_by_key(|(pos, _)| *pos);
    Ok(selected.into_iter().map(|(_, o)| o).collect())
}

pub fn stats(conn: &Connection) -> Result<Value> {
    fn counts(conn: &Connection, sql: &str) -> rusqlite::Result<BTreeMap<String, i64>> {
        conn.prepare(sql)?
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
            .collect()
    }
    let (total, instrumental): (i64, i64) = conn.query_row(
        "SELECT count(*),coalesce(sum(instrumental),0) FROM tracks",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    Ok(json!({
        "total_tracks":total, "instrumental_tracks":instrumental,
        "timing_tiers":counts(conn, "SELECT timing_tier,count(*) FROM timing_tracks GROUP BY timing_tier")?,
        "language_overlays":counts(conn, "SELECT overlay_type,count(*) FROM language_overlays GROUP BY overlay_type")?,
    }))
}

pub fn save(conn: &Connection, id: i64, overlay: Overlay) -> Result<Value> {
    let Overlay {
        lang_code,
        overlay_type,
        source,
        lines_map,
    } = overlay;
    if source.trim().is_empty()
        || !lang_code
            .split('-')
            .all(|s| (1..=8).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric()))
    {
        return Err(Error::Invalid("Invalid language or source"));
    }
    if !matches!(overlay_type.as_str(), "translation" | "roman" | "ruby") {
        return Err(Error::Invalid("Invalid overlay type"));
    }
    for (key, v) in &lines_map {
        let valid_key = key
            .strip_suffix("#bg")
            .unwrap_or(key)
            .strip_prefix('L')
            .is_some_and(|s| {
                !s.is_empty() && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit())
            });
        let valid_value = if overlay_type == "ruby" {
            v.as_array().is_some_and(|a| {
                a.iter().all(|seg| {
                    seg["base"].is_string() && (seg["ruby"].is_null() || seg["ruby"].is_string())
                })
            })
        } else {
            v.is_string()
        };
        if !valid_key || !valid_value {
            return Err(Error::Invalid("Invalid lines_map"));
        }
    }
    // An UPSERT (never REPLACE) runs the shared anti-degradation UPDATE trigger.
    let locked = source == "human";
    conn.execute(
        "INSERT INTO language_overlays(track_id,lang_code,overlay_type,lines_map_json,source,is_locked)
         VALUES (?1,?2,?3,?4,?5,?6)
         ON CONFLICT(track_id,lang_code,overlay_type) DO UPDATE SET
         lines_map_json=excluded.lines_map_json, source=excluded.source,is_locked=excluded.is_locked,
         updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')",
        params![id,lang_code,overlay_type,serde_json::to_string(&lines_map)?,source,locked])?;
    Ok(
        json!({"status":"ok","track_id":id,"lang_code":lang_code,"overlay_type":overlay_type,"source":source,"is_locked":locked}),
    )
}
