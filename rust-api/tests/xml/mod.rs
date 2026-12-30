use super::Fixture;
use roxmltree::Document;
use serde_json::json;

const TT: &str = "http://www.w3.org/ns/ttml";
const TTM: &str = "http://www.w3.org/ns/ttml#metadata";
const TTS: &str = "http://www.w3.org/ns/ttml#styling";
const IT: &str = "http://music.apple.com/lyric-ttml-internal";
const AMLL: &str = "http://www.example.com/ns/amll";
const XML: &str = "http://www.w3.org/XML/1998/namespace";

#[tokio::test]
async fn duet_word_timing_background_languages_and_provenance() {
    let f = Fixture::new();
    let track = f.get("/api/get/1?lang=zh-Hant,en&ruby=true").await;
    let xml = track["ttmlLyrics"].as_str().unwrap();
    let doc = Document::parse(xml).unwrap();
    let root = doc.root_element();
    assert!(root.has_tag_name((TT, "tt")));
    assert_eq!(root.attribute((IT, "timing")), Some("Word"));
    assert_eq!(root.attribute((XML, "lang")), Some("ja"));
    let agents: Vec<_> = doc
        .descendants()
        .filter(|n| n.has_tag_name((TTM, "agent")))
        .collect();
    assert_eq!(agents.len(), 3);
    assert_eq!(
        agents[0].first_element_child().unwrap().text(),
        Some("A & B")
    );
    assert_eq!(agents[1].attribute((XML, "id")), Some("v2"));
    assert_eq!(agents[2].attribute("type"), Some("group"));
    let meta = |key: &str| {
        doc.descendants()
            .find(|n| n.has_tag_name((AMLL, "meta")) && n.attribute("key") == Some(key))
            .unwrap()
            .attribute("value")
            .unwrap()
    };
    for (key, value) in [
        ("musicName", "Light & \"Glass\""),
        ("artists", "Duo"),
        ("album", "Mirror"),
        ("isrc", "TEST123"),
        ("ncmMusicId", "123"),
        ("qqMusicId", "qq1"),
        ("spotifyId", "spot1"),
        ("appleMusicId", "apple1"),
        ("timingTier", "human_verified"),
        ("timingSource", "local:ttml"),
        ("overlaySource:translation:en", "llm:one"),
        ("overlaySource", "human,llm:one"),
    ] {
        assert_eq!(meta(key), value);
    }
    assert_eq!(track["ruby"]["ja"]["L1"][0]["ruby"], "あお");
    assert!(!xml.contains("ruby:L1"));
    let apple = doc
        .descendants()
        .find(|n| n.has_tag_name((IT, "iTunesMetadata")))
        .unwrap();
    let translations: Vec<_> = apple
        .descendants()
        .filter(|n| n.has_tag_name((IT, "translation")))
        .collect();
    assert_eq!(translations.len(), 2);
    assert_eq!(translations[0].attribute((XML, "lang")), Some("zh-Hant"));
    assert_eq!(translations[1].attribute("type"), Some("subtitle"));
    let first = translations[1].first_element_child().unwrap();
    assert_eq!(first.attribute("for"), Some("L1"));
    assert_eq!(first.text(), Some("Sky & <lake>"));
    assert!(
        apple
            .descendants()
            .any(|n| n.has_tag_name((IT, "transliteration"))
                && n.attribute((XML, "lang")) == Some("ja-Latn"))
    );
    let body = doc
        .descendants()
        .find(|n| n.has_tag_name((TT, "body")))
        .unwrap();
    assert_eq!(body.attribute("dur"), Some("02:03.456"));
    let parts: Vec<_> = body.children().filter(|n| n.is_element()).collect();
    assert_eq!(parts.len(), 3);
    assert_eq!(parts[0].attribute("begin"), Some("00:18.320"));
    assert_eq!(parts[0].attribute("end"), Some("00:25.500"));
    assert_eq!(parts[1].attribute((IT, "song-part")), Some("Chorus"));
    assert_eq!(parts[2].attribute((IT, "song-part")), None);
    let p = parts[0].first_element_child().unwrap();
    assert_eq!(p.attribute((IT, "key")), Some("L1"));
    assert_eq!(
        p.next_sibling_element().unwrap().attribute((TTM, "agent")),
        Some("v2")
    );
    let ruby = p.first_element_child().unwrap();
    assert_eq!(ruby.attribute((TTS, "ruby")), Some("container"));
    let base = ruby.first_element_child().unwrap();
    assert_eq!(base.attribute((TTS, "ruby")), Some("base"));
    assert_eq!(base.text(), Some("青"));
    let above = base.next_sibling_element().unwrap();
    assert_eq!(above.attribute((TTS, "ruby")), Some("textContainer"));
    let reading = above.first_element_child().unwrap();
    assert_eq!(reading.attribute((TTS, "ruby")), Some("text"));
    assert_eq!(reading.text(), Some("あお"));
    assert_eq!(reading.attribute("begin"), Some("00:18.320"));
    assert_eq!(reading.attribute("end"), Some("00:19.054"));
    let word = ruby.next_sibling_element().unwrap();
    assert_eq!(word.text(), Some(" & "));
    assert_eq!(word.attribute("begin"), Some("00:19.054"));
    assert_eq!(word.attribute("end"), Some("00:19.100"));
    let word = word.next_sibling_element().unwrap();
    assert_eq!(word.text(), Some("<sky> "));
    assert_eq!(word.attribute("begin"), Some("00:19.100"));
    let bg = p
        .children()
        .find(|n| n.attribute((TTM, "role")) == Some("x-bg"))
        .unwrap();
    assert_eq!(bg.attribute("begin"), Some("00:20.200"));
    assert_eq!(bg.first_element_child().unwrap().text(), Some("(oh)"));
    for (node, expected) in [
        (p, ["ao", "天", "Sky & <lake>"]),
        (bg, ["(o)", "(喔)", "(ah)"]),
    ] {
        let spans: Vec<_> = node
            .children()
            .filter(|n| {
                matches!(
                    n.attribute((TTM, "role")),
                    Some("x-roman" | "x-translation")
                )
            })
            .collect();
        assert_eq!(
            spans.iter().map(|n| n.text().unwrap()).collect::<Vec<_>>(),
            expected
        );
        assert_eq!(spans[1].attribute((XML, "lang")), Some("zh-Hant"));
    }
}

#[tokio::test]
async fn style_filters_are_independent_and_deterministic() {
    let f = Fixture::new();
    for (params, header, inline) in [
        ("style=both", true, true),
        ("style=apple", true, false),
        ("style=amll", false, true),
    ] {
        let url = format!("/api/get/1?{params}&lang=EN&roman=false");
        let t = f.get(&url).await;
        assert_eq!(t, f.get(&url).await);
        assert_eq!(t["overlaySources"], json!({"translation:en":"llm:one"}));
        let xml = t["ttmlLyrics"].as_str().unwrap();
        Document::parse(xml).unwrap();
        assert_eq!(xml.contains("<iTunesMetadata"), header);
        assert_eq!(xml.contains("<text for=\"L1#bg\">(ah)</text>"), header);
        assert_eq!(xml.contains("x-translation"), inline);
        assert!(
            !xml.contains("x-roman") && !xml.contains("transliterations") && !xml.contains("ruby")
        );
        assert!(xml.contains("x-bg"));
    }
    let none = f.get("/api/get/1?lang=none&roman=false").await;
    assert_eq!(none["overlaySources"], json!({}));
    assert!(
        !none["ttmlLyrics"]
            .as_str()
            .unwrap()
            .contains("iTunesMetadata")
    );
    assert_eq!(
        f.get("/api/get/1?lang=none").await["overlaySources"],
        json!({"roman:ja-Latn":"human"})
    );
}

#[tokio::test]
async fn line_timing_escapes_xml_and_does_not_duplicate_background() {
    let f = Fixture::new();
    let lines = json!([{"id":"L1","begin_ms":111,"end_ms":2100,
        "text":"a < b & c\u{1} (echo)","bg":{"begin_ms":1000,"end_ms":2000,"text":"(echo)"}}]);
    f.db.execute("INSERT INTO timing_tracks(track_id,timing_tier,tier_rank,timing_source,raw_skeleton_json,lines_json)
        VALUES(2,'line_synced',1,'local:lrc',?1,?1)",[lines.to_string()]).unwrap();
    let (_, xml) = f.request("/api/get/2?format=ttml", "*/*", None, 200).await;
    let doc = Document::parse(&xml).unwrap();
    assert_eq!(doc.root_element().attribute((IT, "timing")), Some("Line"));
    assert_eq!(xml.matches("(echo)").count(), 1);
    let p = doc
        .descendants()
        .find(|n| n.has_tag_name((TT, "p")))
        .unwrap();
    assert_eq!(p.text(), Some("a < b & c� "));
    assert_eq!(p.attribute((TTM, "agent")), Some("v1"));
}

#[tokio::test]
async fn separate_background_is_preserved_in_text_formats() {
    let f = Fixture::new();
    let lines = json!([{"id":"L1","begin_ms":1000,"end_ms":2000,
        "text":"lead","bg":{"begin_ms":1300,"end_ms":2000,"text":"(echo)"}}]);
    f.db.execute(
        "UPDATE timing_tracks SET lines_json=?1 WHERE track_id=1",
        [lines.to_string()],
    )
    .unwrap();
    let t = f.get("/api/get/1").await;
    assert_eq!(t["plainLyrics"], "lead (echo)");
    assert_eq!(t["syncedLyrics"], "[00:01.00] lead (echo)");
}
