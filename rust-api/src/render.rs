use crate::model::{Options, Style, Track, Word};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

fn time(ms: u64) -> String {
    let seconds = ms / 1000;
    let minutes = seconds / 60;
    let mut text = format!("{:02}:{:02}.{:03}", minutes % 60, seconds % 60, ms % 1000);
    if minutes >= 60 {
        text = format!("{:02}:{text}", minutes / 60);
    }
    text
}

pub fn plain(track: &Track) -> String {
    track
        .lines
        .iter()
        .map(|line| line.combined_text())
        .collect::<Vec<_>>()
        .join("\n")
}

pub fn lrc(track: &Track, opt: &Options) -> String {
    if track.timing_tier.as_deref() == Some("plain_unsynced") {
        return String::new();
    }
    let mut lines = Vec::new();
    for line in &track.lines {
        let cs = (line.main.begin_ms as f64 / 10.).round_ties_even() as u64;
        let stamp = format!("[{:02}:{:02}.{:02}]", cs / 6000, cs / 100 % 60, cs % 100);
        lines.push(format!("{stamp} {}", line.combined_text()));
        if opt.lang.is_some() {
            let bg = format!("{}#bg", line.id);
            for overlay in track.by_kind("translation") {
                let text = [overlay.text(&line.id), overlay.text(&bg)]
                    .into_iter()
                    .flatten()
                    .collect::<Vec<_>>()
                    .join(" ");
                if !text.is_empty() {
                    lines.push(format!("{stamp} {text}"));
                }
            }
        }
    }
    lines.join("\n")
}

pub fn json_track(track: &Track, opt: &Options) -> Value {
    let sources = track
        .overlays
        .iter()
        .map(|o| (format!("{}:{}", o.overlay_type, o.lang_code), &o.source))
        .collect::<BTreeMap<_, _>>();
    let mut response = json!({
        "id":track.id, "name":track.title, "trackName":track.title,
        "artistName":track.artist, "albumName":track.album, "duration":track.duration_ms as f64/1000.,
        "instrumental":track.instrumental, "hasWordSync":track.has_word_sync,
        "plainLyrics":(!track.lines.is_empty()).then(|| plain(track)),
        "syncedLyrics":(!track.lines.is_empty() && track.timing_tier.as_deref()!=Some("plain_unsynced")).then(|| lrc(track,opt)),
        "ttmlLyrics":ttml(track,opt), "timingTier":track.timing_tier, "timingSource":track.timing_source,
        "lyricsSource":track.lyrics_source,
        "semanticSource":track.semantic_source, "overlaySources":sources,
        "primaryLang":track.primary_lang, "isrc":track.isrc,
    });
    if opt.ruby {
        response["ruby"] = json!(
            track
                .by_kind("ruby")
                .map(|o| (&o.lang_code, &o.lines_map))
                .collect::<BTreeMap<_, _>>()
        );
    }
    response
}

// Tag and attribute names are static. All database values go through text(),
// including attributes, where literal XML whitespace would be normalized.
#[derive(Default)]
struct Xml(String);

impl Xml {
    fn text(&mut self, value: &str) {
        for c in value.chars() {
            match c {
                '&' => self.0.push_str("&amp;"),
                '<' => self.0.push_str("&lt;"),
                '>' => self.0.push_str("&gt;"),
                '"' => self.0.push_str("&quot;"),
                '\'' => self.0.push_str("&apos;"),
                '\n' => self.0.push_str("&#10;"),
                '\r' => self.0.push_str("&#13;"),
                '\t' => self.0.push_str("&#9;"),
                '\0'..='\u{1f}' | '\u{fffe}' | '\u{ffff}' => self.0.push('\u{fffd}'),
                _ => self.0.push(c),
            }
        }
    }

    fn start(&mut self, tag: &'static str, attrs: &[(&'static str, &str)]) {
        self.0.push('<');
        self.0.push_str(tag);
        for (name, value) in attrs {
            self.0.push(' ');
            self.0.push_str(name);
            self.0.push_str("=\"");
            self.text(value);
            self.0.push('"');
        }
        self.0.push('>');
    }

    fn end(&mut self, tag: &'static str) {
        self.0.push_str("</");
        self.0.push_str(tag);
        self.0.push('>');
    }

    fn empty(&mut self, tag: &'static str, attrs: &[(&'static str, &str)]) {
        self.start(tag, attrs);
        self.0.pop();
        self.0.push_str("/>");
    }

    fn meta(&mut self, key: &str, value: &str) {
        self.empty("amll:meta", &[("key", key), ("value", value)]);
    }

    fn metadata(&mut self, track: &Track, inline_only: bool) {
        for agent in &track.agents {
            let attrs = [("type", agent.kind.as_str()), ("xml:id", agent.id.as_str())];
            if let Some(name) = &agent.name {
                self.start("ttm:agent", &attrs);
                self.start("ttm:name", &[("type", "full")]);
                self.text(name);
                self.end("ttm:name");
                self.end("ttm:agent");
            } else {
                self.empty("ttm:agent", &attrs);
            }
        }
        self.meta("musicName", &track.title);
        self.meta("artists", &track.artist);
        self.meta("album", &track.album);
        for (key, value) in [
            ("isrc", &track.isrc),
            ("ncmMusicId", &track.ncm_id),
            ("qqMusicId", &track.qq_id),
            ("spotifyId", &track.spotify_id),
            ("appleMusicId", &track.apple_music_id),
            ("timingTier", &track.timing_tier),
            ("timingSource", &track.timing_source),
            ("semanticSource", &track.semantic_source),
        ] {
            if let Some(value) = value {
                self.meta(key, value);
            }
        }
        let mut sources = Vec::new();
        for o in &track.overlays {
            self.meta(
                &format!("overlaySource:{}:{}", o.overlay_type, o.lang_code),
                &o.source,
            );
            if !sources.contains(&o.source.as_str()) {
                sources.push(o.source.as_str());
            }
        }
        self.meta("overlaySource", &sources.join(","));
        if !inline_only && track.overlays.iter().any(|o| o.overlay_type != "ruby") {
            self.start(
                "iTunesMetadata",
                &[("xmlns", "http://music.apple.com/lyric-ttml-internal")],
            );
            for (kind, container, tag) in [
                ("translation", "translations", "translation"),
                ("roman", "transliterations", "transliteration"),
            ] {
                let mut overlays = track.by_kind(kind).peekable();
                if overlays.peek().is_none() {
                    continue;
                }
                self.start(container, &[]);
                for o in overlays {
                    if kind == "translation" {
                        self.start(tag, &[("type", "subtitle"), ("xml:lang", &o.lang_code)]);
                    } else {
                        self.start(tag, &[("xml:lang", &o.lang_code)]);
                    }
                    for (key, value) in &o.lines_map {
                        if let Some(text) = value.as_str() {
                            self.start("text", &[("for", key)]);
                            self.text(text);
                            self.end("text");
                        }
                    }
                    self.end(tag);
                }
                self.end(container);
            }
            self.end("iTunesMetadata");
        }
    }

    fn lyrics(&mut self, track: &Track, key: &str, words: &[Word], line: &str) {
        let text: Vec<char> = if words.is_empty() {
            line.chars().collect()
        } else {
            words.iter().flat_map(|w| w.text.chars()).collect()
        };
        let segments = track.by_kind("ruby").find_map(|o| o.lines_map.get(key));
        let marks = segments.map_or(vec![], |s| readings(&text, s));
        if !marks.is_empty() {
            return self.ruby(&text, words, &marks);
        }
        if words.is_empty() {
            self.text(line);
        }
        for w in words {
            self.start(
                "span",
                &[("begin", &time(w.begin_ms)), ("end", &time(w.end_ms))],
            );
            self.text(&w.text);
            self.end("span");
        }
    }

    fn ruby(&mut self, text: &[char], words: &[Word], marks: &[Reading]) {
        // One span for the whole line only repeats the line's time. Sharing it among
        // the pieces would invent word timing.
        let length = text.iter().rposition(|c| !c.is_whitespace());
        let whole = marks[0].start == 0 && Some(marks[0].end) == length.map(|l| l + 1);
        let words = if words.len() == 1 && !whole {
            &[]
        } else {
            words
        };
        let times = letter_times(text, words, marks);
        // Plain text is cut where a word or a reading begins or ends.
        let mut cuts = BTreeSet::from([0, text.len()]);
        let mut position = 0;
        for word in words {
            position += word.text.chars().count();
            cuts.insert(position);
        }
        for mark in marks {
            cuts.retain(|cut| *cut <= mark.start || *cut >= mark.end);
            cuts.extend([mark.start, mark.end]);
        }
        let cuts: Vec<_> = cuts.into_iter().collect();
        for edge in cuts.windows(2) {
            let (start, end) = (edge[0], edge[1]);
            let piece: String = text[start..end].iter().collect();
            let sung = (!words.is_empty()).then(|| (time(times[start].0), time(times[end - 1].1)));
            let mut attrs = Vec::new();
            if let Some((begin, end)) = &sung {
                attrs.extend([("begin", begin.as_str()), ("end", end.as_str())]);
            }
            if let Some(mark) = marks.iter().find(|m| m.start == start) {
                self.start("span", &[("tts:ruby", "container")]);
                self.start("span", &[("tts:ruby", "base")]);
                self.text(&piece);
                self.end("span");
                self.start("span", &[("tts:ruby", "textContainer")]);
                attrs.insert(0, ("tts:ruby", "text"));
                self.start("span", &attrs);
                self.text(mark.text);
                self.end("span");
                self.end("span");
                self.end("span");
            } else if sung.is_some() && !piece.trim().is_empty() {
                self.start("span", &attrs);
                self.text(&piece);
                self.end("span");
            } else {
                self.text(&piece);
            }
        }
    }

    fn inline(&mut self, track: &Track, key: &str) {
        for o in &track.overlays {
            if let Some(text) = o.text(key) {
                let role = if o.overlay_type == "roman" {
                    "x-roman"
                } else {
                    "x-translation"
                };
                self.start("span", &[("ttm:role", role), ("xml:lang", &o.lang_code)]);
                self.text(text);
                self.end("span");
            }
        }
    }
}

struct Reading<'a> {
    start: usize,
    end: usize,
    text: &'a str,
}

/// Locates each reading in the text, or none if the segments belong to another text.
fn readings<'a>(text: &[char], segments: &'a Value) -> Vec<Reading<'a>> {
    let segments: Vec<(&str, &str)> = segments
        .as_array()
        .into_iter()
        .flatten()
        .map(|s| {
            let of = |key: &str| s.get(key).and_then(Value::as_str).unwrap_or_default();
            (of("base"), of("ruby"))
        })
        .collect();
    let bases: String = segments.iter().map(|s| s.0).collect();
    let own: String = text.iter().collect();
    if bases.trim() != own.trim() {
        return vec![];
    }
    let blank = |s: &str| s.chars().take_while(|c| c.is_whitespace()).count();
    let (before, mut position) = (blank(&bases), 0);
    let shift = blank(&own);
    let mut marks = Vec::new();
    for (base, reading) in segments {
        let start = (position + shift).checked_sub(before);
        position += base.chars().count();
        let end = (position + shift).saturating_sub(before);
        if let Some(start) = start
            && !reading.is_empty()
            && !base.trim().is_empty()
            && end <= text.len()
        {
            let text = reading;
            marks.push(Reading { start, end, text });
        }
    }
    marks
}

/// Shares each word's time among its letters, by the length of what is sung.
fn letter_times(text: &[char], words: &[Word], marks: &[Reading]) -> Vec<(u64, u64)> {
    let mut weights: Vec<u64> = text
        .iter()
        .map(|c| match c {
            c if c.is_whitespace() => 0,
            c if c.is_alphanumeric() => 8,
            _ => 1,
        })
        .collect();
    for mark in marks {
        let length = mark.end - mark.start;
        let weight = (8 * mark.text.chars().count() / length).max(1);
        weights[mark.start..mark.end].fill(weight as u64);
    }
    let mut times = Vec::with_capacity(text.len());
    for word in words {
        let own = &weights[times.len()..times.len() + word.text.chars().count()];
        let total = own.iter().sum::<u64>().max(1);
        let at =
            |done: u64| word.begin_ms + word.end_ms.saturating_sub(word.begin_ms) * done / total;
        let mut done = 0;
        for weight in own {
            times.push((at(done), at(done + weight)));
            done += weight;
        }
    }
    times
}

pub fn ttml(track: &Track, opt: &Options) -> String {
    let inline = !matches!(opt.style, Style::Apple);
    let mut xml = Xml::default();
    let lang = track.primary_lang.as_deref().filter(|l| !l.is_empty());
    let mut attrs = vec![
        ("xmlns", "http://www.w3.org/ns/ttml"),
        ("xmlns:ttm", "http://www.w3.org/ns/ttml#metadata"),
        ("xmlns:itunes", "http://music.apple.com/lyric-ttml-internal"),
        ("xmlns:amll", "http://www.example.com/ns/amll"),
    ];
    if track.by_kind("ruby").next().is_some() {
        attrs.push(("xmlns:tts", "http://www.w3.org/ns/ttml#styling"));
    }
    attrs.extend([
        ("xml:lang", lang.unwrap_or("und")),
        (
            "itunes:timing",
            if track.has_word_sync { "Word" } else { "Line" },
        ),
    ]);
    xml.start("tt", &attrs);
    xml.start("head", &[]);
    xml.start("metadata", &[]);
    xml.metadata(track, matches!(opt.style, Style::Amll));
    xml.end("metadata");
    xml.end("head");
    let duration = track
        .lines
        .iter()
        .fold(track.duration_ms, |end, line| end.max(line.main.end_ms));
    xml.start("body", &[("dur", &time(duration))]);
    for part in track.lines.chunk_by(|a, b| a.song_part == b.song_part) {
        let first = &part[0];
        let last = &part[part.len() - 1];
        let begin = time(first.main.begin_ms);
        let end = time(last.main.end_ms);
        let mut attrs = vec![("begin", begin.as_str()), ("end", end.as_str())];
        if let Some(name) = &first.song_part {
            attrs.push(("itunes:song-part", name));
        }
        xml.start("div", &attrs);
        for line in part {
            xml.start(
                "p",
                &[
                    ("begin", &time(line.main.begin_ms)),
                    ("end", &time(line.main.end_ms)),
                    ("ttm:agent", line.agent.as_deref().unwrap_or("v1")),
                    ("itunes:key", &line.id),
                ],
            );
            let words = if track.has_word_sync {
                line.main.words.as_slice()
            } else {
                &[]
            };
            xml.lyrics(track, &line.id, words, line.main_text());
            if let Some(bg) = &line.bg {
                let key = format!("{}#bg", line.id);
                xml.start(
                    "span",
                    &[
                        ("ttm:role", "x-bg"),
                        ("begin", &time(bg.begin_ms)),
                        ("end", &time(bg.end_ms)),
                    ],
                );
                xml.lyrics(track, &key, &bg.words, &bg.text);
                if inline {
                    xml.inline(track, &key);
                }
                xml.end("span");
            }
            if inline {
                xml.inline(track, &line.id);
            }
            xml.end("p");
        }
        xml.end("div");
    }
    xml.end("body");
    xml.end("tt");
    xml.0
}
