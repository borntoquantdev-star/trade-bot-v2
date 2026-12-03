//! Where the board's own server is.
//!
//! In the browser there is nothing to decide: the page was served by that
//! server, so a relative path is both correct and the only thing that keeps
//! working when the board is deployed behind someone else's hostname.
//!
//! The native window has no page and therefore no origin, and a relative
//! path there is not a URL at all. It reads `BOARD_API` instead, so the
//! desktop build - which compiles in seconds rather than minutes and is the
//! quick way to work on these cards - can watch a real bot through a server
//! that is already running.

/// The board server's address for the native build, when `BOARD_API` says
/// nothing. The same port the server listens on by default.
#[cfg(not(target_arch = "wasm32"))]
const DEFAULT_BASE: &str = "http://127.0.0.1:4340";

/// How long a request may be in the air before the board stops waiting for
/// it and asks again.
///
/// Every fetch on this board is guarded by "one at a time", which is what
/// keeps a 60 fps repaint from flooding the server. If an answer never
/// arrives - a connection that dies mid-flight, a laptop that slept - that
/// guard never lifts and the card behind it is frozen for the rest of the
/// session, with nothing on screen to say so.
pub const LOST: f64 = 20.0;

/// Is a request sent at `sent_at` still worth waiting for?
pub fn still_waiting(sent_at: Option<f64>, now: f64) -> bool {
    matches!(sent_at, Some(at) if now - at < LOST && now >= at)
}

/// A GET that the browser is allowed to attach our session cookie to.
///
/// **ใช้อันนี้เสมอ อย่าเรียก `ehttp::Request::get` ตรง ๆ** · ehttp ตั้งต้นเป็น
/// `Credentials::Omit` แปลว่าสั่งเบราว์เธอร์ว่า "อย่าแนบคุกกี้ไป" · หน้าเว็บจึงเปิด
/// ได้ (HTML/JS/WASM โหลดด้วยเบราว์เธอร์เอง คุกกี้ไปครบ) แต่**ทุกการ์ดว่าง
/// เพราะ `/api/*` ได้ 401 หมด** — อาการที่หน้าตาเหมือนด่านรหัสพัง ทั้งที่คนล็อกอินแล้ว
///
/// `SameOrigin` ไม่ใช่ `Include`: คุกกี้ไปเฉพาะคำขอที่อยู่โหสต์เดียวกัน
/// คำขอไปตลาดสาธารณะของ GRVT จึงไม่พาตั๋วของเราออกไปนอกบ้าน
pub fn get(url: impl ToString) -> ehttp::Request {
    with_session(ehttp::Request::get(url))
}

/// A POST with the same rule as [`get`].
pub fn post(url: impl ToString, body: Vec<u8>) -> ehttp::Request {
    with_session(ehttp::Request::post(url, body))
}

fn with_session(request: ehttp::Request) -> ehttp::Request {
    #[cfg(target_arch = "wasm32")]
    let request = {
        let mut request = request;
        request.credentials = ehttp::Credentials::SameOrigin;
        request
    };
    request
}

/// Turn a route into something the HTTP client can fetch.
///
/// `path` always starts with a slash, as it appears in the server's router.
pub fn url(path: &str) -> String {
    #[cfg(target_arch = "wasm32")]
    {
        path.to_owned()
    }
    #[cfg(not(target_arch = "wasm32"))]
    {
        join(&base(), path)
    }
}

#[cfg(not(target_arch = "wasm32"))]
fn base() -> String {
    std::env::var("BOARD_API")
        .ok()
        .map(|value| value.trim().to_owned())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| DEFAULT_BASE.to_owned())
}

/// Glue a base and a path together with exactly one slash between them.
#[cfg(not(target_arch = "wasm32"))]
fn join(base: &str, path: &str) -> String {
    format!(
        "{}/{}",
        base.trim_end_matches('/'),
        path.trim_start_matches('/')
    )
}

#[cfg(all(test, not(target_arch = "wasm32")))]
mod tests {
    /// ทุกคำขอต้องออกทาง `api::get` / `api::post` เท่านั้น
    ///
    /// `ehttp::Request::get` ตรง ๆ คอมไพล์ผ่าน รันผ่าน เทสอื่นผ่าน และ**พังเฉพาะ
    /// ตอนอยู่หลังด่านรหัส** เพราะ ehttp ตั้งต้นเป็น `Credentials::Omit`
    /// คือสั่งเบราว์เธอร์ว่าอย่าแนบคุกกี้ · เทสนี้อ่านโค้ดแทนเบราว์เธอร์
    #[test]
    fn no_request_skips_the_session_helpers() {
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
        let mut offenders = Vec::new();
        for entry in std::fs::read_dir(&dir).expect("src is readable") {
            let path = entry.expect("entry").path();
            if path.extension().and_then(|e| e.to_str()) != Some("rs") {
                continue;
            }
            if path.file_name().and_then(|n| n.to_str()) == Some("api.rs") {
                continue;
            }
            let text = std::fs::read_to_string(&path).expect("file is readable");
            for (number, line) in text.lines().enumerate() {
                if line.contains("ehttp::Request::get(") || line.contains("ehttp::Request::post(")
                {
                    offenders.push(format!("{}:{}", path.display(), number + 1));
                }
            }
        }
        assert!(
            offenders.is_empty(),
            "these build a request without the session cookie, so the gate answers 401: {offenders:?}"
        );
    }

    use super::*;

    #[test]
    fn a_request_that_never_came_back_stops_blocking_the_next_one() {
        assert!(still_waiting(Some(100.0), 105.0), "ห้าวินาที ยังรอได้");
        assert!(
            !still_waiting(Some(100.0), 100.0 + LOST),
            "เกินเวลาแล้วต้องถามใหม่ ไม่ใช่ค้างทั้ง session"
        );
        assert!(!still_waiting(None, 100.0), "ไม่ได้ส่งอะไรออกไป ก็ไม่ได้รออะไร");
    }

    #[test]
    fn a_clock_that_jumped_backwards_does_not_wedge_a_card() {
        // egui's frame clock starts at zero on a fresh window; a stored
        // timestamp from the future would otherwise block for ever.
        assert!(!still_waiting(Some(500.0), 1.0));
    }

    #[test]
    fn a_base_with_a_trailing_slash_does_not_produce_a_double_one() {
        assert_eq!(
            join("http://127.0.0.1:4340/", "/api/state"),
            "http://127.0.0.1:4340/api/state"
        );
        assert_eq!(
            join("http://127.0.0.1:4340", "/api/state"),
            "http://127.0.0.1:4340/api/state"
        );
    }

    #[test]
    fn a_path_with_a_query_string_survives_whole() {
        assert_eq!(
            join("http://host", "/api/candles?symbol=BTC_USDT_Perp&limit=400"),
            "http://host/api/candles?symbol=BTC_USDT_Perp&limit=400"
        );
    }
}
