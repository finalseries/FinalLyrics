use serde::Deserialize;
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Format {
    Json,
    Ttml,
    Plain,
    Lrc,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Style {
    #[default]
    Both,
    Amll,
    Apple,
}

#[derive(Deserialize, Default)]
#[serde(default)]
pub struct Options {
    pub id: Option<i64>,
    pub isrc: String,
    pub apple_music_id: String,
    pub spotify_id: String,
    pub ncm_id: String,
    pub qq_id: String,
    pub lrclib_id: String,
    pub track_name: String,
    pub artist_name: String,
    pub album_name: String,
    pub duration: Option<f64>,
    pub duration_ms: Option<i64>,
    pub q: String,
    pub limit: Option<usize>,
    pub lang: Option<String>,
    pub roman: Option<bool>,
    pub ruby: bool,
    pub style: Style,
    pub format: Option<Format>,
}

#[derive(Deserialize)]
pub struct Agent {
    pub id: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub name: Option<String>,
}

#[derive(Deserialize)]
pub struct Word {
    pub begin_ms: u64,
    pub end_ms: u64,
    pub text: String,
}

#[derive(Deserialize)]
pub struct Vocal {
    pub begin_ms: u64,
    pub end_ms: u64,
    pub text: String,
    #[serde(default)]
    pub words: Vec<Word>,
}

#[derive(Deserialize)]
pub struct Line {
    pub id: String,
    pub agent: Option<String>,
    pub song_part: Option<String>,
    #[serde(flatten)]
    pub main: Vocal,
    pub bg: Option<Vocal>,
}

impl Line {
    pub fn main_text(&self) -> &str {
        // Some imports retain a background prefix or suffix in the original line.
        let text = self.main.text.as_str();
        let Some(bg) = &self.bg else { return text };
        text.strip_suffix(&bg.text)
            .or_else(|| text.strip_prefix(&bg.text))
            .unwrap_or(text)
    }

    pub fn combined_text(&self) -> String {
        let text = &self.main.text;
        if let Some(bg) = &self.bg
            && !text.starts_with(&bg.text)
            && !text.ends_with(&bg.text)
        {
            return format!("{} {}", text.trim_end(), bg.text.trim_start())
                .trim()
                .to_owned();
        }
        text.clone()
    }
}

fn human() -> String {
    "human".into()
}

#[derive(Deserialize)]
pub struct Overlay {
    pub lang_code: String,
    pub overlay_type: String,
    #[serde(default = "human")]
    pub source: String,
    pub lines_map: BTreeMap<String, Value>,
}

impl Overlay {
    pub fn text(&self, key: &str) -> Option<&str> {
        self.lines_map.get(key)?.as_str()
    }
}

pub struct Track {
    pub id: i64,
    pub title: String,
    pub artist: String,
    pub album: String,
    pub duration_ms: u64,
    pub instrumental: bool,
    pub primary_lang: Option<String>,
    pub isrc: Option<String>,
    pub apple_music_id: Option<String>,
    pub spotify_id: Option<String>,
    pub ncm_id: Option<String>,
    pub qq_id: Option<String>,
    pub timing_tier: Option<String>,
    pub timing_source: Option<String>,
    pub lyrics_source: Option<String>,
    pub semantic_source: Option<String>,
    pub has_word_sync: bool,
    pub lines: Vec<Line>,
    pub agents: Vec<Agent>,
    pub overlays: Vec<Overlay>,
}

impl Track {
    pub fn by_kind<'a>(&'a self, kind: &'a str) -> impl Iterator<Item = &'a Overlay> {
        self.overlays.iter().filter(move |o| o.overlay_type == kind)
    }
}
