//! Headless E2E for the WhatsApp GTK wrapper, driven through narkina.
//!
//! The app is launched as `whatsapp.py --test` inside an isolated cage
//! session (headless backend, isolated HOME + XDG_RUNTIME_DIR, no
//! session DBus). Test IO goes through a per-session directory passed
//! via WHATSAPP_TEST_DIR:
//!   F11 — app reads a command from  $WHATSAPP_TEST_DIR/whatsapp-test-input.txt
//!   F12 — app dumps state to        $WHATSAPP_TEST_DIR/whatsapp-test-state.txt
//!
//! One #[test] runs the whole scenario: fixed file paths inside the
//! session mean steps are ordered, and a single cage launch keeps the
//! suite fast (WebKit + WhatsApp warmup dominates).

use narkina::{Modifier, Session};
use std::fs;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::thread;
use std::path::PathBuf;
use std::time::{Duration, Instant};

const APP: &str = "../../whatsapp.py";
const WARMUP: Duration = Duration::from_millis(8000);
const CMD_DELAY: Duration = Duration::from_millis(800);

/// Hard RLIMIT_NOFILE of this process (inherited by the app), from procfs.
fn hard_nofile() -> String {
    fs::read_to_string("/proc/self/limits")
        .ok()
        .and_then(|l| {
            l.lines()
                .find(|l| l.starts_with("Max open files"))
                .and_then(|l| l.split_whitespace().nth(4).map(String::from))
        })
        .unwrap_or_else(|| "524288".into())
}

struct Harness {
    session: Session,
    test_dir: PathBuf,
}

impl Harness {
    /// `name` keeps concurrent #[test]s in one process on separate test dirs.
    fn launch(name: &str) -> Self {
        Self::launch_with_env(name, &[])
    }

    /// `env` adds variables to the app's environment (e.g. GST_DEBUG).
    fn launch_with_env(name: &str, env: &[(&str, &str)]) -> Self {
        let app = fs::canonicalize(APP).expect("whatsapp.py not found relative to test crate");
        let test_dir = std::env::temp_dir()
            .join(format!("whatsapp-e2e-{}-{name}", std::process::id()));
        let _ = fs::remove_dir_all(&test_dir);
        fs::create_dir_all(&test_dir).unwrap();

        // GNOME launches apps with systemd's default fd soft limit (1024);
        // a dev shell often carries a raised one that would mask fd-exhaustion
        // bugs, so pin the soft limit to what a real launch gets.
        let mut builder = Session::builder("prlimit")
            .arg(format!("--nofile=1024:{}", hard_nofile()))
            .arg(&app)
            .arg("--test")
            .env("WHATSAPP_TEST_DIR", &test_dir)
            .env("WHATSAPP_CACHE_CAP", "1024");
        for (k, v) in env {
            builder = builder.env(k, v);
        }
        let session = builder
            .stderr_to_file(test_dir.join("app-stderr.log"))
            .expect("stderr redirect failed")
            .spawn()
            .expect("failed to launch whatsapp.py under cage");
        session.sleep(WARMUP);
        Harness { session, test_dir }
    }

    /// The app's captured stderr (dev log in --test mode), for assertion messages.
    fn app_log(&self) -> String {
        fs::read_to_string(self.test_dir.join("app-stderr.log")).unwrap_or_default()
    }

    fn input_file(&self) -> PathBuf {
        self.test_dir.join("whatsapp-test-input.txt")
    }

    fn state_file(&self) -> PathBuf {
        self.test_dir.join("whatsapp-test-state.txt")
    }

    /// Write a command + payload, press F11 to make the app execute it.
    fn send_cmd(&self, lines: &[&str]) {
        fs::write(self.input_file(), lines.join("\n")).unwrap();
        assert!(self.session.press_key("F11"), "wtype F11 failed");
        self.session.sleep(CMD_DELAY);
    }

    /// Press F12, wait for the state dump, parse `key=value` lines.
    fn dump_state(&self) -> Vec<(String, String)> {
        let _ = fs::remove_file(self.state_file());
        assert!(self.session.press_key("F12"), "wtype F12 failed");
        // Generous: key events round-trip through the web process before GTK
        // shortcuts see them, so a busy web process delays F12 by seconds.
        let deadline = Instant::now() + Duration::from_secs(10);
        while !self.state_file().exists() {
            if Instant::now() >= deadline {
                let log = fs::read_to_string(self.test_dir.join("app-stderr.log"))
                    .unwrap_or_default();
                panic!("state file never appeared; app stderr:\n{log}");
            }
            std::thread::sleep(Duration::from_millis(150));
        }
        let raw = fs::read_to_string(self.state_file()).unwrap();
        raw.lines()
            .filter_map(|l| l.split_once('=').map(|(k, v)| (k.into(), v.into())))
            .collect()
    }

    fn state(&self, key: &str) -> String {
        self.dump_state()
            .into_iter()
            .find(|(k, _)| k == key)
            .map(|(_, v)| v)
            .unwrap_or_default()
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.test_dir);
    }
}

/// Local HTTP server that serves `body` as a `Content-Disposition: attachment`
/// download, holding the body back for `hold` after its first chunk so the
/// download stays observably in flight. Each connection gets its own thread,
/// so a second request for the same URL is answered while the first is
/// still held — exactly what a repeat click on a link produces.
fn serve_attachment(name: &str, body: Vec<u8>, hold: Duration) -> (String, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind local http server");
    let url = format!("http://{}/{}", listener.local_addr().unwrap(), name);
    let name = name.to_string();
    let hits = Arc::new(AtomicUsize::new(0));
    let counter = hits.clone();
    thread::spawn(move || {
        for conn in listener.incoming() {
            let Ok(mut stream) = conn else { break };
            counter.fetch_add(1, Ordering::SeqCst);
            let (name, body) = (name.clone(), body.clone());
            thread::spawn(move || {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n\
                     Content-Disposition: attachment; filename=\"{name}\"\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                // WebKit sniffs the MIME of a main resource from its first
                // body bytes before it runs the RESPONSE policy, so headers
                // alone never start the download: send a first chunk, then
                // hold the rest.
                let (first, rest) = body.split_at(body.len().min(4096));
                let _ = stream.write_all(head.as_bytes());
                let _ = stream.write_all(first);
                let _ = stream.flush();
                thread::sleep(hold);
                let _ = stream.write_all(rest);
            });
        }
    });
    (url, hits)
}

/// Local HTTP server for a GIF-panel-shaped page: `/gifs.html` holds
/// `count` autoplaying, looping, muted `<video>` tiles — what WhatsApp's GIF
/// panel renders (its "GIFs" are MP4s) — and re-renders the panel with fresh
/// elements every 3 s, the way React does on a GIF search or a chat scroll.
/// The page drives itself, so the test needs no input while it plays, and
/// reports progress in its title — `gif grid gen=N playing=M` — which the
/// app reads without injecting JS. Returns the page URL.
fn serve_gif_grid(count: usize) -> String {
    let mp4: &'static [u8] = include_bytes!("../fixtures/gif.mp4");
    let tiles: String = (0..count)
        .map(|i| format!("<video src=\"/gif-{i}.mp4\" autoplay loop muted playsinline \
                          width=\"32\" height=\"24\"></video>"))
        .collect();
    let page = format!(
        "<!doctype html><title>gif grid</title><body>{tiles}<script>\
         let gen = 0; setInterval(() => {{ gen++; \
           for (const v of document.querySelectorAll('video')) {{ \
             const n = v.cloneNode(); n.src = v.src.replace(/(\\?.*)?$/, '?g=' + gen); \
             v.replaceWith(n); }} }}, 3000); \
         setInterval(() => {{ const p = [...document.querySelectorAll('video')] \
             .filter(v => !v.paused && v.readyState > 2).length; \
           document.title = `gif grid gen=${{gen}} playing=${{p}}`; }}, 500)</script></body>"
    );
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind local http server");
    let url = format!("http://{}/gifs.html", listener.local_addr().unwrap());
    thread::spawn(move || {
        for conn in listener.incoming() {
            let Ok(mut stream) = conn else { break };
            let page = page.clone();
            thread::spawn(move || {
                let mut buf = [0u8; 4096];
                let n = stream.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]);
                let target = req.split_whitespace().nth(1).unwrap_or("/");
                let path = target.split('?').next().unwrap_or(target);
                let (ctype, body): (&str, &[u8]) = if path.ends_with(".mp4") {
                    ("video/mp4", mp4)
                } else {
                    ("text/html", page.as_bytes())
                };
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(head.as_bytes());
                let _ = stream.write_all(body);
            });
        }
    });
    url
}

/// Serves one HTML page at `/page.html` from a local HTTP server.
fn serve_page(page: String) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind local http server");
    let url = format!("http://{}/page.html", listener.local_addr().unwrap());
    thread::spawn(move || {
        for conn in listener.incoming() {
            let Ok(mut stream) = conn else { break };
            let mut buf = [0u8; 4096];
            let _ = stream.read(&mut buf);
            let head = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\
                 Content-Length: {}\r\nConnection: close\r\n\r\n",
                page.len()
            );
            let _ = stream.write_all(head.as_bytes());
            let _ = stream.write_all(page.as_bytes());
        }
    });
    url
}

/// Local HTTP server for a WhatsApp-style blob player: `/blob.html` fetches
/// `/status.mp4`, plays it from a `blob:` URL in a `<video>` created and
/// inserted the way React does, seeks to 1 s and back to 0 (WhatsApp's
/// thumbnail pass), then plays. Progress goes to the title:
/// `blob preload=<attr> state=<meta|seek|playing|ended|error N>`.
fn serve_blob_player(mp4: Vec<u8>) -> String {
    let page = "<!doctype html><title>blob start</title><body><script>\
        let pl = '?'; const show = (st) => document.title = `blob preload=${pl} state=${st}`;\
        const v = document.createElement('video'); let seeks = 0;\
        v.addEventListener('loadstart', () => { pl = v.getAttribute('preload'); });\
        v.muted = true; v.playsInline = true; v.preload = 'auto';\
        v.addEventListener('loadedmetadata', () => { show('meta'); v.currentTime = 1; });\
        const wa = location.search.includes('wa');\
        v.addEventListener('seeked', () => { seeks++; if (wa) { show('waiting rs=' + v.readyState); return; } if (seeks === 1) { show('seek'); v.currentTime = 0; } else { show('playing'); v.play(); } });\
        v.addEventListener('canplaythrough', () => { if (wa && v.paused && !v.ended) { show('playing'); v.play(); } });\
        let maxrs = 0, cpt = 0; v.addEventListener('canplaythrough', () => cpt++);\
        setInterval(() => { maxrs = Math.max(maxrs, v.readyState); }, 50);\
        v.addEventListener('ended', () => show(`ended maxrs=${maxrs} cpt=${cpt}`));\
        v.addEventListener('error', () => show('error ' + (v.error && v.error.code)));\
        fetch('/status.mp4').then(r => r.blob()).then(b => { v.src = URL.createObjectURL(b); document.body.appendChild(v); });\
        </script></body>".to_string();
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind local http server");
    let url = format!("http://{}/blob.html", listener.local_addr().unwrap());
    let mp4: &'static [u8] = Box::leak(mp4.into_boxed_slice());
    thread::spawn(move || {
        for conn in listener.incoming() {
            let Ok(mut stream) = conn else { break };
            let page = page.clone();
            thread::spawn(move || {
                let mut buf = [0u8; 4096];
                let n = stream.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]);
                let path = req.split_whitespace().nth(1).unwrap_or("/");
                let (ctype, body): (&str, &[u8]) = if path.ends_with(".mp4") {
                    ("video/mp4", mp4)
                } else {
                    ("text/html", page.as_bytes())
                };
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\n\
                     Content-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(head.as_bytes());
                let _ = stream.write_all(body);
            });
        }
    });
    url
}

fn assert_alive(h: &mut Harness, what: &str) {
    h.session.assert_alive(what);
}

#[test]
fn full_scenario() {
    let mut h = Harness::launch("scenario");

    // ── P0: launch ──────────────────────────────────────────────
    assert_alive(&mut h, "app after warmup");
    let uri = h.state("uri");
    assert!(
        uri.contains("web.whatsapp.com"),
        "expected a web.whatsapp.com URI, got '{uri}'"
    );
    assert!(!h.state("title").is_empty(), "page should have a title");

    // UA must be the Chrome-shaped one (or a config override) — the WebKitGTK
    // default trips WhatsApp's browser-version wall.
    let ua = h.state("ua");
    assert!(
        ua.contains("Chrome/"),
        "expected Chrome-shaped UA, got '{ua}'"
    );

    // The harness launches with GNOME's 1024 fd soft limit; the app must
    // raise it for its web process (GIF crash, see gif_panel_survives).
    let fd_limit = h.state("web_fd_limit").parse::<i64>().unwrap_or(-1);
    assert!(fd_limit >= 8 * 1024, "web process fd soft limit should be raised, got {fd_limit}");

    // WebKit's stock 3 GB budget puts a 1-2 GB WhatsApp process into
    // perpetual memory-pressure relief (JIT deleted + GC every 30 s); the
    // app must size the budget to the machine (7 GB, or 15 GB above 16 GB).
    let mem_limit = h.state("mem_limit_mb").parse::<i64>().unwrap_or(-1);
    assert!(mem_limit >= 4 * 1024, "web process memory budget should be raised, got {mem_limit} MB");

    // ── P1: downloads dir visibility ────────────────────────────
    let dl_dir = h.state("dl_dir");
    assert!(!dl_dir.is_empty(), "download dir should resolve");

    // ── P2b: download indicator + duplicate guard ───────────────
    // A held-back attachment keeps the download in flight long enough to
    // see it counted; a second navigation to the same URL is what a repeat
    // click produces and must not start a second copy.
    let (url, hits) = serve_attachment("narkina-download.bin", vec![0u8; 256 * 1024], Duration::from_secs(8));
    h.send_cmd(&["navigate", &url]);
    h.session.sleep(Duration::from_millis(1500));
    assert_eq!(h.state("dl_active"), "1", "download should be in flight (server hits: {}); app stderr:\n{}", hits.load(Ordering::SeqCst), h.app_log());
    h.send_cmd(&["navigate", &url]);
    h.session.sleep(Duration::from_millis(1500));
    assert_eq!(h.state("dl_active"), "1", "repeat click must not start a second download (server hits: {}); app stderr:\n{}", hits.load(Ordering::SeqCst), h.app_log());
    assert_eq!(h.state("dl_dupes"), "1", "repeat click should be counted as a duplicate");
    let deadline = Instant::now() + Duration::from_secs(30);
    while h.state("dl_active") != "0" {
        assert!(Instant::now() < deadline, "download never finished");
        h.session.sleep(Duration::from_millis(500));
    }
    let files = h.state("dl_files");
    assert!(files.contains("narkina-download.bin"), "file should land in dl_dir, got '{files}'");
    assert!(!files.contains("narkina-download (2).bin"), "duplicate must not be saved, got '{files}'");
    assert_alive(&mut h, "app after downloads");

    // ── P2c: CacheStorage cap ───────────────────────────────────
    // Cap lowered to 1 KB via the env override; a 4 KB seed file must trip
    // the size check and invoke the DOM-cache clear (counted in the state).
    // Guards the PyGObject clear() call — a flags-in-a-list TypeError
    // shipped once because nothing exercised the over-cap branch.
    h.send_cmd(&["seed-cache"]);
    h.session.sleep(Duration::from_millis(300));
    h.send_cmd(&["check-cache"]);
    h.session.sleep(Duration::from_millis(1500));
    let clears = h.state("cache_clears");
    assert!(
        clears.parse::<i32>().unwrap_or(0) >= 1,
        "cache cap should have triggered a DOM-cache clear, got '{clears}'; app stderr:\n{}",
        h.app_log()
    );

    // ── P2: zoom ────────────────────────────────────────────────
    let zoom_before = h.state("zoom");
    h.session.key_combo(&[Modifier::Ctrl], "equal");
    h.session.sleep(Duration::from_millis(400));
    let zoom_after = h.state("zoom");
    assert_ne!(zoom_before, zoom_after, "Ctrl+= should change zoom");

    h.session.key_combo(&[Modifier::Ctrl], "0");
    h.session.sleep(Duration::from_millis(400));
    assert_eq!(h.state("zoom"), "1.0", "Ctrl+0 should reset zoom");

    // ── P3: JS eval + survival ──────────────────────────────────
    h.send_cmd(&["js", "document.title = document.title"]);
    assert_alive(&mut h, "app after JS eval");

    // ── P4: paste path survival (empty clipboard → failure branch) ──
    h.send_cmd(&["paste"]);
    assert_alive(&mut h, "app after paste with empty clipboard");

    // ── P5: window.open popup (related-view path) ───────────────
    h.send_cmd(&["js", "window.open('https://web.whatsapp.com')"]);
    h.session.sleep(Duration::from_millis(1500));
    assert_alive(&mut h, "app after window.open popup");
}

/// GIF crash (2026-10-13): every playing GIF is a VA-API-decoded video
/// pinning dmabufs plus render-node and GStreamer fds, and a removed
/// `<video>` keeps them until JS GC collects it — a re-rendered 48-GIF panel
/// leaks ~140 fds. The web process inherited GNOME's 1024 soft limit and
/// aborted on EMFILE ("Creating pipes for GWakeup: Too many open files").
/// The harness pins that 1024 launch limit; this re-renders a GIF panel
/// until it holds well over 1024 fds and asserts the web process survives
/// because the app raised the limit. The same churn also deadlocks WebKit's
/// media stack now and then (stock GNOME Web too); the app's hang watchdog
/// kills and reloads, so a run may log recovered hangs but no crashes.
#[test]
fn gif_panel_survives() {
    let mut h = Harness::launch("gifs");
    let url = serve_gif_grid(96);
    h.send_cmd(&["fd-watch"]);

    // Read the app's timer-driven fd watch, not F12: key events round-trip
    // through the web process, which a GIF grid keeps busy.
    let watch_file = h.test_dir.join("whatsapp-test-fdwatch.txt");
    let watch = || -> Vec<(String, String)> {
        fs::read_to_string(&watch_file).unwrap_or_default().lines()
            .filter_map(|l| l.split_once('=').map(|(k, v)| (k.into(), v.into())))
            .collect()
    };
    let get = |w: &[(String, String)], k: &str| {
        w.iter().find(|(key, _)| key == k).map(|(_, v)| v.clone()).unwrap_or_default()
    };
    let num = |w: &[(String, String)], k: &str| get(w, k).parse::<i64>().unwrap_or(-1);
    // `gif grid gen=N playing=M` → value of `key`
    let title_num = |w: &[(String, String)], key: &str| {
        get(w, "title").split_whitespace()
            .find_map(|kv| kv.strip_prefix(key)?.strip_prefix('=')?.parse::<i64>().ok())
            .unwrap_or(-1)
    };

    // A key press can be lost while WhatsApp's page is still booting —
    // resend until the grid is up.
    for attempt in 0.. {
        assert!(attempt < 5, "GIF grid page never loaded; app stderr:\n{}", h.app_log());
        h.send_cmd(&["navigate", &url]);
        h.session.sleep(Duration::from_secs(2));
        if get(&watch(), "title").starts_with("gif grid") {
            break;
        }
    }

    // Churn until the web process holds well over 1024 fds. The key press
    // is a liveness poke: WebKit pings the web process with input events,
    // which is how the app notices a GStreamer deadlock (the churn hits one
    // in some runs) and recovers by killing and reloading.
    // In the cage only the first generation reliably reports `playing`
    // (later clones stay below HAVE_FUTURE_DATA there — no accelerated
    // compositing, frames are not consumed in real time), so sample every
    // second at first to catch generation 0 with all tiles up.
    let mut max_playing = 0;
    let start = Instant::now();
    let deadline = start + Duration::from_secs(120);
    while Instant::now() < deadline {
        h.session.press_key("F12");
        h.session.sleep(Duration::from_secs(if start.elapsed() < Duration::from_secs(12) { 1 } else { 2 }));
        let w = watch();
        max_playing = max_playing.max(title_num(&w, "playing"));
        eprintln!(
            "gif panel: web_fds={} gen={} playing={} crashes={} hangs={}",
            num(&w, "web_fds"), title_num(&w, "gen"), title_num(&w, "playing"),
            num(&w, "web_crashes"), num(&w, "web_hangs")
        );
        // Stop once the fd target is reached *and* every tile has played at
        // least once (without hang resets the fd target arrives first).
        if num(&w, "web_crashes") > 0 || (num(&w, "web_fd_peak") > 1200 && max_playing >= 96) {
            break;
        }
    }
    let w = watch();
    let (peak, limit) = (num(&w, "web_fd_peak"), num(&w, "web_fd_limit"));
    eprintln!(
        "gif panel: web process peaked at {peak} fds, limit {limit}, {} hang(s) recovered",
        num(&w, "web_hangs")
    );

    assert_alive(&mut h, "app after re-rendering a GIF panel");
    assert_eq!(
        num(&w, "web_crashes"), 0,
        "web process died playing GIFs (peaked at {peak} fds, limit {limit}); app stderr:\n{}",
        h.app_log()
    );
    assert!(get(&w, "title").starts_with("gif grid"), "GIF page should still be loaded");
    assert!(max_playing >= 90, "the first GIF generation should have played ({max_playing}/96 tiles seen playing)");
    assert!(
        peak > 1024,
        "GIF churn should push the web process past GNOME's 1024-fd launch limit, \
         peaked at {peak}; app stderr:\n{}",
        h.app_log()
    );
    assert!(
        limit >= 8 * 1024 && peak < limit / 2,
        "web process must have fd headroom for GIFs: peaked at {peak}, limit {limit}"
    );
}

/// Corrupted WhatsApp videos (2026-10-14): WebKitGTK 2.52 plays a `blob:`
/// URL with preload=auto through a 2 MB queue2 ring buffer that serves stale
/// bytes once qtdemux reads out of order. With a status-sized MP4 (> 2 MB,
/// interleaved H.264 + AAC) and WhatsApp's seek 1 s -> 0, GStreamer logs
/// h264parse "skipping leftover AVC data" and libav AAC errors, and the
/// picture smears. The app's user script forces preload=metadata on media
/// elements, which skips the ring buffer. GST_DEBUG=2 puts GStreamer's
/// warnings in the app's stderr so the test can count them.
/// Plays `mp4` as a blob: URL through the app (fetch → createObjectURL, the
/// 1 s → 0 thumbnail seek WhatsApp makes, then play) and returns the page's
/// final title plus the app log. WHATSAPP_E2E_GST_DEBUG raises the GStreamer
/// log level (default "2"); WHATSAPP_E2E_LOG_COPY keeps the app log at that
/// path for offline analysis.
/// The patched playback plugin from gst-patches/, if installed.
fn installed_plugin() -> Option<std::path::PathBuf> {
    let data_home = std::env::var("XDG_DATA_HOME")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|_| std::path::PathBuf::from(std::env::var("HOME").unwrap()).join(".local/share"));
    let plugin = data_home.join("webkit-gst-plugins/libgstplayback.so");
    plugin.exists().then_some(plugin)
}

fn play_blob(name: &str, mp4: Vec<u8>, wa_start: bool, extra_debug: &str, extra_env: &[(&str, &str)]) -> (String, String) {
    let mut gst_debug = std::env::var("WHATSAPP_E2E_GST_DEBUG").unwrap_or_else(|_| "2".to_string());
    if !extra_debug.is_empty() {
        gst_debug = format!("{gst_debug},{extra_debug}");
    }
    let mut env = vec![("GST_DEBUG", gst_debug.as_str()), ("GST_DEBUG_NO_COLOR", "1")];
    // Same GStreamer plugin set as the live app: the harness isolates HOME,
    // so the app would not find the locally installed patched plugin itself.
    let plugin_dir = installed_plugin().map(|p| p.parent().unwrap().to_str().unwrap().to_string());
    if let Some(dir) = plugin_dir.as_deref() {
        env.push(("WHATSAPP_GST_PLUGIN_DIR", dir));
    }
    env.extend_from_slice(extra_env);
    let mut h = Harness::launch_with_env(name, &env);
    let mut url = serve_blob_player(mp4);
    // Start playback the way WhatsApp's status viewer does: seek to 1 s,
    // play() only on canplaythrough (WHATSAPP_E2E_WA_START=1 forces it).
    if wa_start || std::env::var("WHATSAPP_E2E_WA_START").as_deref() == Ok("1") {
        url.push_str("?wa");
    }
    h.send_cmd(&["fd-watch"]);
    let watch_file = h.test_dir.join("whatsapp-test-fdwatch.txt");
    let title = || -> String {
        fs::read_to_string(&watch_file).unwrap_or_default().lines()
            .find_map(|l| l.strip_prefix("title=").map(String::from))
            .unwrap_or_default()
    };

    // A key press can be lost while WhatsApp's page is still booting.
    for attempt in 0.. {
        assert!(attempt < 5, "blob page never loaded; app stderr:\n{}", h.app_log());
        h.send_cmd(&["navigate", &url]);
        h.session.sleep(Duration::from_secs(2));
        if title().starts_with("blob ") {
            break;
        }
    }
    let deadline = Instant::now() + Duration::from_secs(40);
    while Instant::now() < deadline && !title().contains("state=ended") && !title().contains("state=error") {
        h.session.sleep(Duration::from_secs(1));
    }

    let t = title();
    let log = h.app_log();
    if let Ok(copy) = std::env::var("WHATSAPP_E2E_LOG_COPY") {
        fs::write(&copy, &log).unwrap_or_else(|e| panic!("cannot write {copy}: {e}"));
    }
    assert_alive(&mut h, "app after blob video playback");
    (t, log)
}

#[test]
fn blob_video_plays_clean() {
    // WHATSAPP_E2E_BLOB_FILE replays a file captured live (debug-live.sh --capture)
    // instead of the generated clip, to reproduce a live failure headlessly.
    let mp4 = if let Ok(path) = std::env::var("WHATSAPP_E2E_BLOB_FILE") {
        fs::read(&path).unwrap_or_else(|e| panic!("cannot read {path}: {e}"))
    } else {
        // Generated, not committed: it must be larger than the 2 MB ring buffer.
        let mp4_path = std::env::temp_dir().join(format!("whatsapp-e2e-status-{}.mp4", std::process::id()));
        let ok = std::process::Command::new("ffmpeg")
            .args(["-loglevel", "error", "-y",
                   "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30",
                   "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
                   "-t", "6", "-c:v", "libx264", "-profile:v", "baseline", "-pix_fmt", "yuv420p",
                   "-c:a", "aac", "-ac", "2"])
            .arg(&mp4_path)
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        assert!(ok, "ffmpeg (with libx264) is required to generate the test video");
        let mp4 = fs::read(&mp4_path).unwrap();
        let _ = fs::remove_file(&mp4_path);
        assert!(mp4.len() > 2 * 1024 * 1024, "test video must exceed the 2 MB ring buffer, got {}", mp4.len());
        mp4
    };

    let (t, log) = play_blob("blob", mp4, false, "", &[]);
    let leftover = log.matches("skipping leftover AVC data").count();
    let aac = log.lines().filter(|l| l.contains("libav") && l.contains("ERROR")).count();
    eprintln!("blob video: title '{t}', {leftover} h264parse leftovers, {aac} libav AAC errors");
    assert!(t.contains("preload=metadata"), "user script should force preload=metadata, title '{t}'");
    assert!(t.contains("state=ended"), "blob video should play to the end, title '{t}'");
    assert_eq!(leftover + aac, 0,
        "blob playback must not misread bytes ({leftover} h264parse leftovers, {aac} AAC errors)");
}

/// A video whose first mdat chunk is a full second of video before any audio
/// (fixtures/interleaved-av.mp4: mp4mux faststart interleave-time=1s;
/// WhatsApp's encoder writes 0.33 s chunks, video first). With preload=metadata
/// WebKit gives blob: playback no queue between urisourcebin's parsebin and
/// decodebin3, and decodebin3 creates a stream's multiqueue slot only on that
/// stream's first buffer: the video queue fills at 250 ms, the demuxer blocks,
/// the audio chunk is never read and the pipeline never prerolls (GStreamer
/// 1.28.2, 2026-11-11; gst-patches/repro-interleave-deadlock.py shows it
/// without WebKit). gst-patches/ carries the decodebin3 fix and this is its
/// acceptance test: skipped while the patched plugin is not installed.
#[test]
fn blob_video_coarse_interleave_plays() {
    let Some(plugin) = installed_plugin() else {
        eprintln!("SKIPPED: patched libgstplayback.so not installed (gst-patches/README.md)");
        return;
    };
    // play_blob passes the plugin directory (the harness isolates HOME);
    // prove from the log that the web process loaded that file.
    let mp4 = include_bytes!("../fixtures/interleaved-av.mp4").to_vec();
    let (t, log) = play_blob("interleave", mp4, true, "GST_PLUGIN_LOADING:4", &[]);
    eprintln!("coarse-interleave blob video: title '{t}'");
    let loaded = format!("plugin \"{}\" loaded", plugin.display());
    assert!(log.contains(&loaded), "the web process should load the patched plugin ({loaded})");
    assert!(t.contains("state=ended"), "coarse-interleaved blob video should play to the end, title '{t}'");
}

/// The site's own call settings pick microphone, camera and speaker from
/// enumerateDevices(). WebKitGTK hides speakers unless ExposeSpeakers is on,
/// and reveals real devices only after the page has used the microphone
/// (spec behaviour). WebKit's mock capture devices stand in for hardware,
/// which the jail lacks: before getUserMedia the page sees placeholders,
/// after it the full list including at least one speaker.
#[test]
fn media_devices_exposed_for_call_settings() {
    let page = "<!doctype html><title>devices start</title><body><script>\
        const count = (ds, k) => ds.filter(d => d.kind === k).length;\
        const fmt = (ds) => `in=${count(ds,'audioinput')} out=${count(ds,'audiooutput')} cam=${count(ds,'videoinput')} labels=${ds.some(d => d.label) ? 1 : 0}`;\
        (async () => { try {\
          const before = fmt(await navigator.mediaDevices.enumerateDevices());\
          const s = await navigator.mediaDevices.getUserMedia({audio: true});\
          s.getTracks().forEach(t => t.stop());\
          const after = fmt(await navigator.mediaDevices.enumerateDevices());\
          document.title = `devices before[${before}] after[${after}] sinkid=${'setSinkId' in HTMLMediaElement.prototype}`;\
        } catch (e) { document.title = 'devices error ' + e; } })();\
        </script></body>".to_string();
    let mut h = Harness::launch_with_env("devices", &[("WHATSAPP_MOCK_CAPTURE", "1")]);
    let url = serve_page(page);
    h.send_cmd(&["navigate", &url]);
    let deadline = Instant::now() + Duration::from_secs(30);
    let mut title = String::new();
    while Instant::now() < deadline {
        title = h.state("title");
        if title.starts_with("devices before") || title.starts_with("devices error") {
            break;
        }
        h.session.sleep(Duration::from_millis(500));
    }
    eprintln!("media devices: {title}");
    assert!(title.contains("sinkid=true"), "setSinkId must exist, title '{title}'");
    let after = title.split("after[").nth(1).unwrap_or("");
    assert!(!after.contains("out=0") && after.contains("out="),
            "speakers should be listed once the microphone was used, title '{title}'");
    assert!(after.contains("labels=1"), "devices should carry names after mic access, title '{title}'");
}
