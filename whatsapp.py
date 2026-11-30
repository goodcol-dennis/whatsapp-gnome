#!/usr/bin/env python3
"""WhatsApp Web — native GTK4/WebKitGTK wrapper for GNOME."""

import base64
import hashlib
import json
import mimetypes
import os
import re
import resource
import sys
import threading
import time
from urllib.parse import unquote, urlparse

_MESA_EGL_ICD = "/usr/share/glvnd/egl_vendor.d/50_mesa.json"


def _boot_vga_gpu():
    """(vendor, device, driver) of the boot VGA GPU — the one the compositor
    scans out on — e.g. ("0x8086", "0x7d51", "i915"); empty strings when
    sysfs is unreadable."""
    drm = "/sys/class/drm"
    try:
        cards = [c for c in os.listdir(drm) if c.startswith("card") and "-" not in c]
    except OSError:
        return ("", "", "")
    for card in cards:
        dev = os.path.join(drm, card, "device")
        try:
            with open(os.path.join(dev, "boot_vga")) as f:
                if f.read().strip() != "1":
                    continue
            with open(os.path.join(dev, "vendor")) as f:
                vendor = f.read().strip()
            with open(os.path.join(dev, "device")) as f:
                device = f.read().strip()
            driver = os.path.basename(os.readlink(os.path.join(dev, "driver")))
            return (vendor, device, driver)
        except OSError:
            continue
    return ("", "", "")


# Dmabuf workaround matrix (playbook §4 #29). The Arrow Lake-P iGPU
# (8086:7d51) on i915 mis-negotiates dmabuf tiling modifiers through GBM and
# shears frames into diagonal bands, so on that GPU — and only that GPU — the
# web process runs WebKit's surfaceless EGL path
# (WEBKIT_DMABUF_RENDERER_DISABLE_GBM=1, plus a Mesa ICD pin so glvnd cannot
# hand the surfaceless platform to the NVIDIA driver on a hybrid box).
# Everywhere else the stock GBM path runs: correct modifier negotiation, and
# none of the surfaceless path's dmabuf fd leak (~30 fds/h in the web process
# until EMFILE kills it — playbook §4 #29, scoped 2026-09-18).
# WHATSAPP_FORCE_DMABUF=1  → stock GBM path everywhere (bypass the workaround).
# WHATSAPP_DISABLE_GBM=1   → force the workaround on any box (shearing regression).
_GPU_VENDOR, _GPU_DEVICE, _GPU_DRIVER = _boot_vga_gpu()
_SHEARING_GPU = _GPU_DRIVER == "i915" and (_GPU_VENDOR, _GPU_DEVICE) == ("0x8086", "0x7d51")
if os.environ.get("WHATSAPP_FORCE_DMABUF") != "1" and (
        _SHEARING_GPU or os.environ.get("WHATSAPP_DISABLE_GBM") == "1"):
    os.environ.setdefault("WEBKIT_DMABUF_RENDERER_DISABLE_GBM", "1")
    if os.path.exists(_MESA_EGL_ICD) and _GPU_DRIVER != "nvidia":
        os.environ.setdefault("__EGL_VENDOR_LIBRARY_FILENAMES", _MESA_EGL_ICD)

# Video frames off the DMABuf video sink. With it, VA-API frames reach the
# page as external-OES GL textures that cannot be mapped back to memory, so
# every frame grab (canvas drawImage — how WhatsApp makes video previews)
# fails: "Cannot map External OES textures" / "failed to map video frame
# plane 0", striped garbage thumbnails (2026-10-14, salento). WebKitGTK
# 2.46.1 shipped this sink disabled by default for its fd leaks; 2.52 has
# it on again. WHATSAPP_DMABUF_VIDEO_SINK=1 restores the stock sink.
if os.environ.get("WHATSAPP_DMABUF_VIDEO_SINK") != "1":
    os.environ.setdefault("WEBKIT_GST_DMABUF_SINK_DISABLED", "1")

# No GL video sink either (2026-11-11, salento, live A/B). With the GL sink
# (glupload → glcolorconvert → appsink in WebKit's GL context) every blob:
# video that WhatsApp seeks right after load — the thumbnail seek to 1 s that
# precedes every chat GIF and status — prerolls, starts the seek and never
# finishes it; WhatsApp's own 20 s watchdog then fails the element (console
# "video-load-timeout", HTMLMediaElement FormatError). The GIF-picker previews
# (https:, never seeked) played through the same sink. WebKit's fallback sink
# (webkitvideosink: system-memory frames, WebKit uploads them itself) plays
# them all; CPU cost is negligible at WhatsApp's video sizes. Upstream has the
# same family of reports (bugs.webkit.org 260654: "videos simply don't play"
# with the GL sink). WHATSAPP_GL_VIDEO_SINK=1 restores the GL sink.
if os.environ.get("WHATSAPP_GL_VIDEO_SINK") != "1":
    os.environ.setdefault("WEBKIT_GST_DISABLE_GL_SINK", "1")

# A locally built, patched GStreamer plugin takes precedence over the system
# copy of the same plugin: the registry keeps the first file it sees per
# basename and scans GST_PLUGIN_PATH first. WebKit's sandbox binds the
# GST_PLUGIN_PATH directories read-only into the web process, and the
# registry file's directory read-write. Used for the decodebin3 fix in
# gst-patches/ (interleaved MP4 preroll deadlock); an empty or missing
# directory changes nothing. WHATSAPP_SYSTEM_GST_PLUGINS=1 ignores it;
# WHATSAPP_GST_PLUGIN_DIR points elsewhere (the e2e harness runs the app with
# an isolated HOME and passes the real directory this way).
# The directory is shared with the slack and telegram wrappers (same engine,
# same bugs); gst-patches/build-playback-plugin.sh installs there.
_GST_PLUGIN_DIR = os.environ.get("WHATSAPP_GST_PLUGIN_DIR") or os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "webkit-gst-plugins")
if os.environ.get("WHATSAPP_SYSTEM_GST_PLUGINS") != "1" and any(
        name.endswith(".so") for name in (
            os.listdir(_GST_PLUGIN_DIR) if os.path.isdir(_GST_PLUGIN_DIR) else ())):
    os.environ["GST_PLUGIN_PATH"] = os.pathsep.join(
        p for p in (_GST_PLUGIN_DIR, os.environ.get("GST_PLUGIN_PATH")) if p)
    # A private registry: the plugin set differs from the rest of the desktop,
    # and a shared cache would be rewritten on every alternate launch.
    os.environ.setdefault("GST_REGISTRY", os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
        "whatsapp-web", "gstreamer-registry.bin"))
    os.makedirs(os.path.dirname(os.environ["GST_REGISTRY"]), exist_ok=True)

# Audio-sink fallthrough deadlock (gdb, 2026-11-10). WebKit's sandbox exposes
# only the PulseAudio socket, so whenever pulsesink cannot connect (no
# server, a PipeWire restart, a headless session) autoaudiosink walks the
# remaining sinks on the web process's main thread, inside
# gst_element_change_state: alsasink fails fast (-112), but openalsink →
# ALSA → pipewire-alsa blocks forever in _snd_pcm_pipewire_open's error path
# (pw_thread_loop_stop joining a thread that never exits). That is the
# "media deadlock" the hang watchdog recovers from. None of these sinks can
# work inside the sandbox anyway (no PipeWire socket; ALSA's default device
# *is* PipeWire), so rank them out: autoaudiosink then falls back to a
# silent fakesink instead of blocking. WHATSAPP_AUDIO_SINK_FALLBACK=1 keeps
# the stock ranks; an existing GST_PLUGIN_FEATURE_RANK is kept and extended.
_NO_FALLBACK_AUDIO_SINKS = "openalsink:0,jackaudiosink:0,oss4sink:0,osssink:0,alsasink:0"
if os.environ.get("WHATSAPP_AUDIO_SINK_FALLBACK") != "1":
    os.environ["GST_PLUGIN_FEATURE_RANK"] = ",".join(
        v for v in (os.environ.get("GST_PLUGIN_FEATURE_RANK"), _NO_FALLBACK_AUDIO_SINKS) if v)

# Software H.264 decoding (2026-11-11). With the GL sink gone (above) decoded
# frames are copied to system memory anyway, which turns the VA-API decoder
# into a GPU round trip for nothing; WhatsApp's videos are at most 720p and
# trivially decoded on the CPU. Inside the sandbox the va plugin also probes
# the NVIDIA render node on every pipeline ("vaInitialize: unknown libva
# error"). This is the configuration the live A/B of 2026-11-11 was verified
# with; WHATSAPP_HW_VIDEO_DECODE=1 restores the stock decoder ranks.
if os.environ.get("WHATSAPP_HW_VIDEO_DECODE") != "1":
    os.environ["GST_PLUGIN_FEATURE_RANK"] = ",".join(
        v for v in ("vah264dec:0", os.environ.get("GST_PLUGIN_FEATURE_RANK")) if v)

# Raise the fd soft limit before WebKit spawns its processes (they inherit
# it through bwrap). GNOME starts apps with systemd's default soft limit of
# 1024. Every GIF — WhatsApp GIFs are H.264 MP4 <video>s, VA-API decoded —
# holds dmabufs plus render-node and GStreamer fds, and a <video> React
# removes keeps them until JS GC collects it (~3 fds per GIF per panel
# re-render), so browsing GIFs took the web process past 1024 and it aborted
# on EMFILE ("Creating pipes for GWakeup: Too many open files", 2026-10-13).
# GLib and WebKit poll() rather than select(), so fds above 1024 are safe.
FD_SOFT_LIMIT = 65536
try:
    _soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    _want = FD_SOFT_LIMIT if _hard == resource.RLIM_INFINITY else min(FD_SOFT_LIMIT, _hard)
    if _soft != resource.RLIM_INFINITY and _soft < _want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (_want, _hard))
except (OSError, ValueError):
    pass  # keep the inherited limit rather than fail to start

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")

from gi.repository import Gtk, Gdk, Adw, WebKit, GLib, Gio, Pango


DEV_LOGGING = "--dev" in sys.argv
if DEV_LOGGING:
    sys.argv.remove("--dev")
TEST_MODE = "--test" in sys.argv
if TEST_MODE:
    sys.argv.remove("--test")
    DEV_LOGGING = True
APP_ID = "com.local.WhatsApp.Test" if TEST_MODE else "com.local.WhatsApp"
# Separate profile in test mode — concurrent WebKit sessions on one
# data_directory corrupt cookies.sqlite/IndexedDB
DATA_DIR = GLib.get_user_data_dir() + (
    "/whatsapp-web-test" if TEST_MODE else "/whatsapp-web"
)
CONFIG_FILE = DATA_DIR + "/config.json"
# Test harness IO — WHATSAPP_TEST_DIR lets each headless session use its own pair
_TEST_DIR = os.environ.get("WHATSAPP_TEST_DIR", "/tmp")
TEST_INPUT_FILE = _TEST_DIR + "/whatsapp-test-input.txt"
TEST_STATE_FILE = _TEST_DIR + "/whatsapp-test-state.txt"
TEST_FDWATCH_FILE = _TEST_DIR + "/whatsapp-test-fdwatch.txt"
# --dev only: copy every blob: media the page loads into this directory
# (debug-live.sh --capture), so a file that fails to demux can be examined
# with ffprobe / gst-launch outside the browser. Off unless both are set.
MEDIA_CAPTURE_DIR = os.environ.get("WHATSAPP_CAPTURE_MEDIA_DIR") if DEV_LOGGING else None
MEDIA_CAPTURE_MAX_BYTES = 500 * 1024 * 1024
WHATSAPP_URL = "https://web.whatsapp.com"
WHATSAPP_DOMAINS = ("whatsapp.com", "whatsapp.net")
DEFAULT_ZOOM = 1.0
ZOOM_STEP = 0.1
MIN_ZOOM = 0.5
MAX_ZOOM = 3.0
# Chrome 151 = stable as of 2026-07; bump every few months. WhatsApp serves an
# "update your browser" wall to UAs it considers stale, and the engine-honest
# WebKitGTK default trips it.
USER_AGENT_DEFAULT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/151.0.0.0 Safari/537.36"
)


def _load_zoom():
    try:
        with open(CONFIG_FILE) as f:
            zoom = float(json.load(f).get("zoom", DEFAULT_ZOOM))
    except (OSError, ValueError, TypeError, AttributeError):
        # AttributeError: top-level non-dict config; ValueError covers JSON errors
        return DEFAULT_ZOOM
    return max(MIN_ZOOM, min(MAX_ZOOM, zoom))


def _save_zoom(level):
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        with open(CONFIG_FILE) as f:
            config = json.load(f)
    except (OSError, json.JSONDecodeError):
        config = {}
    config["zoom"] = round(level, 2)
    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f)


def _load_config(key, default):
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f).get(key, default)
    except (OSError, ValueError, AttributeError):
        return default


def _memory_limit_mb():
    """Web-process memory budget (MB) for WebKit.MemoryPressureSettings:
    WHATSAPP_MEMORY_LIMIT_MB, else config "memory_limit_mb", else 15 GB on
    machines with more than 16 GB RAM and 7 GB otherwise (Apple's sizing of
    the same limit), capped at 90 % of RAM. 0 = WebKit's own default."""
    override = os.environ.get("WHATSAPP_MEMORY_LIMIT_MB")
    if override is None:
        override = _load_config("memory_limit_mb", None)
    if override is not None:
        try:
            return max(0, int(override))
        except (TypeError, ValueError):
            pass
    ram_mb = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
    limit = 15 * 1024 if ram_mb > 16 * 1024 else 7 * 1024
    return min(limit, ram_mb * 9 // 10)


def _set_webkit_feature(settings, identifier, enabled):
    """Toggle a WebKit runtime feature by identifier. Returns True if applied."""
    features = WebKit.Settings.get_all_features()
    for i in range(features.get_length()):
        feature = features.get(i)
        if feature.get_identifier() == identifier:
            settings.set_feature_enabled(feature, enabled)
            return True
    return False


def _load_user_agent():
    """config.json {"user_agent": ...} overrides the default — lets a stale UA
    be fixed without editing code."""
    ua = _load_config("user_agent", None)
    if isinstance(ua, str) and ua.strip():
        return ua.strip()
    return USER_AGENT_DEFAULT


def _download_dir():
    """XDG download dir, falling back to ~/Downloads when user-dirs are unset.

    Test mode downloads under the per-session test dir so the e2e suite can
    exercise real downloads without writing into the user's Downloads folder.
    """
    if TEST_MODE:
        return os.path.join(_TEST_DIR, "downloads")
    d = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
    return d or os.path.expanduser("~/Downloads")


def _web_process_pids():
    """PIDs of this app's WebKitWebProcess children — found by walking /proc
    for descendants (the real process sits under two bwrap layers)."""
    parents = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as f:
                # comm may contain spaces/parens — split after the last ')'
                parents[int(pid)] = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
    me = os.getpid()
    pids = []
    for pid in parents:
        p = pid
        while p > 1 and p != me:
            p = parents.get(p, 0)
        if p != me:
            continue
        try:
            with open(f"/proc/{pid}/comm") as f:
                if f.read().strip() == "WebKitWebProces":
                    pids.append(pid)
        except OSError:
            continue
    return pids


def _web_process_fd_stats():
    """(open fds, soft fd limit) of this app's busiest WebKitWebProcess.
    Test-mode diagnostics only; (-1, -1) when none is found."""
    best = (-1, -1)
    for pid in _web_process_pids():
        try:
            fds = len(os.listdir(f"/proc/{pid}/fd"))
            with open(f"/proc/{pid}/limits") as f:
                line = next(l for l in f if l.startswith("Max open files"))
            limit = int(line.split()[3])
        except (OSError, StopIteration, ValueError):
            continue
        best = max(best, (fds, limit))
    return best


def _web_process_traced():
    """True when a debugger holds one of this app's web processes (TracerPid
    in /proc/<pid>/status). A ptrace-stopped process cannot answer WebKit's
    responsiveness ping; killing it would discard the very capture
    `debug-live.sh --trace` is waiting for."""
    for pid in _web_process_pids():
        try:
            with open(f"/proc/{pid}/status") as f:
                for line in f:
                    if line.startswith("TracerPid:"):
                        if int(line.split()[1]) != 0:
                            return True
                        break
        except (OSError, ValueError):
            continue
    return False


# --dev + WHATSAPP_CAPTURE_MEDIA_DIR only: hand every blob: media source the
# page loads to the native side (fetch of the page's own blob URL, no API
# patched — rule 6). `loadstart` is caught in the capture phase because
# media events don't bubble; the retry covers <source>-child selection,
# where currentSrc is set a moment after loadstart.
MEDIA_CAPTURE_JS = """
(function() {
    const seen = new Set();
    const grab = (el, retry) => {
        if (!el || (el.localName !== 'video' && el.localName !== 'audio')) return;
        const src = el.currentSrc || el.src || '';
        if (!src.startsWith('blob:')) {
            if (retry) setTimeout(() => grab(el, false), 500);
            return;
        }
        if (seen.has(src)) return;
        seen.add(src);
        fetch(src).then(r => r.blob()).then(b => new Promise((res, rej) => {
            const fr = new FileReader();
            fr.onload = () => res(fr.result);
            fr.onerror = () => rej(fr.error);
            fr.readAsDataURL(b);
        })).then(dataUrl => {
            const comma = dataUrl.indexOf(',');
            window.webkit.messageHandlers.mediaCapture.postMessage(JSON.stringify({
                tag: el.localName,
                type: dataUrl.slice(5, dataUrl.indexOf(';')),
                data: dataUrl.slice(comma + 1),
            }));
        }).catch(e => console.log('[capture] ' + src + ' failed: ' + e));
    };
    document.addEventListener('loadstart', e => grab(e.target, true), true);
    document.querySelectorAll('video, audio').forEach(el => grab(el, true));
})();
"""

# JavaScript injected to bridge GTK clipboard into WhatsApp Web.
# Strategy: intercept the paste event, then inject via a synthetic drop on the
# chat panel (WhatsApp's own drag-drop path shows the attach preview). If the
# drop is not consumed, fall back to finding the photo/video file input —
# priming it through the attach menu when WhatsApp hasn't created it yet.
# DragEvent.dataTransfer.files and ClipboardEvent.clipboardData are read-only
# from JS in WebKit, so a real File must ride a fresh DataTransfer.
PASTE_BRIDGE_JS = """
(function() {
    let _waitingForNative = false;
    let _pendingText = null;
    let _watchdog = null;
    let _injecting = false;
    const _dev = %DEV%;
    function _log() { if (_dev) console.log.apply(console, ['[paste]'].concat(Array.from(arguments))); }

    document.addEventListener('paste', function(e) {
        if (_injecting) return;
        _log('paste event, files=' + (e.clipboardData ? e.clipboardData.files.length : 'N/A'));
        if (e.clipboardData && e.clipboardData.files.length > 0) return;
        if (_waitingForNative) { _log('already waiting'); return; }

        // Intercept only when every non-empty line looks like a file path.
        // No extension whitelist — the Python side validates with isfile()
        // and falls back to application/octet-stream for unknown types.
        var text = (e.clipboardData && e.clipboardData.getData('text/plain')) || '';
        var t = text.trim();
        var looksLikePath = t !== '' && t.split('\\n').every(function(l) {
            l = l.trim();
            return l === '' || /^(file:\\/\\/\\/|\\/)/.test(l);
        });
        if (!looksLikePath && text) {
            _log('not a file path, letting paste through: ' + text.substring(0, 100));
            return;
        }

        _waitingForNative = true;
        if (looksLikePath) {
            // preventDefault only works synchronously — stash the text so a
            // failed native round-trip can restore it
            _pendingText = text;
            e.preventDefault();
        }
        // Watchdog: a native round-trip that never answers must not wedge
        // every future paste
        if (_watchdog) clearTimeout(_watchdog);
        _watchdog = setTimeout(function() {
            _log('native round-trip timed out');
            _waitingForNative = false;
            _pendingText = null;
        }, 10000);
        window.webkit.messageHandlers.clipboardBridge.postMessage('paste');
    }, true);

    // -- Drop injection: WhatsApp handles file drops on the chat panel --

    function findDropTarget() {
        return document.querySelector('#main')
            || document.querySelector('[contenteditable="true"]')
            || document.body;
    }

    function injectViaDrop(file) {
        var dt = new DataTransfer();
        dt.items.add(file);
        var target = findDropTarget();
        _log('drop target: ' + target.tagName + (target.id ? '#' + target.id : ''));

        target.dispatchEvent(new DragEvent('dragenter', {dataTransfer: dt, bubbles: true, cancelable: true}));
        target.dispatchEvent(new DragEvent('dragover', {dataTransfer: dt, bubbles: true, cancelable: true}));
        var dropEvent = new DragEvent('drop', {dataTransfer: dt, bubbles: true, cancelable: true});
        target.dispatchEvent(dropEvent);
        _log('drop defaultPrevented=' + dropEvent.defaultPrevented);
        return dropEvent.defaultPrevented;
    }

    // -- File-input injection with attach-menu priming --
    // WhatsApp keeps its photo/video input out of the DOM until the attach
    // menu has been opened once. The photo/video input has "video" in accept;
    // the sticker input accepts image/* only and must not be targeted.

    var _capturedInput = null;
    function findFileInput() {
        if (_capturedInput && document.contains(_capturedInput)) return _capturedInput;
        _capturedInput = null;
        var inputs = document.querySelectorAll('input[type="file"]');
        for (var i = 0; i < inputs.length; i++) {
            if ((inputs[i].accept || '').indexOf('video') !== -1) return inputs[i];
        }
        return null;
    }

    function fillInput(input, file) {
        _log('filling input, accept=' + input.accept);
        var dt = new DataTransfer();
        dt.items.add(file);
        input.files = dt.files;
        input.dispatchEvent(new Event('change', {bubbles: true}));
    }

    // Prime the photo input by clicking through the attach menu.
    // After capturing the input, use history.back() to undo WhatsApp's
    // navigation. The input-click interception is transient and restored on
    // every exit path.
    var _priming = false;
    function primeAndInject(file) {
        var existing = findFileInput();
        if (existing) {
            fillInput(existing, file);
            return;
        }
        if (_priming) return;
        _priming = true;
        _log('priming photo input...');

        var histLen = window.history.length;

        var origClick = HTMLInputElement.prototype.click;
        HTMLInputElement.prototype.click = function() {
            if (this.type === 'file' && (this.accept || '').indexOf('video') !== -1) {
                HTMLInputElement.prototype.click = origClick;
                _capturedInput = this;
                _priming = false;
                _log('primed, accept=' + this.accept);
                fillInput(this, file);
                // Undo WhatsApp's internal navigation
                setTimeout(function() {
                    if (window.history.length > histLen) {
                        _log('undoing navigation via history.back()');
                        window.history.back();
                    }
                }, 100);
                return;
            }
            return origClick.call(this);
        };

        // Hide the attach menu while it is synthetically opened, restoring
        // each node's previous inline style afterwards
        var hidden = [];
        var obs = new MutationObserver(function(muts) {
            muts.forEach(function(m) {
                m.addedNodes.forEach(function(n) {
                    if (n.nodeType === 1 && n.style) {
                        hidden.push([n, n.style.cssText]);
                        n.style.cssText = 'position:fixed!important;left:-9999px!important;opacity:0!important;pointer-events:none!important;';
                    }
                });
            });
        });
        obs.observe(document.body, {childList: true});
        function unhide() {
            hidden.forEach(function(pair) { pair[0].style.cssText = pair[1]; });
            hidden = [];
        }

        var attachBtn = document.querySelector('span[data-icon="plus"]')
            || document.querySelector('span[data-icon="attach-menu-plus"]');
        if (attachBtn) attachBtn = attachBtn.closest('button') || attachBtn.closest('div[role="button"]');
        if (!attachBtn) attachBtn = document.querySelector('[data-tab="10"]');
        if (!attachBtn) attachBtn = document.querySelector('span[data-icon="clip"]');
        if (attachBtn && !attachBtn.click) attachBtn = attachBtn.closest('div[role="button"]');

        if (!attachBtn) {
            _log('no attach button found');
            HTMLInputElement.prototype.click = origClick;
            obs.disconnect();
            _priming = false;
            return;
        }

        _log('clicking attach button');
        attachBtn.click();

        var attempts = 0;
        var iv = setInterval(function() {
            var btn = null;
            document.querySelectorAll('div[role="button"], button, li').forEach(function(el) {
                var txt = el.textContent || '';
                if (!btn && /photo/i.test(txt) && !/sticker/i.test(txt)) btn = el;
            });
            if (btn) {
                clearInterval(iv);
                _log('clicking photo/video menu item');
                btn.click();
                setTimeout(function() {
                    obs.disconnect();
                    unhide();
                    if (_priming) {
                        HTMLInputElement.prototype.click = origClick;
                        _priming = false;
                        _log('priming did not capture a file input');
                    }
                }, 300);
            } else if (++attempts > 40) {
                clearInterval(iv);
                HTMLInputElement.prototype.click = origClick;
                obs.disconnect();
                unhide();
                _priming = false;
                _log('priming timed out');
            }
        }, 50);
    }

    window._injectClipboardFile = function(b64, mime, filename) {
        _waitingForNative = false;
        if (_watchdog) { clearTimeout(_watchdog); _watchdog = null; }
        _pendingText = null;
        mime = mime || 'application/octet-stream';
        filename = filename || ('clipboard.' + (mime.split('/')[1] || 'bin'));
        _log('injecting file: ' + filename + ', mime=' + mime + ', b64len=' + b64.length);

        var byteStr = atob(b64);
        var arr = new Uint8Array(byteStr.length);
        for (var i = 0; i < byteStr.length; i++) arr[i] = byteStr.charCodeAt(i);
        var file = new File([arr], filename, {type: mime});

        // 1. Synthetic paste with constructor-init clipboardData (Karere
        //    recipe; telegram.py verified it on this WebKitGTK): WhatsApp's
        //    own paste handler shows the attach preview. Re-entry into our
        //    capture listener is safe — files.length > 0 early-returns.
        var dt = new DataTransfer();
        dt.items.add(file);
        var pasteTarget = document.activeElement || findDropTarget();
        var pasteEv = new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true});
        _injecting = true;
        try {
            pasteTarget.dispatchEvent(pasteEv);
        } finally {
            _injecting = false;
        }
        _log('synthetic paste defaultPrevented=' + pasteEv.defaultPrevented);
        if (pasteEv.defaultPrevented) return;

        // 2. Drop on the chat panel — only when a chat is actually open
        //    (#main present); a bare document-level preventDefault handler
        //    would otherwise false-positive as "consumed".
        if (document.querySelector('#main')) {
            _log('trying drop injection');
            if (injectViaDrop(file)) return;
        }

        // 3. File-input fill, priming the attach menu if needed
        _log('falling back to file input');
        primeAndInject(file);
    };

    // Keep old name as alias
    window._injectClipboardImage = window._injectClipboardFile;

    window._injectClipboardImageFailed = function() {
        _log('clipboard injection failed');
        _waitingForNative = false;
        if (_watchdog) { clearTimeout(_watchdog); _watchdog = null; }
        if (_pendingText) {
            // We swallowed the original paste — restore the text
            document.execCommand('insertText', false, _pendingText);
            _pendingText = null;
        }
    };
})();
"""

# WebKitGTK 2.52 plays a blob: URL with preload=auto through a 2 MB queue2
# ring buffer (MediaPlayerPrivateGStreamer::configureElement), which serves
# stale bytes once qtdemux reads out of order — interleaved A/V, or
# WhatsApp's thumbnail seek to 1 s and back. WhatsApp plays every decrypted
# video and voice note from a blob, so the result is garbage AAC, misframed
# H.264 (grey smearing, blocky frames) and statuses stuck loading
# (2026-10-14). preload=metadata skips the ring buffer; playing still loads
# the whole file. This sets an attribute and patches no API (rule 6). A
# detached <video> never reaches the observer, so those keep the default.
MEDIA_PRELOAD_JS = """
(function() {
    const fix = (el) => {
        if ((el.localName === 'video' || el.localName === 'audio')
                && el.getAttribute('preload') !== 'metadata') {
            el.setAttribute('preload', 'metadata');
        }
    };
    const scan = (node) => {
        if (node.nodeType !== 1) return;
        fix(node);
        node.querySelectorAll('video, audio').forEach(fix);
    };
    new MutationObserver((mutations) => {
        for (const m of mutations) {
            if (m.type === 'attributes') fix(m.target);
            else m.addedNodes.forEach(scan);
        }
    }).observe(document, {
        childList: true, subtree: true,
        attributes: true, attributeFilter: ['preload'],
    });
})();
"""

# --dev only: a playback health line every 4 s on the page console, so a
# live diagnostic run shows whether GIFs/videos actually advance. Observes
# only; patches nothing (rule 6). "stalled" = playing but currentTime did not
# move since the previous sample.
MEDIA_STATS_JS = """
(function() {
    const seen = new WeakMap();
    const note = (el) => {
        let r = seen.get(el);
        if (!r) {
            r = {t0: performance.now(), first: -1, last: -1};
            seen.set(el, r);
            el.addEventListener('playing', () => {
                if (r.first < 0) r.first = performance.now() - r.t0;
            }, {once: true});
        }
        return r;
    };
    setInterval(() => {
        const els = [...document.querySelectorAll('video, audio')];
        let playing = 0, stalled = 0, gifs = 0, blobs = 0, errors = 0;
        const firsts = [];
        for (const el of els) {
            const r = note(el);
            if (el.loop && el.autoplay) gifs++;
            if ((el.currentSrc || el.src || '').startsWith('blob:')) blobs++;
            if (el.error) errors++;
            if (!el.paused && !el.ended && el.readyState > 2) {
                playing++;
                if (r.last >= 0 && Math.abs(el.currentTime - r.last) < 0.01) stalled++;
            }
            r.last = el.currentTime;
            if (r.first >= 0) firsts.push(r.first);
        }
        const first = firsts.length
            ? Math.round(firsts.reduce((a, b) => a + b, 0) / firsts.length) : -1;
        console.log(`[media] videos=${els.length} playing=${playing} stalled=${stalled}`
            + ` gifs=${gifs} blobs=${blobs} errors=${errors} firstplay_ms=${first}`
            + ` vis=${document.visibilityState}`);
    }, 4000);
    // Per-element event trace for blob media: media events don't bubble, but
    // capture-phase listeners on the document see them for every attached
    // element. Shows what a stuck element got (and what it never got).
    const ids = new WeakMap();
    let nextId = 1;
    const trace = (ev) => {
        const el = ev.target;
        if (!(el instanceof HTMLMediaElement)) return;
        if (!(el.currentSrc || el.src || '').startsWith('blob:')) return;
        if (!ids.has(el)) ids.set(el, {id: nextId++, t0: performance.now(), tu: 0});
        const r = ids.get(el);
        if (ev.type === 'timeupdate' && ++r.tu > 3) return;
        console.log(`[media-ev] #${r.id} +${Math.round(performance.now() - r.t0)}ms`
            + ` ${ev.type} rs=${el.readyState} ns=${el.networkState}`
            + ` t=${el.currentTime.toFixed(3)} paused=${el.paused}`
            + ` seeking=${el.seeking} autoplay=${el.autoplay} loop=${el.loop}`
            + ` muted=${el.muted} preload=${el.preload}`
            + (el.error ? ` error=${el.error.code}` : ''));
    };
    ['loadstart', 'durationchange', 'loadedmetadata', 'loadeddata', 'canplay',
     'canplaythrough', 'play', 'playing', 'pause', 'waiting', 'stalled',
     'suspend', 'seeking', 'seeked', 'timeupdate', 'ended', 'error', 'abort',
     'emptied', 'resize'].forEach((t) => document.addEventListener(t, trace, true));
    // Device census: what the page's call settings can offer.
    const census = () => navigator.mediaDevices && navigator.mediaDevices.enumerateDevices()
        .then((ds) => {
            const n = (k) => ds.filter((d) => d.kind === k).length;
            console.log(`[devices] audioinput=${n('audioinput')} audiooutput=${n('audiooutput')}`
                + ` videoinput=${n('videoinput')} labels=${ds.some((d) => d.label) ? 'yes' : 'no'}`
                + ` setSinkId=${'setSinkId' in HTMLMediaElement.prototype}`);
        }).catch((e) => console.log('[devices] enumerateDevices failed: ' + e));
    setTimeout(census, 5000);
    if (navigator.mediaDevices) navigator.mediaDevices.addEventListener('devicechange', census);
})();
"""


class WhatsAppWindow(Adw.ApplicationWindow):
    def __init__(self, **kwargs):
        super().__init__(
            title="WhatsApp",
            default_width=1100,
            default_height=750,
            **kwargs,
        )

        # Ensure data directory exists
        os.makedirs(DATA_DIR + "/cache", exist_ok=True)

        # -- WebKit setup --
        network_session = WebKit.NetworkSession.new(
            data_directory=DATA_DIR,
            cache_directory=DATA_DIR + "/cache",
        )

        # Persistent cookie jar so the QR login survives restarts
        cookie_manager = network_session.get_cookie_manager()
        cookie_manager.set_persistent_storage(
            DATA_DIR + "/cookies.sqlite",
            WebKit.CookiePersistentStorage.SQLITE,
        )
        cookie_manager.set_accept_policy(WebKit.CookieAcceptPolicy.ALWAYS)

        # Disable ITP so long-lived login state is not purged
        network_session.set_itp_enabled(False)

        # Track downloads for notifications
        self._network_session = network_session
        network_session.connect("download-started", self._on_download_started)
        # In-flight downloads → their toast rows (see "Download indicator")
        self._downloads = {}
        self._download_dupes = 0
        self._cache_clears = 0
        self._download_toast = None
        self._download_box = None
        # Prune a runaway service-worker cache before it breaks the next boot
        GLib.timeout_add_seconds(15, self._check_cache_storage_size)

        policies = WebKit.WebsitePolicies(
            autoplay=WebKit.AutoplayPolicy.ALLOW,
        )
        # Web-process memory budget. WebKit's pressure handler polls the web
        # process's own footprint every 30 s against a base limit the GTK
        # port leaves at min(3 GB, RAM): above a third of it the process is
        # "conservative" (caches dropped on every poll), above half "strict"
        # — every poll then deletes all JIT code, purges paused media
        # elements' buffers and forces a GC, and JSC keeps its heap growth
        # throttled. WhatsApp Web legitimately runs at 1–2 GB, so the
        # 2026-11-10 18:52 instance was conservative after 35 min and strict
        # from 1 h 17 on: 307 relief rounds in 2.5 h (journalctl
        # _COMM=WebKitWebProcess under WEBKIT_DEBUG=MemoryPressure) — the
        # slow-down over the day. Apple's ports size the same limit at 7 GB,
        # or 15 GB above 16 GB RAM; use that, capped at 90 % of RAM. Strict
        # relief at half of it still bounds the GIF/video pipeline leak
        # (removed <video>s hold their decoder until GC; 11.5 GB scope peak
        # 2026-11-08). No kill threshold: a crash reload is worse than a big
        # process. WHATSAPP_MEMORY_LIMIT_MB or config "memory_limit_mb"
        # override; 0 restores WebKit's default.
        memory_limit_mb = _memory_limit_mb()
        self._memory_limit_mb = memory_limit_mb
        web_context_args = {}
        if memory_limit_mb > 0:
            pressure = WebKit.MemoryPressureSettings.new()
            pressure.set_memory_limit(memory_limit_mb)
            pressure.set_conservative_threshold(0.33)
            pressure.set_strict_threshold(0.5)
            pressure.set_kill_threshold(0.0)
            pressure.set_poll_interval(30.0)
            web_context_args["memory_pressure_settings"] = pressure
        self.webview = WebKit.WebView(
            web_context=WebKit.WebContext(**web_context_args),
            network_session=network_session,
            website_policies=policies,
        )

        settings = self.webview.get_settings()
        settings.set_user_agent(_load_user_agent())
        settings.set_enable_media_stream(True)
        settings.set_enable_mediasource(True)
        settings.set_enable_webaudio(True)
        settings.set_enable_encrypted_media(True)
        # RTCPeerConnection is off by default; without it voice/video calls
        # cannot connect
        settings.set_enable_webrtc(True)
        # Device pickers (2026-11-13): WebKitGTK lists speakers (GStreamer device
        # monitor, Audio/Sink) and routes a media element to one (setSinkId), but
        # keeps speakers out of enumerateDevices() unless ExposeSpeakers is on, so
        # the site's call settings could offer microphones and cameras but no
        # output. ...WithoutMicrophone lists them before any mic permission too.
        for _feature in ("ExposeSpeakers", "ExposeSpeakersWithoutMicrophone"):
            _set_webkit_feature(settings, _feature, True)
        # --test only: WebKit's mock microphones/cameras/speakers, so the e2e
        # can check device exposure in a jail with no audio server or camera
        if TEST_MODE and os.environ.get("WHATSAPP_MOCK_CAPTURE") == "1":
            _set_webkit_feature(settings, "MockCaptureDevices", True)
            _set_webkit_feature(settings, "MockCaptureDevicesPrompt", False)
        settings.set_javascript_can_access_clipboard(True)
        # Popups opened from async callbacks carry no user gesture
        settings.set_javascript_can_open_windows_automatically(True)
        settings.set_enable_developer_extras(DEV_LOGGING)
        settings.set_enable_smooth_scrolling(True)
        # bfcache deadlock (playbook §4 #28, verified on Slack): a suspended
        # document keeps its IndexedDB connection open, wedging the next
        # page's open() forever. WhatsApp Web holds IndexedDB the same way,
        # and a single-window wrapper gets nothing from bfcache — off.
        settings.set_enable_page_cache(False)
        # WebKit bug 239925 (playbook §4): service-worker respondWith delivery
        # is unreliable on this engine. Observed here 2026-08-03 as scattered
        # blank emoji-picker sprites and received videos that download but
        # never play (sent copies use local blob: URLs and were fine — the
        # diagnostic asymmetry). Telegram hit the same bug and disabling the
        # ServiceWorkers feature fixed it; cost is only the offline boot
        # shell. config.json {"enable_service_workers": true} re-enables to
        # re-test after a WebKit upgrade.
        if not _load_config("enable_service_workers", False):
            if _set_webkit_feature(settings, "ServiceWorkers", False):
                self._devlog("service workers disabled (WebKit bug 239925)")
        if DEV_LOGGING:
            settings.set_enable_write_console_messages_to_stdout(True)

        context = self.webview.get_context()
        # Native per-origin notification grant — Notification.permission reads
        # "granted" from web-process start, including in workers, without
        # monkey-patching the API (rule 6)
        context.connect(
            "initialize-notification-permissions",
            lambda ctx: ctx.initialize_notification_permissions(
                [WebKit.SecurityOrigin.new_for_uri(WHATSAPP_URL)], []
            ),
        )
        context.set_spell_checking_enabled(True)
        context.set_spell_checking_languages(
            [l for l in GLib.get_language_names() if "." not in l and l != "C"]
        )

        # -- User scripts --
        content_manager = self.webview.get_user_content_manager()
        paste_js = PASTE_BRIDGE_JS.replace('%DEV%', 'true' if DEV_LOGGING else 'false')
        # TOP_FRAME only: the composer lives in the top frame, and an
        # ALL_FRAMES bridge posts one 'paste' per iframe — duplicate native
        # round-trips (playbook #30)
        content_manager.add_script(WebKit.UserScript(
            paste_js,
            WebKit.UserContentInjectedFrames.TOP_FRAME,
            WebKit.UserScriptInjectionTime.START,
            None, None,
        ))
        # Before any page script: the observer must see each media element
        # in the same task it is inserted, ahead of the resource-selection
        # task that builds the GStreamer pipeline.
        content_manager.add_script(WebKit.UserScript(
            MEDIA_PRELOAD_JS,
            WebKit.UserContentInjectedFrames.TOP_FRAME,
            WebKit.UserScriptInjectionTime.START,
            None, None,
        ))
        if DEV_LOGGING:
            content_manager.add_script(WebKit.UserScript(
                MEDIA_STATS_JS,
                WebKit.UserContentInjectedFrames.TOP_FRAME,
                WebKit.UserScriptInjectionTime.END,
                None, None,
            ))
        content_manager.register_script_message_handler("clipboardBridge")
        content_manager.connect(
            "script-message-received::clipboardBridge",
            self._on_paste_requested,
        )
        if MEDIA_CAPTURE_DIR:
            content_manager.add_script(WebKit.UserScript(
                MEDIA_CAPTURE_JS,
                WebKit.UserContentInjectedFrames.TOP_FRAME,
                WebKit.UserScriptInjectionTime.END,
                None, None,
            ))
            content_manager.register_script_message_handler("mediaCapture")
            content_manager.connect(
                "script-message-received::mediaCapture",
                self._on_media_captured,
            )

        # Filter WebKit's context menu down to spelling entries (playbook #32)
        self.webview.connect("context-menu", self._on_context_menu)
        # Watch title changes for unread badge
        self.webview.connect("notify::title", self._on_title_changed)
        # Allow notification and media permission requests
        self.webview.connect("permission-request", self._on_permission_request)
        # Permissions API must agree with Notification.permission
        self.webview.connect("query-permission-state", self._on_query_permission_state)
        # Forward web notifications to GNOME
        self.webview.connect("show-notification", self._on_show_notification)
        # Open external links in default browser
        self.webview.connect("decide-policy", self._on_decide_policy)
        # Intercept target="_blank" links
        self.webview.connect("create", self._on_create_new_window)
        # Recover from web-process crashes instead of showing a dead view
        self._last_crash_reload = 0.0
        self._web_process_crashes = 0
        self._web_fd_peak = -1
        self.webview.connect("web-process-terminated", self._on_web_process_terminated)
        self.webview.connect("notify::is-web-process-responsive", self._on_responsive_changed)
        self._hang_timer = 0
        self._web_process_hangs = 0
        self._load_retry_attempts = 0
        self._load_retry_pending = False
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("load-failed", self._on_load_failed)
        # GNOME 50 no longer auto-clears notifications when the app gains
        # focus — withdraw ours when the user comes back to the window
        self.connect("notify::is-active", self._on_active_changed)

        self.webview.set_vexpand(True)
        self.webview.set_hexpand(True)
        self.webview.set_zoom_level(_load_zoom())
        self.webview.load_uri(WHATSAPP_URL)

        # Zoom keyboard shortcuts (Ctrl+=/+, Ctrl+-, Ctrl+0)
        zoom_controller = Gtk.EventControllerKey()
        zoom_controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(zoom_controller)
        # Ctrl+scroll-wheel zoom (GNOME convention)
        scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        scroll_controller.connect("scroll", self._on_scroll)
        self.add_controller(scroll_controller)

        # -- Test hooks (F11/F12) — only in --test mode --
        if TEST_MODE:
            self._register_test_actions()

        # -- Layout: proper GNOME/libadwaita structure --
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="WhatsApp", subtitle=""))

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header)
        # Toast overlay hosts the in-window download indicator
        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(self.webview)
        toolbar_view.set_content(self._toast_overlay)

        # Hide the header bar during HTML5 fullscreen (video calls, media
        # viewer) — otherwise it draws over the fullscreen content
        self.webview.connect(
            "enter-fullscreen",
            lambda *_: (toolbar_view.set_reveal_top_bars(False), False)[1],
        )
        self.webview.connect(
            "leave-fullscreen",
            lambda *_: (toolbar_view.set_reveal_top_bars(True), False)[1],
        )

        self.set_content(toolbar_view)

    # -- Zoom controls --

    def _on_key_pressed(self, _controller, keyval, _keycode, state):
        if not (state & Gdk.ModifierType.CONTROL_MASK):
            return False
        if keyval in (Gdk.KEY_equal, Gdk.KEY_plus, Gdk.KEY_KP_Add):
            self._adjust_zoom(ZOOM_STEP)
            return True
        if keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._adjust_zoom(-ZOOM_STEP)
            return True
        if keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self.webview.set_zoom_level(DEFAULT_ZOOM)
            _save_zoom(DEFAULT_ZOOM)
            return True
        return False

    def _adjust_zoom(self, delta):
        level = self.webview.get_zoom_level() + delta
        level = max(MIN_ZOOM, min(MAX_ZOOM, level))
        self.webview.set_zoom_level(level)
        _save_zoom(level)

    def _on_scroll(self, controller, _dx, dy):
        state = controller.get_current_event_state()
        if state & Gdk.ModifierType.CONTROL_MASK:
            self._adjust_zoom(-ZOOM_STEP if dy > 0 else ZOOM_STEP)
            return True
        return False

    # -- Test hooks (F11 = command, F12 = dump state) --

    def _register_test_actions(self):
        sc = Gtk.ShortcutController()
        sc.set_scope(Gtk.ShortcutScope.GLOBAL)

        # F11 — read command from file and execute
        sc.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("F11"),
            action=Gtk.CallbackAction.new(self._on_test_command),
        ))
        # F12 — dump current state to file
        sc.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string("F12"),
            action=Gtk.CallbackAction.new(self._on_dump_state),
        ))
        self.add_controller(sc)
        self._devlog("test hooks registered (F11/F12)")

    def _on_test_command(self, _widget=None, _args=None):
        try:
            with open(TEST_INPUT_FILE) as f:
                lines = f.read().strip().splitlines()
        except OSError:
            self._devlog("test-command: no input file")
            return True
        if not lines:
            return True
        cmd = lines[0].strip()
        data = lines[1] if len(lines) > 1 else ""
        self._devlog(f"test-command: {cmd} {data[:80]}")

        if cmd == "navigate":
            self.webview.load_uri(data)
        elif cmd == "navigate-js":
            js = f"window.location.assign({json.dumps(data)});"
            self.webview.evaluate_javascript(js, -1, None, None, None, None, None)
        elif cmd == "js":
            self.webview.evaluate_javascript(data, -1, None, None, None, None, None)
        elif cmd == "paste":
            self._on_paste_requested(None, None)
        elif cmd == "seed-cache":
            seed_dir = DATA_DIR + "/cache/CacheStorage"
            os.makedirs(seed_dir, exist_ok=True)
            with open(seed_dir + "/seed.bin", "wb") as f:
                f.write(b"\0" * 4096)
        elif cmd == "check-cache":
            self._check_cache_storage_size()
        elif cmd == "fd-watch":
            # Key input round-trips through the web process, so F12 stalls
            # while it is saturated (a GIF grid); this samples on a timer
            # and writes to its own file instead.
            GLib.timeout_add(500, self._fd_watch_tick)
        return True

    def _fd_watch_tick(self):
        fds, limit = _web_process_fd_stats()
        self._web_fd_peak = max(self._web_fd_peak, fds)
        tmp = TEST_FDWATCH_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(
                f"title={self.webview.get_title() or ''}\n"
                f"web_fds={fds}\n"
                f"web_fd_peak={self._web_fd_peak}\n"
                f"web_fd_limit={limit}\n"
                f"web_crashes={self._web_process_crashes}\n"
                f"web_hangs={self._web_process_hangs}\n"
            )
        os.replace(tmp, TEST_FDWATCH_FILE)
        return True

    def _on_dump_state(self, _widget=None, _args=None):
        title = self.webview.get_title() or ""
        uri = self.webview.get_uri() or ""
        loading = self.webview.is_loading()
        zoom = self.webview.get_zoom_level()
        ua = self.webview.get_settings().get_user_agent()
        dl_dir = _download_dir()
        dl_files = sorted(os.listdir(dl_dir)) if os.path.isdir(dl_dir) else []
        web_fds, web_fd_limit = _web_process_fd_stats()

        state = (
            f"title={title}\n"
            f"uri={uri}\n"
            f"loading={loading}\n"
            f"zoom={zoom}\n"
            f"ua={ua}\n"
            f"dl_dir={dl_dir}\n"
            f"dl_files={','.join(dl_files)}\n"
            f"dl_active={len(self._downloads)}\n"
            f"dl_dupes={self._download_dupes}\n"
            f"cache_clears={self._cache_clears}\n"
            f"web_fds={web_fds}\n"
            f"web_fd_limit={web_fd_limit}\n"
            f"web_crashes={self._web_process_crashes}\n"
            f"web_hangs={self._web_process_hangs}\n"
            f"mem_limit_mb={self._memory_limit_mb}\n"
        )
        # Atomic write so the e2e harness never reads a half-written dump
        # (playbook #31)
        tmp = TEST_STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(state)
        os.replace(tmp, TEST_STATE_FILE)
        self._devlog(f"state dumped to {TEST_STATE_FILE}")
        return True

    # -- Clipboard file bridge --

    @staticmethod
    def _devlog(msg):
        # stderr: alongside WebKit's console output, and captured by the e2e
        # harness (stdout is not) so test failures include the app's log
        if DEV_LOGGING:
            print(f"[paste] {msg}", file=sys.stderr, flush=True)

    def _on_media_captured(self, _content_manager, value):
        """--dev + WHATSAPP_CAPTURE_MEDIA_DIR: write a blob: media file the
        page loaded to the capture directory, named by content hash."""
        try:
            msg = json.loads(value.to_string())
            data = base64.b64decode(msg["data"])
            kind = str(msg.get("type", ""))
        except (ValueError, KeyError, TypeError) as e:
            self._devlog(f"[capture] bad message: {e}")
            return
        try:
            os.makedirs(MEDIA_CAPTURE_DIR, exist_ok=True)
            used = sum(e.stat().st_size for e in os.scandir(MEDIA_CAPTURE_DIR) if e.is_file())
            if used + len(data) > MEDIA_CAPTURE_MAX_BYTES:
                self._devlog(f"[capture] directory full ({used} bytes) — skipped {kind}")
                return
            ext = {"video/mp4": "mp4", "video/webm": "webm", "audio/ogg": "ogg",
                   "audio/mpeg": "mp3", "audio/mp4": "m4a"}.get(kind, "bin")
            name = f"{msg.get('tag', 'media')}-{hashlib.sha1(data).hexdigest()[:10]}.{ext}"
            path = os.path.join(MEDIA_CAPTURE_DIR, name)
            if not os.path.exists(path):
                with open(path, "wb") as f:
                    f.write(data)
            self._devlog(f"[capture] {path} ({len(data)} bytes, {kind})")
        except OSError as e:
            self._devlog(f"[capture] write failed: {e}")

    def _on_paste_requested(self, _content_manager, _message):
        clipboard = self.get_clipboard()
        formats = clipboard.get_formats()
        mime_types = formats.get_mime_types() or []
        self._devlog(f"clipboard mimes: {mime_types}")

        if any(m.startswith("image/") for m in mime_types):
            self._devlog("trying texture read")
            clipboard.read_texture_async(None, self._on_clipboard_texture, None)
        elif "text/uri-list" in mime_types:
            # The GNOME portal silently blocks read_text_async for file
            # clipboards — read the uri-list stream directly
            self._devlog("trying URI list read")
            clipboard.read_async(
                ["text/uri-list"], GLib.PRIORITY_DEFAULT, None,
                self._on_clipboard_uri_stream, None,
            )
        elif "text/plain" in mime_types or "text/plain;charset=utf-8" in mime_types:
            self._devlog("trying text read")
            clipboard.read_text_async(None, self._on_clipboard_text, None)
        else:
            self._devlog("no usable format")
            self._inject_failed()

    def _on_clipboard_uri_stream(self, clipboard, result, _user_data):
        try:
            stream, mime = clipboard.read_finish(result)
            data = stream.read_bytes(65536, None)
            text = data.get_data().decode("utf-8", errors="replace").strip()
            stream.close(None)
            self._process_uri_text(text)
        except Exception:
            self._inject_failed()

    def _process_uri_text(self, text):
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#"):
                continue
            if line.startswith("file://"):
                path = unquote(urlparse(line).path)
            elif line.startswith("/"):
                path = line
            else:
                continue
            if os.path.isfile(path):
                self._inject_file(path)
                return
        self._inject_failed()

    def _on_clipboard_texture(self, clipboard, result, _user_data):
        try:
            texture = clipboard.read_texture_finish(result)
        except GLib.Error as e:
            self._devlog(f"texture failed: {e}, falling back to text")
            clipboard.read_text_async(None, self._on_clipboard_text, None)
            return
        if texture is None:
            self._devlog("texture is None")
            self._inject_failed()
            return
        self._devlog(f"got texture {texture.get_width()}x{texture.get_height()}")
        self._send_texture(texture)

    def _on_clipboard_text(self, clipboard, result, _user_data):
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error as e:
            self._devlog(f"text read failed: {e}")
            self._inject_failed()
            return
        if not text:
            self._devlog("text is empty")
            self._inject_failed()
            return
        self._devlog(f"clipboard text: {text[:200]!r}")
        self._process_uri_text(text)

    # Mime type map for supported file extensions
    MIME_TYPES = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
        ".mp4": "video/mp4", ".mov": "video/quicktime", ".avi": "video/x-msvideo",
        ".mkv": "video/x-matroska", ".3gp": "video/3gpp",
        ".pdf": "application/pdf",
        ".doc": "application/msword", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xls": "application/vnd.ms-excel", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".ppt": "application/vnd.ms-powerpoint", ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".txt": "text/plain", ".zip": "application/zip", ".rar": "application/x-rar-compressed",
        ".apk": "application/vnd.android.package-archive",
        ".ogg": "audio/ogg", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".opus": "audio/opus",
    }

    MAX_PASTE_BYTES = 50 * 1024 * 1024

    def _inject_file(self, path):
        try:
            if os.path.getsize(path) > self.MAX_PASTE_BYTES:
                # The JS side already swallowed the paste — tell the user why
                # nothing appeared
                app = self.get_application()
                if app:
                    notif = Gio.Notification.new("File too large to paste")
                    notif.set_body(
                        f"{os.path.basename(path)} exceeds 50 MB — drag and drop it instead"
                    )
                    app.send_notification(None, notif)
                self._inject_failed()
                return
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            self._inject_failed()
            return
        b64 = base64.b64encode(data).decode("ascii")
        ext = os.path.splitext(path)[1].lower()
        mime = self.MIME_TYPES.get(ext, "application/octet-stream")
        filename = os.path.basename(path)
        self._devlog(f"injecting file ({len(data)} bytes, {mime}, {filename})")
        # json.dumps guards against quotes/backslashes in filenames
        js = f"window._injectClipboardFile('{b64}', {json.dumps(mime)}, {json.dumps(filename)});"
        self.webview.evaluate_javascript(js, -1, None, None, None, None, None)

    def _send_texture(self, texture):
        png_bytes = texture.save_to_png_bytes()
        b64 = base64.b64encode(png_bytes.get_data()).decode("ascii")
        self._devlog(f"injecting texture ({len(png_bytes.get_data())} bytes)")
        js = f"window._injectClipboardFile('{b64}', 'image/png', 'clipboard.png');"
        self.webview.evaluate_javascript(js, -1, None, None, None, None, None)

    def _inject_failed(self):
        self.webview.evaluate_javascript(
            "window._injectClipboardImageFailed();",
            -1, None, None, None, None, None,
        )

    # -- Title / badge --

    def _on_title_changed(self, webview, _pspec):
        title = webview.get_title() or ""
        # Anchored: WhatsApp sets "(N) WhatsApp" for unreads; a "(3)" inside
        # a group/chat name must not become a badge count
        match = re.match(r"\((\d+)\)", title)
        count = int(match.group(1)) if match else 0
        app = self.get_application()
        if app:
            app.update_badge(count)

    # -- Context menu --

    # Spelling entries WebKit builds when right-clicking a misspelled word
    SPELLING_ACTIONS = (
        WebKit.ContextMenuAction.SPELLING_GUESS,
        WebKit.ContextMenuAction.NO_GUESSES_FOUND,
        WebKit.ContextMenuAction.IGNORE_SPELLING,
        WebKit.ContextMenuAction.LEARN_SPELLING,
        WebKit.ContextMenuAction.IGNORE_GRAMMAR,
    )

    def _on_context_menu(self, _webview, context_menu, _hit_test_result):
        """Hide WebKit's menu so WhatsApp's own right-click menus work, but
        keep it when it carries spelling suggestions — stripped down to just
        those, so no browser chrome leaks into the app.

        Returning True suppresses the menu; False shows what we left in it.
        """
        items = context_menu.get_items()
        spelling = [i for i in items
                    if i.get_stock_action() in self.SPELLING_ACTIONS]
        if not spelling:
            return True
        for item in items:
            if item not in spelling:
                context_menu.remove(item)
        return False

    # -- Permissions --

    @staticmethod
    def _on_permission_request(_webview, request):
        """Auto-grant notification, media, and clipboard permissions."""
        if isinstance(
            request,
            (
                WebKit.NotificationPermissionRequest,
                WebKit.MediaKeySystemPermissionRequest,
                WebKit.UserMediaPermissionRequest,
                # enumerateDevices(): without it WebKit hands the page one
                # unnamed placeholder per kind and no speakers, so the site's
                # call settings cannot pick a microphone, camera or output
                WebKit.DeviceInfoPermissionRequest,
            ),
        ):
            request.allow()
            return True
        if hasattr(WebKit, "ClipboardPermissionRequest") and isinstance(
            request, WebKit.ClipboardPermissionRequest
        ):
            request.allow()
            return True
        return False

    @staticmethod
    def _on_query_permission_state(_webview, query):
        if query.get_name() == "notifications":
            query.finish(WebKit.PermissionState.GRANTED)
            return True
        # Unhandled queries finish as PROMPT — correct for camera/mic/etc.
        return False

    # -- Notifications --

    def _on_show_notification(self, _webview, notification):
        """Forward web notifications to GNOME desktop notifications.

        Clicking the GNOME notification relays back to WebKit's clicked()
        so WhatsApp's own onclick handler jumps to the right chat.
        Same-tag notifications replace each other instead of stacking.
        """
        app = self.get_application()
        if not app:
            return False
        gnome_notif = Gio.Notification.new(notification.get_title() or "WhatsApp")
        body = notification.get_body()
        if body:
            gnome_notif.set_body(body)
        nid = notification.get_id()
        gnome_notif.set_default_action_and_target(
            "app.notification-clicked", GLib.Variant("t", nid)
        )
        app.track_web_notification(notification)
        app.send_notification(app.web_notification_tag(notification), gnome_notif)
        return True

    def _on_active_changed(self, _window, _pspec):
        if self.is_active():
            app = self.get_application()
            if app:
                app.clear_web_notifications()

    def _on_web_process_terminated(self, webview, reason):
        self._devlog(f"web process terminated: {reason}")
        now = time.monotonic()
        # A hang kill is deliberate and one-off: always reload, or the
        # window is left on a dead page.
        if reason == WebKit.WebProcessTerminationReason.TERMINATED_BY_API:
            self._last_crash_reload = now
            webview.reload()
            return
        self._web_process_crashes += 1
        if now - self._last_crash_reload > 10:
            self._last_crash_reload = now
            webview.reload()

    # -- Hang recovery --
    # A frozen window that never comes back by itself: the web process's
    # main thread parked on a futex, zero CPU, every GStreamer thread idle.
    # Two sites found with gdb (2026-11-10), both GStreamer state changes
    # made synchronously on WebKit's main thread: (1) autoaudiosink's
    # fallthrough into openalsink → pipewire-alsa when PulseAudio is
    # unreachable (fixed by the sink ranks at the top of the file); (2) a
    # BUFFERING-triggered pause taking the video sink's preroll lock while
    # the sink's streaming thread holds it in triggerRepaint(), waiting for
    # the main thread to draw — only in WebKit's non-accelerated compositing
    # path (the headless cage), never on the desktop. Kept as insurance:
    # WebKit flags the process unresponsive once a ping (sent with input
    # events) goes unanswered; if it stays that way, kill it so the crash
    # path reloads.

    HANG_KILL_SECONDS = 15

    def _on_responsive_changed(self, webview, _pspec):
        if webview.get_is_web_process_responsive():
            if self._hang_timer:
                GLib.source_remove(self._hang_timer)
                self._hang_timer = 0
        elif not self._hang_timer:
            self._devlog("web process unresponsive")
            self._hang_timer = GLib.timeout_add_seconds(
                self.HANG_KILL_SECONDS, self._kill_hung_web_process)

    def _kill_hung_web_process(self):
        self._hang_timer = 0
        if not self.webview.get_is_web_process_responsive():
            if _web_process_traced():
                # gdb has it stopped (debug-live.sh --trace: symbol loading,
                # or the crash dump we are after) — look again later instead.
                self._devlog("web process unresponsive under a debugger — not killing")
                self._hang_timer = GLib.timeout_add_seconds(
                    self.HANG_KILL_SECONDS, self._kill_hung_web_process)
                return False
            self._devlog(f"web process hung {self.HANG_KILL_SECONDS}s — terminating")
            self._web_process_hangs += 1
            self.webview.terminate_web_process()
        return False

    def _on_load_changed(self, _webview, event):
        if event == WebKit.LoadEvent.FINISHED:
            self._load_retry_attempts = 0

    # -- Load-failure recovery --
    # When the network process dies mid-load (or the web process cannot get a
    # connection to it), the web process fails the load internally: WebKit
    # logs "WebKit encountered an internal error" and shows its error page,
    # which otherwise sits there forever — the process respawns within
    # seconds, so a short-delay retry lands. First seen on every launch once
    # the production profile's CacheStorage reached 9.2 GB (2026-09-18).

    def _on_load_failed(self, _webview, _event, failing_uri, error):
        # Deliberate interruptions are not failures: a policy change is how
        # every download navigation ends, and CANCELLED is a replaced load.
        if error.matches(WebKit.policy_error_quark(),
                         WebKit.PolicyError.FRAME_LOAD_INTERRUPTED_BY_POLICY_CHANGE):
            return False
        if error.matches(WebKit.network_error_quark(),
                         WebKit.NetworkError.CANCELLED):
            return False
        host = urlparse(failing_uri or "").hostname or ""
        if not self._is_allowed_domain(host):
            return False
        if self._load_retry_pending or self._load_retry_attempts >= 3:
            return False  # persistent failure — let WebKit's error page show
        self._load_retry_attempts += 1
        self._load_retry_pending = True
        self._devlog(
            f"load failed ({error.message}), retry "
            f"{self._load_retry_attempts}/3: {failing_uri[:100]}"
        )
        GLib.timeout_add_seconds(3, self._retry_failed_load, failing_uri)
        return True  # suppress the error page while the retry is pending

    def _retry_failed_load(self, failing_uri):
        self._load_retry_pending = False
        if not self.webview.is_loading():
            self.webview.load_uri(failing_uri)
        return False

    # -- CacheStorage cap --
    # The DOM Cache (service-worker CacheStorage) grows without bound; at
    # 9.2 GB / 65k files the network process failed every load at boot. It
    # is a cache — clearing is always safe, the page refills it. Sized in a
    # thread shortly after startup; cleared through the data manager so the
    # network process stays consistent.

    CACHE_STORAGE_CAP = int(os.environ.get("WHATSAPP_CACHE_CAP", 2 * 1024**3))

    def _check_cache_storage_size(self):
        def worker():
            total = 0
            for dirpath, _dirs, files in os.walk(DATA_DIR + "/cache/CacheStorage"):
                for name in files:
                    try:
                        total += os.stat(os.path.join(dirpath, name)).st_size
                    except OSError:
                        continue
                if total > self.CACHE_STORAGE_CAP:
                    GLib.idle_add(self._clear_cache_storage, total)
                    return
        threading.Thread(target=worker, daemon=True).start()
        return False

    def _clear_cache_storage(self, total):
        self._devlog(f"CacheStorage at {total} bytes — clearing")
        manager = self._network_session.get_website_data_manager()
        # Flags value passed bare — a list raises TypeError in PyGObject
        manager.clear(WebKit.WebsiteDataTypes.DOM_CACHE, 0, None, None)
        # Counted after the call so the e2e cap test fails if clear() raises
        self._cache_clears += 1
        return False

    # -- Downloads --

    def _on_download_started(self, _session, download):
        request = download.get_request()
        uri = (request.get_uri() if request else None) or ""
        self._devlog(f"download started: {uri[:100]}")
        if uri and any(self._download_uri(d) == uri for d in self._downloads):
            # A second click on a link that is already downloading. Without
            # this guard every click saves another copy as "name (2).ext".
            self._devlog("duplicate download suppressed")
            self._download_dupes += 1
            download.cancel()
            self._flag_duplicate_download(uri)
            return
        download.connect("decide-destination", self._on_download_decide_dest, _download_dir())
        download.connect("created-destination", self._on_download_created_dest)
        download.connect("received-data", self._on_download_progress)
        download.connect("finished", self._on_download_finished)
        download.connect("failed", self._on_download_failed)
        self._add_download_row(download, uri)

    # -- Download indicator --
    # A persistent in-window toast lists every download in flight with a
    # progress bar and a cancel button. Without it nothing shows that a click
    # did anything until the completion notification, so a big file gets
    # clicked — and saved — several times over.

    @staticmethod
    def _download_uri(download):
        request = download.get_request()
        return (request.get_uri() if request else None) or ""

    def _add_download_row(self, download, uri):
        name = os.path.basename(urlparse(uri).path) or "File"
        label = Gtk.Label(label=name, xalign=0, max_width_chars=48,
                          ellipsize=Pango.EllipsizeMode.MIDDLE)
        bar = Gtk.ProgressBar(show_text=True, text="Starting…")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        text.append(label)
        text.append(bar)
        cancel = Gtk.Button(icon_name="process-stop-symbolic", tooltip_text="Cancel download")
        cancel.add_css_class("flat")
        cancel.connect("clicked", self._on_download_cancel_clicked, download)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.append(text)
        row.append(cancel)
        download._ui = (label, bar)
        download._last_ui_update = 0.0
        self._downloads[download] = row
        self._show_download_toast()

    def _remove_download_row(self, download):
        row = self._downloads.pop(download, None)
        if row is None:
            return
        if self._download_box is not None and row.get_parent() is self._download_box:
            self._download_box.remove(row)
        if not self._downloads and self._download_toast is not None:
            self._download_toast.dismiss()

    def _show_download_toast(self):
        if self._download_toast is not None:
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        heading = Gtk.Label(label="Downloads", xalign=0)
        heading.add_css_class("heading")
        box.append(heading)
        for row in self._downloads.values():
            box.append(row)
        toast = Adw.Toast(timeout=0)  # stays until every download is done
        toast.set_custom_title(box)
        toast.connect("dismissed", self._on_download_toast_dismissed)
        self._download_toast = toast
        self._download_box = box
        self._toast_overlay.add_toast(toast)

    def _on_download_toast_dismissed(self, _toast):
        # Rows must be parentless before a later toast can adopt them again
        if self._download_box is not None:
            for row in self._downloads.values():
                if row.get_parent() is self._download_box:
                    self._download_box.remove(row)
        self._download_toast = None
        self._download_box = None

    def _flag_duplicate_download(self, uri):
        """Show that the repeat click was ignored: re-surface the toast and
        mark the matching row for a few seconds."""
        for download in self._downloads:
            if self._download_uri(download) != uri:
                continue
            label, _bar = download._ui
            base = label.get_label()
            suffix = " — already downloading"
            if not base.endswith(suffix):
                label.set_label(base + suffix)
                GLib.timeout_add(3000, lambda: (label.set_label(base), False)[1])
            break
        self._show_download_toast()

    def _on_download_cancel_clicked(self, _button, download):
        download._cancelled = True
        download.cancel()

    def _on_download_created_dest(self, download, destination):
        label, _bar = download._ui
        label.set_label(os.path.basename(destination))

    def _on_download_progress(self, download, _length):
        now = time.monotonic()
        if now - download._last_ui_update < 0.1:
            return  # received-data fires per chunk; 10 Hz is plenty for a bar
        download._last_ui_update = now
        _label, bar = download._ui
        received = download.get_received_data_length()
        response = download.get_response()
        total = response.get_content_length() if response else 0
        if total > 0:
            frac = min(received / total, 1.0)
            bar.set_fraction(frac)
            bar.set_text(f"{GLib.format_size(received)} of {GLib.format_size(total)}"
                         f" · {int(frac * 100)}%")
        else:
            bar.pulse()
            bar.set_text(GLib.format_size(received))

    def _on_show_download_clicked(self, _toast, dest):
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(dest))
        launcher.open_containing_folder(self, None, self._on_show_download_done)

    def _on_show_download_done(self, launcher, result):
        try:
            launcher.open_containing_folder_finish(result)
        except GLib.Error as e:
            self._devlog(f"open containing folder failed: {e.message}")

    # WhatsApp blob: downloads often arrive with no file extension — map the
    # response MIME to one (preferred names first, mimetypes as fallback).
    # Generic MIMEs are left alone: a wrong guess is worse than none.
    _MIME_EXT = {
        "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
        "image/gif": ".gif", "video/mp4": ".mp4", "audio/ogg": ".ogg",
        "audio/mpeg": ".mp3", "application/pdf": ".pdf",
    }
    _GENERIC_MIMES = ("application/octet-stream", "binary/octet-stream", "")

    @classmethod
    def _guess_extension(cls, download):
        response = download.get_response()
        mime = (response.get_mime_type() or "") if response else ""
        mime = mime.split(";")[0].strip().lower()
        if mime in cls._GENERIC_MIMES:
            return ""
        return cls._MIME_EXT.get(mime) or mimetypes.guess_extension(mime) or ""

    @classmethod
    def _on_download_decide_dest(cls, download, suggested_filename, dl_dir):
        os.makedirs(dl_dir, exist_ok=True)
        base, ext = os.path.splitext(suggested_filename or "file")
        if not ext:
            ext = cls._guess_extension(download)
        dest = os.path.join(dl_dir, base + ext)
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(dl_dir, f"{base} ({n}){ext}")
            n += 1
        download.set_destination(dest)
        return True

    def _on_download_finished(self, download):
        # WebKitDownload emits finished after failed too — don't double-notify
        if getattr(download, "_failed", False):
            return
        self._remove_download_row(download)
        dest = download.get_destination() or ""
        filename = os.path.basename(dest) if dest else "File"
        self._devlog(f"download finished: {filename}")
        app = self.get_application()
        if app:
            notif = Gio.Notification.new("Download complete")
            notif.set_body(filename)
            # No explicit default action — GNotification falls back to
            # activating the app, which presents the window
            app.send_notification(None, notif)
        # HIGH priority shows at once, parking the progress toast meanwhile
        toast = Adw.Toast(title=f"Downloaded {filename}", timeout=6,
                          priority=Adw.ToastPriority.HIGH)
        if dest:
            toast.set_button_label("Show in Files")
            toast.connect("button-clicked", self._on_show_download_clicked, dest)
        self._toast_overlay.add_toast(toast)

    def _on_download_failed(self, download, error):
        download._failed = True
        self._remove_download_row(download)
        if getattr(download, "_cancelled", False):
            self._devlog("download cancelled")
            self._toast_overlay.add_toast(Adw.Toast(
                title="Download cancelled", timeout=3, priority=Adw.ToastPriority.HIGH))
            return
        self._devlog(f"download failed: {error}")
        app = self.get_application()
        if app:
            notif = Gio.Notification.new("Download failed")
            notif.set_body(str(error))
            app.send_notification(None, notif)
        self._toast_overlay.add_toast(Adw.Toast(
            title=f"Download failed: {error.message}", timeout=6,
            priority=Adw.ToastPriority.HIGH))

    # -- New window requests (target="_blank") --

    def _on_create_new_window(self, _webview, nav_action):
        """Handle window.open / target="_blank".

        External links go to the system browser. In-scope URIs get a real
        related-view popup: it shares our web process and session and keeps
        window.opener/postMessage alive. WebKit loads the URI into the
        returned view itself; calling load_uri here would sever the opener.
        """
        req = nav_action.get_request()
        uri = req.get_uri() if req else None
        if uri and uri.startswith(("http://", "https://")):
            host = urlparse(uri).hostname or ""
            if not self._is_allowed_domain(host):
                Gio.AppInfo.launch_default_for_uri(uri, None)
                return None

        popup = WebKit.WebView(related_view=self.webview)
        popup.set_settings(self.webview.get_settings())
        popup.connect("decide-policy", self._on_decide_policy)
        popup.connect("permission-request", self._on_permission_request)
        popup.connect("create", self._on_create_new_window)

        win = Adw.Window(
            transient_for=self,
            default_width=500,
            default_height=650,
            title="WhatsApp",
        )
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())
        toolbar_view.set_content(popup)
        win.set_content(toolbar_view)

        popup.connect("ready-to-show", lambda *_: win.present())
        popup.connect("close", lambda *_: win.close())
        return popup

    # -- Navigation policy --

    @staticmethod
    def _is_allowed_domain(host):
        """Dot-boundary matching: "whatsapp.com" matches whatsapp.com and
        web.whatsapp.com, never evilwhatsapp.com."""
        return any(
            host == d or host.endswith("." + d)
            for d in WHATSAPP_DOMAINS
        )

    def _on_decide_policy(self, _webview, decision, decision_type):
        """Keep app flows in-app; hand explicit external link-clicks to the browser.

        Redirect chains and form submissions always stay in-app — only a
        deliberate user click on an out-of-scope link leaves for the system
        browser.
        """
        if decision_type == WebKit.PolicyDecisionType.RESPONSE:
            # Cross-origin <a download> is ignored by WebCore, so file links
            # arrive as plain navigations — catch Content-Disposition: attachment
            headers = decision.get_response().get_http_headers()
            is_attachment = False
            if headers:
                ok, disp, _params = headers.get_content_disposition()
                is_attachment = ok and (disp or "").lower() == "attachment"
            if decision.is_main_frame_main_resource() and (
                    not decision.is_mime_type_supported() or is_attachment):
                self._devlog(f"download detected: {decision.get_response().get_uri()[:100]}")
                decision.download()
                return True
            decision.use()
            return True
        if decision_type != WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            decision.use()
            return True

        nav = decision.get_navigation_action()
        uri = nav.get_request().get_uri() or ""
        host = urlparse(uri).hostname or ""

        if self._is_allowed_domain(host):
            decision.use()
            return True
        # blob:/data:/about: are internal (media playback, popup bootstrap)
        if uri.startswith(("blob:", "data:", "about:")):
            decision.use()
            return True

        if uri.startswith(("https://", "http://")):
            # Only a genuine link click leaves the app. Redirect hops keep the
            # original navigation type, so is_redirect() must gate too — else
            # the first hop of a chain started by a click escapes to the
            # browser. FORM_SUBMITTED and OTHER (JS) always stay.
            if (nav.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED
                    and nav.is_user_gesture()
                    and not nav.is_redirect()):
                decision.ignore()
                Gio.AppInfo.launch_default_for_uri(uri, None)
                return True
            decision.use()
            return True

        # Non-web scheme (mailto:, tel:, ...) → system handler. WebKit's
        # default use() would commit an error page over the app.
        decision.ignore()
        scheme = urlparse(uri).scheme
        if scheme and scheme != "file":
            try:
                Gio.AppInfo.launch_default_for_uri(uri, None)
            except GLib.Error:
                pass  # no handler registered for this scheme
        return True


class WhatsAppApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._dbus_connection = None
        self._badge_count = 0
        self._web_notifications = {}

    def do_startup(self):
        Adw.Application.do_startup(self)
        try:
            self._dbus_connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error:
            # No session bus (e.g. headless test harness) — badge disabled
            self._dbus_connection = None
        action = Gio.SimpleAction.new("notification-clicked", GLib.VariantType.new("t"))
        action.connect("activate", self._on_notification_clicked)
        self.add_action(action)

    # -- Web notification click-through --

    def track_web_notification(self, notification):
        nid = notification.get_id()
        if nid not in self._web_notifications:
            notification.connect("closed", self._on_web_notification_closed)
        self._web_notifications[nid] = notification
        # Bound the map in case a notification never closes
        while len(self._web_notifications) > 100:
            old_id = next(iter(self._web_notifications))
            del self._web_notifications[old_id]

    @staticmethod
    def web_notification_tag(notification):
        return "web-" + (notification.get_tag() or str(notification.get_id()))

    def _on_web_notification_closed(self, notification):
        self.withdraw_notification(self.web_notification_tag(notification))
        self._web_notifications.pop(notification.get_id(), None)

    def clear_web_notifications(self):
        """Withdraw every outstanding web notification (window regained focus).

        close() fires each notification's closed signal, which withdraws the
        GNOME notification and drops it from the map.
        """
        for notification in list(self._web_notifications.values()):
            notification.close()

    def _on_notification_clicked(self, _action, param):
        notification = self._web_notifications.pop(param.get_uint64(), None)
        if notification:
            # Fires WhatsApp's own onclick → navigates to the chat
            notification.clicked()
        win = self.props.active_window
        if win:
            win.present()

    def update_badge(self, count):
        if count == self._badge_count or not self._dbus_connection:
            return
        self._badge_count = count
        self._dbus_connection.emit_signal(
            None,
            "/com/local/WhatsApp",
            "com.canonical.Unity.LauncherEntry",
            "Update",
            GLib.Variant("(sa{sv})", (
                "application://com.local.WhatsApp.desktop",
                {
                    "count": GLib.Variant("x", count),
                    "count-visible": GLib.Variant("b", count > 0),
                },
            )),
        )

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = WhatsAppWindow(application=self)
        win.present()


def main():
    app = WhatsAppApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
