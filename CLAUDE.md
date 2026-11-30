# WhatsApp Web — Native GTK4/WebKitGTK GNOME Wrapper

> Guardrails: [umami.md](https://github.com/goodcol-dennis/umami/blob/main/umami.md) — Tier 1 (Foundation)
>
> Shared techniques live in the [WebKitGTK SPA Wrapper Playbook](../webkit-wrapper-playbook.md)
> — consult it before changing navigation policy, notifications, downloads, or
> the paste bridge. slack.py is the family reference implementation.

## Versions & Environment

| Component | Version |
|-----------|---------|
| OS | Ubuntu 26.04 |
| Desktop | GNOME (Wayland) |
| Python | 3 (system) |
| GTK | 4.0 (`gi.require_version("Gtk", "4.0")`) |
| libadwaita | 1 (`gi.require_version("Adw", "1")`) |
| WebKitGTK | 6.0 / 2.52.6 (`gi.require_version("WebKit", "6.0")`; upstream stable is 2.54.1, not in Ubuntu 26.04) |
| GPU | Intel Arc — Arrow Lake-P (old box) / Meteor Lake-P + NVIDIA RTX 500 Ada hybrid (`salento`, since 2026-08) — both on `i915` |

System packages required: `gir1.2-webkit-6.0`, GTK4, libadwaita, Python 3,
`intel-media-va-driver-non-free` (VA-API hardware video decode on Intel Arc —
without it WebKit software-decodes all video; installed system-wide).

Current box (`salento`, 2026-08): Core Ultra 7 155H, Meteor Lake-P Arc iGPU
(`8086:7d55`, boot-VGA, `i915`) + NVIDIA RTX 500 Ada (`10de:28ba`, driver
595 open), eDP-1 3840×2400 @2×, DP-1 4K @1.25×, GNOME 50.1, GTK 4.22, Mesa
26.0.8. The playbook's §4 GPU notes were written against the single-GPU
Arrow Lake-P box unless they say otherwise.

## Common Commands

```bash
./whatsapp.py          # Run the app
./whatsapp.py --dev    # Run with WebKit inspector + [paste] logging to stdout
./whatsapp.py --test   # Test mode: F11/F12 hooks, separate profile + app id
./install.sh           # Kill running instance, install icon + desktop entry, relaunch
./debug-live.sh        # Live diagnostic launch: --dev + GStreamer/WebKit media logs → /tmp/wa-dev.log
                       #   --restart (stop the running one) --trace (gdb armed for the
                       #   next crash) --capture (copy every blob video to /tmp/wa-media-*)
                       #   WA_GST_DEBUG=... overrides the GST_DEBUG set
./gst-patches/build-playback-plugin.sh   # Build + install the patched decodebin3 (user-space)
cd tests/narkina-e2e && cargo test   # Headless E2E through narkina
```

**Agents:** don't test on the user's live session, and never run `./install.sh`
there. The one exception is live diagnostics via `./debug-live.sh` (Critical
Rule 8). Test through the e2e crate above, or drive
[narkina](../narkina/) directly: `Session::builder(".../whatsapp.py").arg("--test")`,
`.env("WHATSAPP_TEST_DIR", ...)`, `.stderr_to_file()`; then F11 executes a
command file, F12 dumps `key=value` state. `cage`, `wtype`, `wlrctl` are
installed.

## Project Structure

```
whatsapp/
├── CLAUDE.md                  # This file — project instructions
├── whatsapp.py                # Single-file app (all logic here)
├── whatsapp.svg               # App icon (green rounded square, white chat bubble)
├── com.local.WhatsApp.desktop # GNOME desktop entry (name MUST match app id)
├── install.sh                 # Installs icon + .desktop, restarts the app
├── debug-live.sh              # Live diagnostic launch (rule 8 exception), logs to /tmp/wa-dev.log
├── gst-patches/               # decodebin3 fix (patch, standalone repro, user-space build script, README)
├── tests/narkina-e2e/         # Headless E2E (Rust, drives the app via narkina)
│   ├── fixtures/gif.mp4       # 64×48 H.264 clip — a WhatsApp "GIF" for the GIF test
│   └── fixtures/interleaved-av.mp4  # 2 s H.264+AAC, 1 s chunk interleave — the decodebin3 deadlock
├── BADGE_HOWTO.md             # Historical design note (badge is implemented)
├── LINKS_HOWTO.md             # Historical design note (links are implemented)
└── .gitignore
```

Untracked and intentionally ignored: `.claude/`, `.vscode/`, `.mcp.json`,
`SWEEP_NOTES.md` (local working notes), `tests/narkina-e2e/target/`.

## Architecture

- Python 3 + GTK4 + libadwaita + WebKitGTK 6.0 (no Electron)
- Single-file app: `whatsapp.py` (family convention — slack.py is ~1000 lines
  single-file too; rule 2's 400-line clause permits splitting but parity wins)
- `Adw.ApplicationWindow` with `Adw.ToolbarView` + `Adw.HeaderBar`
- WebKitGTK `NetworkSession.new(data_directory=..., cache_directory=...)`,
  SQLite cookie jar, cookie policy `ALWAYS`, ITP disabled
- Target URL: `https://web.whatsapp.com`
- App ID: `com.local.WhatsApp` (`com.local.WhatsApp.Test` in `--test` mode)
- Data directory: `~/.local/share/whatsapp-web/` (`whatsapp-web-test/` in test mode)
- Config: `~/.local/share/whatsapp-web/config.json` — `zoom` (persisted by the
  zoom shortcuts), `user_agent` (manual override for a stale UA),
  `enable_service_workers` (re-enable SW to re-test WebKit bug 239925) and
  `memory_limit_mb` (web-process memory budget; 0 = WebKit's 3 GB default)
- User agent: Chrome 151 shape (`USER_AGENT_DEFAULT`) — **required**; WhatsApp
  serves an "update your browser" wall to UAs it considers stale. Bump every
  few months or override via config.json.

## Critical Rules

1. **No Electron** — GTK4/WebKitGTK only. No extra menus or chrome beyond the GNOME header bar.
2. **Single-file app** — All logic lives in `whatsapp.py`. Splitting is permitted past 400 lines but the family convention is single-file; keep parity with slack.py.
3. **Persistent login** — Cookies + IndexedDB in `~/.local/share/whatsapp-web/`. QR scan must survive restarts. Cookie policy `ALWAYS`, ITP off.
4. **External links in browser** — but only deliberate user clicks leave the app (gesture-gated policy, playbook §1). Redirects/form-submissions/JS navigations stay in-app. Dot-boundary domain matching only.
5. **No unconditional debug logging** — `console.log`, `print()`, `set_enable_developer_extras()` and console-to-stdout are permitted only behind `DEV_LOGGING` (`--dev`/`--test`). Nothing may log on a default launch.
6. **Never monkey-patch browser APIs** — Overriding `Notification`, `AudioContext`, `Audio`, `URL.createObjectURL`, or similar in user scripts breaks WhatsApp's functionality. Native WebKit APIs exist for every case (e.g. `initialize_notification_permissions`). The paste bridge's *transient* input-click interception (restored on every exit path) is the one sanctioned exception.
7. **Scope discipline** — Only modify files inside this project directory. Never modify files in sibling/adjacent projects without explicit user approval.
8. **Headless testing — live launches only for diagnostics** — Any run of the app for *testing* goes through [narkina](../narkina/) (the `tests/narkina-e2e` crate is the ready-made path). Do **not** run `./install.sh` on the user's real compositor (it relaunches the app by design), and subagents never launch on the live session: state that explicitly in their prompts. **Exception:** bugs that only reproduce in the logged-in real profile (media, status, GIFs) get diagnosed live. Launch with `./debug-live.sh` (`--restart` if an instance is running; never two at once), which runs `--dev` + `GST_DEBUG=2` + `WEBKIT_DEBUG=Media,MediaSource` into `/tmp/wa-dev.log`. Do this yourself when needed; don't hand the user the command. Auto mode permits it via `.claude/settings.local.json` and the `autoMode.allow` rule in `~/.claude/settings.json`.
9. **App id ↔ desktop filename coupling** — The desktop entry must be named `com.local.WhatsApp.desktop` or GNOME Shell rejects every `Gio.Notification` (verified hard failure, playbook §2). The badge's `application://com.local.WhatsApp.desktop` string and install.sh must change together with it.

## Change Propagation Map

| Change type | Files touched (in order) |
|-------------|--------------------------|
| App behavior / features | `whatsapp.py` → `tests/narkina-e2e` (extend if testable) → `CLAUDE.md` Implementation Notes (always, if the mechanism changed) → playbook (if family-wide) |
| Icon change | `whatsapp.svg` → `./install.sh` (re-install) |
| Desktop entry metadata | `com.local.WhatsApp.desktop` → `./install.sh` (re-install) — never rename without Rule 9 |
| New system dependency | Verify installed → `CLAUDE.md` versions table |

## Implementation Notes

### Clipboard File Paste (implemented)
WebKitGTK does NOT expose clipboard images to the web Clipboard API. The bridge:
1. JS intercepts `paste` events (capture phase); intercepts only when every
   non-empty line of the clipboard text looks like a file path (no extension
   whitelist — Python validates with `isfile()`). Stashes the text so a failed
   round-trip can restore it via `execCommand('insertText')`.
2. Python reads the GTK clipboard — `image/*` textures first; `text/uri-list`
   via `read_async` (the GNOME portal **silently blocks** `read_text_async`
   for file clipboards); `text/plain` last.
3. Python base64-encodes (50 MB cap → notification), maps extension →
   MIME (`MIME_TYPES`), calls `window._injectClipboardFile(b64, mime, name)` —
   mime/filename pass through `json.dumps` (script-injection guard).
4. JS builds a `File` and injects, in order (each gated on the page consuming
   the event): **synthetic paste** with constructor-init clipboardData
   (`new ClipboardEvent('paste', {clipboardData: dt})` — the Karere recipe,
   verified on this WebKitGTK by telegram.py; re-entry into our own capture
   listener is safe via the `files.length > 0` early-return) → **synthetic
   drop** on `#main`, only when a chat is open (a bare document-level
   `preventDefault` would false-positive) → file-input fill.
5. Input fallback: the photo/video `<input type="file">` (`accept` contains
   `video`; the sticker input is image-only and must not be targeted) via
   `DataTransfer` + synthetic `change`. When WhatsApp hasn't created the input
   yet, `primeAndInject()` clicks through the attach menu invisibly (observer
   hides menu nodes, then restores their previous inline styles) and undoes
   WhatsApp's navigation with `history.back()`.
6. *Assigning* `event.clipboardData` / `dataTransfer.files` post-construction
   is read-only in WebKit — only the constructor-init dict works.
7. A 10 s JS watchdog resets the `_waitingForNative` latch if the native side
   never answers, so one lost round-trip can't wedge every future paste.

### Sticker Input (future feature)
WhatsApp has a dedicated sticker file input accepting only `image/*` without
`video/*`. `findFileInput()` in the bridge deliberately skips it — a sticker
feature would need its own selector for the image-only input.

### Notifications (implemented)
1. Native permission: `initialize-notification-permissions` signal →
   `initialize_notification_permissions([web.whatsapp.com origin], [])`. No JS
   shim (rule 6). `permission-request` auto-grant kept as belt-and-braces.
2. `query-permission-state` → GRANTED for `"notifications"` so
   `navigator.permissions.query` agrees with `Notification.permission`.
3. `show-notification` → `Gio.Notification` with
   `set_default_action_and_target("app.notification-clicked", id)`; the action
   calls the stored `WebKitNotification.clicked()` (WhatsApp's own onclick
   jumps to the chat) and presents the window. `closed` signal → withdraw.
   Stable per-chat tags make updates replace instead of stack; map bounded at 100.
4. **Never** `set_default_action("app.activate")` — the action doesn't exist.

### Downloads (implemented)
1. `download-started` on **NetworkSession** (not WebContext).
2. RESPONSE policy: `decision.download()` when main-frame main-resource and
   (unsupported MIME or `Content-Disposition: attachment`) — cross-origin
   `<a download>` is ignored by WebCore so attachments arrive as navigations.
3. `decide-destination`: XDG download dir (**None fallback** → `~/Downloads`),
   `makedirs`, dedupe to `name (2).ext`; `set_destination` takes a plain path,
   not `file://`.
4. `finished` fires after `failed` too — the failed handler marks the download
   to prevent double notification.
5. **In-window indicator + duplicate guard** (playbook §3 #33, ported from
   slack 2026-08-26): WebView inside an `Adw.ToastOverlay`; a persistent
   toast lists in-flight downloads with progress bars and cancel buttons,
   HIGH-priority toasts announce completion ("Show in Files") / failure /
   cancellation, and a `download-started` for a URL already in flight is
   cancelled instead of saving `name (2).ext`.
6. `--test` mode downloads under `$WHATSAPP_TEST_DIR/downloads`; state dump
   exposes `dl_active` / `dl_dupes`, exercised by the e2e's local HTTP server.

### Audio / Calls (implemented)
1. `WebKit.WebsitePolicies(autoplay=ALLOW)` **passed to the WebView constructor**
2. `enable_webaudio`, `enable_encrypted_media`, `enable_mediasource`, `enable_media_stream`
3. `enable_webrtc` — RTCPeerConnection is off by default; calls need it
4. Non-navigation policy decisions → `decision.use()`; `blob:`/`data:` allowed
5. **Device pickers (2026-11-13)**: the site's own call settings choose
   microphone, camera and speaker from `enumerateDevices()`. WebKitGTK 2.52
   implements speaker listing (GStreamer device monitor) and per-element
   routing (`setSinkId`) but hides both unless the `ExposeSpeakers` feature
   is on (with it off `setSinkId` does not even exist). The app enables
   `ExposeSpeakers` + `ExposeSpeakersWithoutMicrophone` and grants
   `DeviceInfoPermissionRequest`. Real device names and speakers appear only
   after the page has used the microphone in that frame (spec behaviour),
   i.e. inside a call; before that every browser shows one unnamed
   placeholder per kind.
   E2E: `media_devices_exposed_for_call_settings` (`--test` +
   `WHATSAPP_MOCK_CAPTURE=1` turns on WebKit's mock capture devices): 0
   speakers before mic access, 4 after; fails with the feature off. Dev-only
   `[devices]` console line in `MEDIA_STATS_JS` shows the live counts.

### Video playback (implemented 2026-10-14)
WhatsApp decrypts media in JS and plays every video and voice note from a
`blob:` URL. Two engine problems fixed, both verified live on `salento`:
1. **Corrupted / stuck videos = blob ring buffer.** WebKitGTK 2.52's
   `MediaPlayerPrivateGStreamer::configureElement` gives a `blob:` source
   with preload=auto a **2 MB queue2 ring buffer** (temp-file backed). Once
   qtdemux reads out of order (interleaved A/V, WhatsApp's thumbnail seek
   1 s → 0), it gets stale bytes. Fingerprint under `GST_DEBUG=2`: h264parse
   `skipping leftover AVC data`, libav AAC `channel element … not
   allocated` / `Reserved bit set`, queue2 `can't be added to temp file`,
   `FormatError`; on screen grey smearing / blocky frames / spinner. Fix:
   `MEDIA_PRELOAD_JS` (user script, START, TOP_FRAME) sets
   `preload="metadata"` on `<video>`/`<audio>` via MutationObserver, which
   skips the ring buffer. It sets an attribute and patches no API (rule 6).
   Limits: detached media elements (possibly WhatsApp's thumbnail
   generator) never reach the observer. Ruled out on the way: service
   workers, FFmpeg vs faad AAC, HTTP cache, blob range serving (byte-exact),
   `MediaDataLoadsAutomatically` (no effect), `WEBKIT_GST_USE_PLAYBIN3=0`
   (ignored in 2.52).
2. **Garbled previews = DMABuf video sink.** VA-API frames arrive as
   external-OES GL textures that can't be mapped, so canvas frame grabs fail
   (`Cannot map External OES textures`, `failed to map video frame plane
   0`). The app sets `WEBKIT_GST_DMABUF_SINK_DISABLED=1` before `import gi`
   (upstream's own default in 2.46.1). `WHATSAPP_DMABUF_VIDEO_SINK=1`
   restores the stock sink.
3. **The `beam` box was a red herring (resolved 2026-11-11).** Every
   WhatsApp status/chat video carries a 24-byte unknown top-level box
   `beam` after `ftyp`; qtdemux's push-mode warning is cosmetic (an unknown
   box is skipped exactly like `free`, verified: renaming it changes
   nothing). The `video-load-timeout` 20 s after load is WhatsApp's own
   watchdog on an element that never reached HAVE_METADATA — see 7 and 8.
4. `vah264dec` "stalling" was the same deadlock as 8 seen from the decoder's
   side. The decoder is now ranked out anyway (`vah264dec:0`, env
   `WHATSAPP_HW_VIDEO_DECODE=1` restores it): with the non-GL sink (7) frames
   are copied to system memory regardless, so VA decoding is a GPU round trip
   for nothing at WhatsApp's sizes, and inside the sandbox the va plugin
   probes the NVIDIA node on every pipeline (`vaInitialize: unknown libva
   error`, harmless).
5. **Pipeline leak = JS GC latency (2026-11-10).** A removed `<video>`
   keeps its whole GStreamer pipeline (≈4 threads, dmabufs, fds, decoder
   memory) until the garbage collector destroys the element; WebKit frees
   nothing on detach. Under headless churn 1,049 of 1,064 pipelines were
   still alive after 12 min (4,400 threads, 3.3 GB). Live, WhatsApp's own
   allocation keeps GC frequent, so growth is slow (11.5 GB scope peak over
   2 days). The memory budget below bounds it: above half the budget the
   web process forces a collection every 30 s.
5b. **Memory budget — WebKit's default throttles this app (2026-11-10).**
   The web process's `MemoryPressureHandler` polls its own footprint every
   30 s against a base limit the GTK port leaves at min(3 GB, RAM): above
   33 % it is *conservative* (caches dropped every poll), above 50 %
   *strict* — every poll then runs `releaseCriticalMemory`: `deleteAllCode`
   (all JIT code gone), `purgeBufferedDataIfPossible` on every paused
   media element, `garbageCollectSoon`, and JSC throttles heap growth
   while `isUnderMemoryPressure()`. WhatsApp Web legitimately sits at
   1–2 GB, so the 18:52 instance was conservative after 35 min and strict
   from 1 h 17 until it died: 307 relief rounds in 2.5 h. **That is the
   slow-down over the day.** Evidence is in the journal, not the log:
   `journalctl _COMM=WebKitWebProcess` under `WEBKIT_DEBUG=MemoryPressure`
   shows `Memory usage policy changed: … -> Strict` and `Memory pressure
   relief: Total: res = …` every 30 s (earlier "the channel logged nothing"
   conclusions looked in stderr). Fix: `WebKit.MemoryPressureSettings` on
   the WebContext with Apple's sizing of the same limit — 15 GB above 16 GB
   RAM, else 7 GB, capped at 90 % of RAM — conservative 0.33, strict 0.5,
   no kill threshold, 30 s poll. `WHATSAPP_MEMORY_LIMIT_MB` or config
   `memory_limit_mb` override; 0 restores WebKit's default. The `--test`
   state dump reports `mem_limit_mb`; `full_scenario` asserts ≥ 4 GB.
6. **Heap-corruption aborts in WebKitWebProcess** (`free(): corrupted
   unsorted chunks`, `corrupted double-linked list`): 10 between 2026-11-01
   and 11-10 after 1–10 h, scope peaks 5–11 GB; the same aborts hit slack.
   Not reproduced headless; no core (apport can't see the sandboxed
   process). Capture: `./debug-live.sh --trace` keeps gdb attached and
   writes `/tmp/wa-gdb.txt` on the next abort. The one abort with log
   context (21:59:45, untraced): the page had just gone hidden, four media
   sessions were suspended, a `downloadbuffer` pipeline (https source, so
   a detached `Audio` — notification sound — not covered by the preload
   script) was torn down on the main thread while a streaming thread was
   reconfiguring (`capsfilter2 … not negotiated`), two `pad … has no probe
   with id 1` warnings, then `free(): corrupted unsorted chunks`. The
   process had also been under strict memory relief (5b) for 110 min.
7. **GL video sink never completes a seek on blob video (2026-11-11, live
   A/B).** With `webkitglvideosink` (glupload → glcolorconvert → appsink in
   WebKit's GL context) every blob `<video>` prerolled, started WhatsApp's
   thumbnail seek to 1 s and never finished it; the GIF-picker previews
   (https, never seeked) played through the same sink. Chat GIFs are
   video-only blobs and were the "GIFs not animating" symptom. Fix:
   `WEBKIT_GST_DISABLE_GL_SINK=1` before `import gi` → WebKit's fallback
   `webkitvideosink` (system-memory frames, WebKit uploads them itself);
   all GIFs animate. `WHATSAPP_GL_VIDEO_SINK=1` restores the GL sink.
   Same family as bugs.webkit.org 260654.
8. **Video+audio blobs never preroll = decodebin3 interleave deadlock
   (GStreamer 1.28.2, 2026-11-11; the actual status-video bug).** Full
   write-up and standalone repro in `gst-patches/README.md`. Short form:
   WebKit gives blob playback `urisourcebin parse-streams=true
   use-buffering=false` (and, with our `preload=metadata`, no queue2), so
   the only queue is decodebin3's multiqueue; decodebin3 creates a
   stream's slot only on that stream's first buffer, and qtdemux pushes
   the STREAM_COLLECTION event per pad right before that pad's first
   buffer. WhatsApp's encoder writes ~0.33 s of video as the first chunk,
   multiqueue's initial window is 250 ms, the video queue fills with no
   sibling queue in existence, the demuxer blocks before the first audio
   chunk, playsink waits for audio. ffmpeg files (per-frame interleave,
   audio first) and `file://` sources (urisourcebin adds its own
   multiqueue) are immune — which is why the generated e2e clip always
   passed and why `preload=auto` (queue2 ring buffer → pull mode) used to
   play these files, with the ring-buffer corruption of item 1 instead.
   Fix: `gst-patches/decodebin3-parsed-siblings.patch` (a GStreamer fix,
   proposed upstream), deployed as a workaround until it ships: a user-space
   build (`gst-patches/build-playback-plugin.sh`) installed to
   `~/.local/share/webkit-gst-plugins/` (shared with slack and telegram,
   2026-11-11), which whatsapp.py prepends
   to `GST_PLUGIN_PATH` (first plugin per basename wins; WebKit's sandbox
   binds the directory) with a private `GST_REGISTRY`.
   `WHATSAPP_SYSTEM_GST_PLUGINS=1` ignores the directory,
   `WHATSAPP_GST_PLUGIN_DIR` points elsewhere. **Status (2026-11-11):
   built, installed, verified** — the 11 distinct captured status videos
   and the fixture time out on the system plugin and preroll in ≈0.2 s on
   the patched one (`repro-interleave-deadlock.py`);
   `blob_video_coarse_interleave_plays` passes through the app and asserts
   the web process loaded the patched file; the live web process maps it.
   **Rebuild after every gst-plugins-base update**: nothing checks the
   installed plugin's `VERSION` file at launch, so a stale copy keeps
   shadowing the system one. Report upstream.
9. **Statuses still spun after the deadlock fix = blob media never reach
   HAVE_ENOUGH_DATA (2026-11-11).** The `[media-ev]` trace (dev-only,
   capture-phase listeners in `MEDIA_STATS_JS`) showed every status element
   get loadedmetadata → canplay → seeked (to 1 s) at readyState 3, then
   `stalled`, and WhatsApp's 20 s timeout: the status viewer calls play()
   only on canplaythrough. WebKitGTK reports HAVE_ENOUGH_DATA for a paused,
   non-looping element only once `m_didDownloadFinish` is set, which comes
   from a BUFFERING message or the fill timer, and for `blob:` URLs it
   disables download buffering (no fill timer) while urisourcebin runs with
   use-buffering=false (no message). Workaround (the real fix belongs in
   WebKit, see `gst-patches/upstream/`):
   `gst-patches/urisourcebin-blob-download-complete.patch` in the same
   plugin: urisourcebin posts one BUFFERING 100 % (download mode) for
   `blob:` URIs after READY→PAUSED, which is literally true for in-memory
   data. Reproduced headlessly with the blob page's WhatsApp-style start
   (`play_blob(…, wa_start=true)`, or `WHATSAPP_E2E_WA_START=1`: seek to
   1 s, play() only on canplaythrough), which `blob_video_coarse_interleave_plays`
   now uses. **Verified live by the user 2026-11-11.** The proper fix is in
   WebKit (treat blob media as downloaded); a JS-side `preload` flip does
   nothing because WebKit ignores preload for blobs.

### Navigation Policy (implemented — playbook §1)
1. RESPONSE → download detection (above) else `use()`.
2. Other non-NAVIGATION_ACTION → `use()`.
3. Allowed domains (`whatsapp.com`, `whatsapp.net`, dot-boundary) → `use()`.
4. `blob:`/`data:`/`about:` → `use()`.
5. http(s) out of scope: only `LINK_CLICKED` + `is_user_gesture()` +
   `not is_redirect()` leaves for the system browser; everything else stays.
6. Non-web schemes (`mailto:`, `tel:`) → `ignore()` + `launch_default_for_uri`
   wrapped in try/except (no handler registered is not a crash).
7. `create` (target=_blank): out-of-scope → browser; in-scope → **related-view
   popup** sharing the web process/session (`window.opener` stays alive).

### Zoom (implemented)
Ctrl+=/− /0 and Ctrl+scroll. Persisted to config.json. Default 1.0, range 0.5–3.0.

### Media/emoji failures of 2026-08-03 — root causes (corrected attribution)
Two symptoms, three theories tried, two were wrong. Final attribution:
1. **Emoji picker gaps = poisoned HTTP disk cache**, not AVIF/UA (falsified by
   UA A/B: gaps under both UAs) and not SW/239925 (falsified: SW-off changed
   nothing). Proof: the exact failing sprite URL fetched 200 + rendered from a
   fresh-profile jailed session. Fix: stop app, move `cache/` +
   `serviceworkers/` aside, relaunch — login (cookies + `storage/`) survives.
   Cache poisoning was likely aggravated by pkill-mid-write (install cycles)
   and the network-process crashes below.
2. **Video "downloads but won't play" + spontaneous logout =
   `WebKitNetworkProcess` segfaults** (kernel journal: `segfault at 10`,
   identical IP in libwebkitgtk 2.52.3, twice — deterministic NULL deref),
   correlating with media fetches. The network process hosts the HTTP cache,
   Cache API, IndexedDB server, and WebSockets — so one crash yields: console
   `Network process crashed` on the WS, `Cache API operation failed: Internal
   error` spam, `Indexed Database server` internal errors, truncated media,
   and the client dumping to the login screen (auth lives in IndexedDB).
   **That cluster is the fingerprint.** No fixed webkit2gtk available yet
   (2.52.3 is still current — re-checked 2026-08-25: `2.52.3-0ubuntu0.26.04.3`
   is an arm64 64K-page fix only); watch for the security update the playbook
   tracks. Session storage on disk survives crashes — restart before
   re-scanning the QR.

3. **Blank/frozen window at launch, all processes idle, netproc holds zero
   sockets and never opens a storage file (2026-08-30) = duplicate-key
   corruption in the `model-storage` IndexedDB** (left by an unclean
   shutdown): boot dies on `ConstraintError: Key already exists in the
   object store … create on Table: chat` — visible only under `--dev`, so
   diagnose with `./whatsapp.py --dev` and read the console *first*.
   Fix **without logout**: stop the app, move the model-storage DB dir
   (`storage/<hash>/<hash>/IndexedDB/<dbdir>`) aside, relaunch — the client
   recreates it and re-syncs chats from the phone. Identify the dir by
   reading `IDBDatabaseInfo` from each `IndexedDB.sqlite3` (sqlite,
   `?immutable=1`); auth lives in `signal-storage`, which stays. Trap:
   `pkill -f whatsapp\.py` self-matches a compound shell command that also
   mentions the path — use the playbook §9 pattern and keep kill and
   relaunch in separate commands.

Service workers remain disabled (`enable_service_workers` config re-enables):
239925 is real in-family (telegram, verified) even though it was NOT the cause
of whatsapp's symptoms; SW-off also shrinks the network process's Cache API
surface. Misc court noise seen in --dev, all cosmetic: `calc()` in SVG
attributes rejected (WhatsApp's progress-ring UI, Chrome-only syntax), "too
many active WebGL contexts", CSP `manifest-src` unrecognized.

### Robustness (implemented)
- Playbook §4 #29, scoped 2026-09-18: `WEBKIT_DMABUF_RENDERER_DISABLE_GBM=1`
  (+ Mesa EGL-ICD pin) is applied **only when the boot-VGA GPU is Arrow
  Lake-P `8086:7d51` on i915** — the surfaceless path it selects leaks
  dmabuf fds (~30/h; a web process died at the 1024-fd limit 2026-09-17).
  Everywhere else the stock GBM path runs. `WHATSAPP_DISABLE_GBM=1` forces
  the workaround; `WHATSAPP_FORCE_DMABUF=1` forces the stock path.
  **Verified live on `salento` 2026-08-25**: the running instance's
  `WebKitWebProcess` holds `renderD128` only (no `renderD129`/`nvidia0`),
  both env vars are in its `/proc/<pid>/environ`, and `nvidia-smi` lists no
  WebKit context. Re-check after any driver/glvnd change with
  `ls -l /proc/<WebKitWebProcess>/fd | grep -E 'dri|nvidia'` — inspect the
  innermost bwrap child, the outer ones hold no render node. Open question:
  Meteor Lake (Xe-LPG) may not have the Arrow Lake tiling bug at all, in
  which case `WHATSAPP_FORCE_DMABUF=1` (plain GBM path, no pin needed) could
  replace #29 here — needs a live A/B for shearing on window move/resize,
  user-run, not headless-testable.
- `set_enable_page_cache(False)` (playbook §4 #28 — bfcache parks documents
  with open IndexedDB connections and deadlocks the next page's `open()`;
  verified on Slack, preventative here).
- `load-failed` retry + CacheStorage cap (playbook §7 #34, ported from slack
  2026-09-18): a dead network process fails loads *internally* — no process
  termination, error page forever. Retry allowed-domain failures (3 s, max 3);
  never retry policy-change (downloads) or cancelled errors. CacheStorage
  sized 15 s after startup, DOM cache cleared beyond 2 GB.
- `web-process-terminated` → `reload()`, rate-limited to one per 10 s
  (a deliberate `TERMINATED_BY_API` kill always reloads).
- **GIF crash (2026-10-13) — fd soft limit raised to 65536 at startup**,
  before WebKit spawns anything (children inherit it through bwrap). GNOME
  launches apps with systemd's 1024 soft limit; every WhatsApp GIF is an
  H.264 MP4 `<video>` holding dmabufs + render-node + GStreamer fds, and a
  `<video>` React removes keeps them until JS GC (~3 fds per GIF per panel
  re-render). Browsing GIFs took the web process past 1024 → EMFILE abort.
  Fingerprint in the journal: `WebKitWebProcess: GLib-ERROR **: Creating
  pipes for GWakeup: Too many open files` + `trap int3 … libglib`.
- **Hang watchdog**: `notify::is-web-process-responsive` → if still
  unresponsive after 15 s, `terminate_web_process()` → reload. WebKit only
  pings on input, so a hang is noticed once the user clicks or types. The
  deadlocks it was written for are understood (gdb with symbols,
  2026-11-10; playbook §4): both are GStreamer state changes made
  synchronously on the web process's main thread, and both are
  environment-specific — (1) `autoaudiosink` falling through to
  `openalsink` → `pipewire-alsa`, which blocks forever in its open-failure
  cleanup when PulseAudio is unreachable (the headless jail; live only if
  PipeWire is down) — fixed by the sink ranks below; (2) a BUFFERING-
  triggered pause taking the video sink's preroll lock while
  `triggerRepaint()` holds it waiting for the main thread to draw — only in
  WebKit's non-accelerated compositing path, i.e. headless only. Not the
  idle-stall class of playbook §4 (those answer pings). The watchdog never
  kills a web process whose `TracerPid` is non-zero: a process gdb holds
  (symbol loading, or the crash dump `--trace` is waiting for) cannot
  answer pings either, and killing it discards the capture.
- **Audio-sink ranks**: `GST_PLUGIN_FEATURE_RANK=openalsink:0,jackaudiosink:0,
  oss4sink:0,osssink:0,alsasink:0`, set before `import gi` and merged with
  any existing value (`WHATSAPP_AUDIO_SINK_FALLBACK=1` restores stock).
  WebKit's sandbox exposes only the PulseAudio socket, so none of these
  sinks can work inside it; the fallthrough only ever cost main-thread time
  or the deadlock above. Ranked out, `autoaudiosink` goes pulsesink → silent
  fakesink. Verified live: the sandboxed web process negotiates pulsesink
  normally (`GST_DEBUG=pulse:4`).
- `Gio.bus_get_sync` wrapped in try/except — headless sessions have no bus;
  badge degrades instead of crashing at startup.
- `hasattr(WebKit, "ClipboardPermissionRequest")` guard before isinstance.
- Spell checking on, languages from `GLib.get_language_names()` filtered
  (entries containing `.` and `C` match no hunspell dictionary).
- Env knobs set before `import gi`, each with an override: DMABuf sink off
  (`WHATSAPP_DMABUF_VIDEO_SINK=1`), GL sink off (`WHATSAPP_GL_VIDEO_SINK=1`),
  VA H.264 decoder ranked out (`WHATSAPP_HW_VIDEO_DECODE=1`), audio-sink
  fallthrough ranks (`WHATSAPP_AUDIO_SINK_FALLBACK=1`), local GStreamer
  plugin dir (`WHATSAPP_SYSTEM_GST_PLUGINS=1`, `WHATSAPP_GST_PLUGIN_DIR`),
  GBM workaround
  (`WHATSAPP_FORCE_DMABUF` / `WHATSAPP_DISABLE_GBM`).
- Context menu filtered to spelling entries (playbook #32): WebKit's menu is
  the only UI for applying a correction, so it shows when it carries spelling
  suggestions — stripped to just those — and is suppressed otherwise so
  WhatsApp's own right-click menus win. No browser chrome in the app.

### Dock Badge (implemented)
1. `notify::title` → **anchored** regex `^\((\d+)\)` on "(N) WhatsApp"
2. `com.canonical.Unity.LauncherEntry` `Update` signal on `/com/local/WhatsApp`
3. `application://com.local.WhatsApp.desktop`, `count` as int64 variant `"x"`
4. Guarded on count-changed; disabled when no session bus

### Test hooks (implemented — `--test` mode only)
- App id `com.local.WhatsApp.Test`, profile `whatsapp-web-test/` (concurrent
  WebKit sessions on one data dir corrupt cookies.sqlite/IndexedDB)
- F11 executes `$WHATSAPP_TEST_DIR/whatsapp-test-input.txt` (`navigate`,
  `navigate-js`, `js`, `paste`); F12 dumps state to `whatsapp-test-state.txt`
- **Capture → replay** (2026-11-11): `./debug-live.sh --capture` copies every
  blob video/audio the live page loads to `/tmp/wa-media-<stamp>/` (dev-only
  user script, `fetch(blob:)` + FileReader → `mediaCapture` message handler,
  500 MB cap, nothing patched); `WHATSAPP_E2E_BLOB_FILE=<file> cargo test
  blob_video_plays_clean` then plays that exact file headlessly, with
  `WHATSAPP_E2E_GST_DEBUG` for the log level and `WHATSAPP_E2E_LOG_COPY` to
  keep the app log. That turned "status videos don't play" into a 60 s
  offline reproduction and then into a 30-line GStreamer-only one.
- `fd-watch` (F11 command) starts a 500 ms timer writing
  `whatsapp-test-fdwatch.txt` (title, web-process fds/peak/limit, crash and
  hang counts) — F12 is unusable under media load because key events
  round-trip through the busy web process first
- Deadlock/crash forensics without root, live (`./debug-live.sh --trace`)
  or headless (playbook §8): LD_PRELOAD a five-line
  `prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY)` helper placed under
  `GST_DEBUG_DUMP_DOT_DIR`'s parent (the sandbox binds it rw, and passes the
  environment through), attach gdb from the host with `-iex "set sysroot /"`,
  `handle all nostop noprint pass` plus stop on SIGSEGV/SIGABRT; for a
  hang, `kill -ABRT` the web process so gdb dumps every thread. **Never
  let gdb fetch symbols while attached**: the inferior is stopped the
  whole time, and 163 debuginfod downloads froze the live app for minutes
  (2026-11-10). `debug-live.sh` pre-fetches the debuginfo of every mapped
  ELF into `~/.cache/debuginfod_client` first (a `gdb -batch -ex "file
  <lib>"` per uncached build-id; `debuginfod-find` is not installed), then
  attaches with `set auto-solib-add off` so only the main executable's
  symbols are read while the process is stopped, and runs `set debuginfod
  enabled on` + `sharedlibrary` only after the crash stop. Save
  `/proc/PID/maps` at attach time: an unsymbolised trace resolves offline
  (readelf LOAD segments → `info line`). The headless cage has no audio
  server and no accelerated compositing, so hangs seen only there are
  suspect until symbolised.
- `tests/narkina-e2e/` runs headlessly — `cargo test` in that dir:
  `full_scenario` (launch, UA, fd limit, memory budget, downloads, cache
  cap, zoom, paste failure branch, popup), `blob_video_plays_clean` (ffmpeg-generated >2 MB
  H.264+AAC MP4 played from a blob with the 1 s → 0 seek; asserts
  preload=metadata, playback to the end, zero h264parse/libav errors in the
  app's `GST_DEBUG=2` stderr; needs ffmpeg with libx264),
  `blob_video_coarse_interleave_plays` (`fixtures/interleaved-av.mp4` through
  the same page; skips unless the patched playback plugin is installed,
  passes its directory explicitly because the harness isolates HOME, and
  asserts the web process loaded it) and
  `gif_panel_survives` (96-GIF panel re-rendered
  every 3 s until the web process holds >1024 fds). The harness launches
  through `prlimit --nofile=1024:<hard>` to match a GNOME launch — a dev
  shell's raised limit would mask fd exhaustion

## Pre-Commit Checklist

- [ ] `python3 -m py_compile whatsapp.py` clean
- [ ] `cd tests/narkina-e2e && cargo test -- --test-threads=1` passes (headless — safe anywhere;
      in parallel, five WebKit instances starve `gif_panel_survives`'s 3 s first-generation window)
- [ ] No unrelated files modified (scope discipline)
- [ ] Changes match what was requested — nothing more, nothing less
- [ ] No unconditional debug logging (everything behind `DEV_LOGGING`)
- [ ] CLAUDE.md Implementation Notes match the code if a mechanism changed
- [ ] Git status reviewed — no unintended files staged
