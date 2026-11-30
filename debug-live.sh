#!/bin/bash
# Launch WhatsApp on the live session with full diagnostics, for bugs that
# need the real profile (logged-in, real media) and so can't be reproduced
# headlessly. Everything lands in one log; /tmp/wa-dev.log points at the latest.
#
#   ./debug-live.sh            start (refuses if an instance is running)
#   ./debug-live.sh --restart  stop the running instance first
#   ./debug-live.sh --trace    also keep gdb attached to the web process so a
#                              crash (the glibc heap aborts) leaves a
#                              symbolised backtrace in /tmp/wa-gdb.txt
#   ./debug-live.sh --capture  also copy every blob: video/audio the page
#                              loads to /tmp/wa-media-<stamp>/ (content-hash
#                              names), to examine a failing file with
#                              ffprobe / gst-launch outside the browser
#
# --dev                 page console + the app's own [paste] decision log +
#                       the [media] playback-health line every 4 s
# GST_DEBUG=2,...       GStreamer errors/warnings; pulse:4 shows whether the
#                       sandboxed web process reaches PulseAudio (the only
#                       audio server WebKit's sandbox exposes);
#                       webkitmediaplayer:4 shows sink choice and buffering
# WEBKIT_DEBUG          WebKit's Media and MemoryPressure log channels. These
#                       go to the journal, not to the log file:
#                           journalctl _COMM=WebKitWebProcess -S -1h
#                       (only the Media channel is also mirrored to the page
#                       console, as "CONSOLE MEDIA LOG" lines in the log)
#
# --trace mechanics: WebKit's bwrap sandbox keeps the web process in its own
# pid namespace, but ptrace from the host still works once the target calls
# prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY) — a five-line LD_PRELOAD helper,
# compiled here into /tmp/wa-trace. The sandbox binds the parent directory of
# GST_DEBUG_DUMP_DOT_DIR read-write, which is how the helper becomes visible
# inside it (the "cannot be preloaded" errors in the log come from the D-Bus
# proxy sandboxes, which don't bind it; harmless). The attach runs detached,
# in two steps, so the app never stalls: first the debug symbols of every
# library the process has mapped are fetched from debuginfod into
# ~/.cache/debuginfod_client while the process keeps running (gdb doing that
# after attaching froze WhatsApp for minutes on 2026-11-10), then gdb attaches
# with auto-solib-add off, which stops the process only for as long as it
# takes to read the main executable's symbols. Routine signals pass through;
# a crash stops gdb, which then loads the library symbols, dumps every thread
# and exits — the window freezes for those seconds before WebKit sees the
# crash and the app reloads. whatsapp.py's hang watchdog leaves a traced
# process alone (TracerPid check), so it cannot kill the capture.

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TRACE_DIR=/tmp/wa-trace
RESTART=0
TRACE=0
CAPTURE=0
ATTACH=""
for arg in "$@"; do
    case "$arg" in
        --restart) RESTART=1 ;;
        --trace) TRACE=1 ;;
        --capture) CAPTURE=1 ;;
        --attach=*) ATTACH="${arg#--attach=}" ;;  # internal: the detached attach step
        *) echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

attach_gdb() {
    local stamp=$1 gdblog="/tmp/wa-gdb-$1.txt" web="" nweb=0 w n f bid fetched=0 known=0
    export DEBUGINFOD_URLS=https://debuginfod.ubuntu.com
    # The page's web process is the one with the most threads once the site
    # has booted; the other is WebKit's idle prewarmed process.
    sleep 12
    for w in $(pgrep -x WebKitWebProces); do
        tr '\0' '\n' < "/proc/$w/environ" 2>/dev/null | grep -q "^LD_PRELOAD=$TRACE_DIR/libptracer.so" || continue
        n=$(ls "/proc/$w/task" 2>/dev/null | wc -l)
        [ "$n" -gt "$nweb" ] && { web=$w; nweb=$n; }
    done
    if [ -z "$web" ]; then
        echo "trace: no web process found — gdb not attached"
        return 0
    fi
    cp "/proc/$web/maps" "/tmp/wa-gdb-$stamp.maps" 2>/dev/null || true
    # Pre-fetch symbols for every mapped ELF whose build-id is not cached
    # yet. A gdb "file" on the library is what triggers the debuginfod
    # download (debuginfod-find is not installed on Ubuntu by default).
    for f in $(awk '$6 ~ /^\// {print $6}' "/proc/$web/maps" | sort -u); do
        [ -r "$f" ] || continue
        head -c 4 "$f" 2>/dev/null | grep -qa ELF || continue
        bid=$(readelf -n "$f" 2>/dev/null | awk '/Build ID/ {print $3}')
        if [ -n "$bid" ] && [ -e "$HOME/.cache/debuginfod_client/$bid/debuginfo" ]; then
            known=$((known + 1))
            continue
        fi
        gdb -batch -iex "set debuginfod enabled on" -ex "file $f" > /dev/null 2>&1 || true
        fetched=$((fetched + 1))
    done
    echo "trace: debug symbols — $known already cached, $fetched fetched"
    if ! kill -0 "$web" 2>/dev/null; then
        echo "trace: web process $web exited before gdb attached"
        return 0
    fi
    echo "trace: attaching gdb to web process $web ($(date +%T))"
    gdb -iex "set sysroot /" -iex "set debuginfod enabled off" -iex "set auto-solib-add off" \
        -p "$web" -batch -ex "set pagination off" \
        -ex "handle all nostop noprint pass" \
        -ex "handle SIGSEGV SIGABRT SIGBUS SIGFPE SIGILL stop print" \
        -ex 'echo \n=== ATTACHED, continuing ===\n' -ex "continue" \
        -ex 'echo \n=== STOPPED ===\n' \
        -ex "set debuginfod enabled on" -ex "sharedlibrary" \
        -ex "info threads" -ex "thread apply all bt 40" > "$gdblog" 2>&1 < /dev/null || true
    echo "trace: gdb exited ($(date +%T)); backtrace in $gdblog"
}

if [ -n "$ATTACH" ]; then
    attach_gdb "$ATTACH"
    exit 0
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
LOG="/tmp/wa-dev-$STAMP.log"

# Same match as install.sh; concurrent instances on one data dir corrupt
# cookies.sqlite/IndexedDB, so never start a second one.
if pgrep -f "python3? .*/whatsapp\.py" > /dev/null; then
    if [ "$RESTART" = 1 ]; then
        pkill -f "python3? .*/whatsapp\.py" || true
        # Wait for the process *and* its D-Bus app id: a new instance started
        # while the old one still owns com.local.WhatsApp tries to hand off to
        # it, gets "NoReply", and exits without opening a window.
        for _ in $(seq 1 40); do
            pgrep -f "python3? .*/whatsapp\.py" > /dev/null && { sleep 0.25; continue; }
            gdbus call --session --dest org.freedesktop.DBus \
                --object-path /org/freedesktop/DBus \
                --method org.freedesktop.DBus.NameHasOwner com.local.WhatsApp \
                2>/dev/null | grep -q true || break
            sleep 0.25
        done
    else
        echo "WhatsApp is already running — quit it first or pass --restart." >&2
        exit 1
    fi
fi

TRACE_ENV=()
if [ "$TRACE" = 1 ]; then
    mkdir -p "$TRACE_DIR/dots"
    if [ ! -x "$TRACE_DIR/libptracer.so" ]; then
        cat > "$TRACE_DIR/ptracer.c" <<'EOC'
#include <sys/prctl.h>
__attribute__((constructor)) static void allow_ptrace(void) {
    prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY, 0, 0, 0);
}
EOC
        gcc -shared -fPIC -O1 -o "$TRACE_DIR/libptracer.so" "$TRACE_DIR/ptracer.c"
    fi
    TRACE_ENV=(LD_PRELOAD="$TRACE_DIR/libptracer.so" GST_DEBUG_DUMP_DOT_DIR="$TRACE_DIR/dots")
fi

CAPTURE_ENV=()
if [ "$CAPTURE" = 1 ]; then
    CAPTURE_DIR="/tmp/wa-media-$STAMP"
    mkdir -p "$CAPTURE_DIR"
    CAPTURE_ENV=(WHATSAPP_CAPTURE_MEDIA_DIR="$CAPTURE_DIR")
fi

env "${TRACE_ENV[@]}" "${CAPTURE_ENV[@]}" GST_DEBUG="${WA_GST_DEBUG:-2,pulse:4,webkitmediaplayer:4}" GST_DEBUG_NO_COLOR=1 \
    WEBKIT_DEBUG="Media,MemoryPressure" \
    setsid nohup "$SCRIPT_DIR/whatsapp.py" --dev > "$LOG" 2>&1 < /dev/null &
disown
ln -sf "$LOG" /tmp/wa-dev.log
echo "WhatsApp started with diagnostics. Log: $LOG (also /tmp/wa-dev.log)"
[ "$CAPTURE" = 1 ] && echo "capture: blob media → $CAPTURE_DIR"

if [ "$TRACE" = 1 ]; then
    GDBLOG="/tmp/wa-gdb-$STAMP.txt"
    TRACELOG="/tmp/wa-trace-$STAMP.log"
    ln -sf "$GDBLOG" /tmp/wa-gdb.txt
    setsid nohup "$0" "--attach=$STAMP" > "$TRACELOG" 2>&1 < /dev/null &
    disown
    echo "trace: gdb attaches in the background once symbols are cached (progress: $TRACELOG);"
    echo "       backtrace on crash → $GDBLOG (also /tmp/wa-gdb.txt)"
fi
