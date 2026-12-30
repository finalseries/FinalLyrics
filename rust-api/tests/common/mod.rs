use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, header},
};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use tempfile::TempDir;
use tower::ServiceExt;

pub struct Fixture {
    pub router: Router,
    pub db: Connection,
    pub dir: TempDir,
}

impl Fixture {
    pub fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("data/library.db");
        let router = finallyrics_server::app(path.clone()).unwrap();
        let db = Connection::open(path).unwrap();
        db.execute_batch(r#"
            INSERT INTO tracks (id,title,title_norm,artist,artist_norm,album,album_norm,duration_ms,
                primary_lang,isrc,apple_music_id,spotify_id,ncm_id,qq_id,lrclib_id)
            VALUES (1,'Light & "Glass"','light & "glass"','Duo','duo','Mirror','mirror',123456,
                'ja','TEST123','apple1','spot1','123','qq1',987);
            INSERT INTO tracks (id,title,title_norm,artist,artist_norm,album,album_norm,duration_ms,instrumental)
            VALUES (2,'Blue Sky','blue sky','Straße','strasse','Live','live',100000,0),
                   (3,'Blue Sky','blue sky','Straße','strasse','Studio','studio',101000,0),
                   (4,'Sunrise (Demo)','sunrise (demo)','Duo','duo','','',150000,1);
        "#).unwrap();
        let lines = json!([
            {"id":"L1","begin_ms":18320,"end_ms":22060,"agent":"v1","song_part":"Verse",
             "text":"青 & <sky> (oh)","words":[{"begin_ms":18320,"end_ms":19100,"text":"青 & "},
                {"begin_ms":19100,"end_ms":20200,"text":"<sky> "}],
             "bg":{"begin_ms":20200,"end_ms":22060,"text":"(oh)","words":[
                {"begin_ms":20200,"end_ms":22060,"text":"(oh)"}]}},
            {"id":"L2","begin_ms":22999,"end_ms":25500,"text":"朝","agent":"v2","song_part":"Verse","words":[]},
            {"id":"L3","begin_ms":60000,"end_ms":65001,"text":"echo","agent":"v1000","song_part":"Chorus"},
            {"id":"L4","begin_ms":65001,"end_ms":68000,"text":"end"}
        ]);
        let agents = json!([{"id":"v1","type":"person","name":"A & B"},{"id":"v2","type":"person"},{"id":"v1000","type":"group","name":"Chorus"}]);
        db.execute(
            "INSERT INTO timing_tracks(track_id,timing_tier,tier_rank,timing_source,has_word_sync,
            raw_skeleton_json,lines_json,agents_json,semantic_source)
            VALUES(1,'human_verified',4,'local:ttml',1,?1,?1,?2,'human')",
            params![lines.to_string(), agents.to_string()],
        )
        .unwrap();
        for (lang, kind, source, map) in [
            (
                "en",
                "translation",
                "llm:one",
                json!({"L1":"Sky & <lake>","L1#bg":"(ah)","L2":"morning"}),
            ),
            (
                "zh-Hant",
                "translation",
                "human",
                json!({"L1":"天","L1#bg":"(喔)"}),
            ),
            (
                "ja-Latn",
                "roman",
                "human",
                json!({"L1":"ao","L1#bg":"(o)"}),
            ),
            (
                "ja",
                "ruby",
                "human",
                json!({"L1":[{"base":"青","ruby":"あお"},{"base":" & <sky> "}]}),
            ),
        ] {
            db.execute("INSERT INTO language_overlays(track_id,lang_code,overlay_type,source,lines_map_json)
                        VALUES(1,?1,?2,?3,?4)",params![lang,kind,source,map.to_string()]).unwrap();
        }
        Self { router, db, dir }
    }

    pub async fn request(
        &self,
        path: &str,
        accept: &str,
        data: Option<Value>,
        status: u16,
    ) -> (String, String) {
        let req = Request::builder().uri(path).header(header::ACCEPT, accept);
        let req = if let Some(body) = data {
            req.method("POST")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(body.to_string()))
        } else {
            req.body(Body::empty())
        }
        .unwrap();
        let res = self.router.clone().oneshot(req).await.unwrap();
        let code = res.status();
        let mime = res.headers()[header::CONTENT_TYPE]
            .to_str()
            .unwrap()
            .to_owned();
        let text = String::from_utf8(
            to_bytes(res.into_body(), usize::MAX)
                .await
                .unwrap()
                .to_vec(),
        )
        .unwrap();
        assert_eq!(code, status, "{path} {text}");
        (mime, text)
    }

    pub async fn get(&self, path: &str) -> Value {
        let (mime, body) = self.request(path, "*/*", None, 200).await;
        assert_eq!(mime, "application/json");
        serde_json::from_str(&body).unwrap()
    }
}
