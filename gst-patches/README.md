# GStreamer fix: decodebin3 preroll deadlock on coarsely interleaved MP4

WhatsApp's status and chat videos stopped playing in this app on 2026-11-10
(spinner, then WhatsApp's own "video-load-timeout" after 20 s). Root cause,
established headlessly with the captured files and reproduced without WebKit:
a deadlock in GStreamer's `decodebin3` (gst-plugins-base 1.28.2) that only
needs the pipeline shape WebKitGTK uses for `blob:` media with
`preload=metadata`.

## Mechanism

WebKit configures `urisourcebin` for blob URLs with `parse-streams=true` and
`use-buffering=false` (`MediaPlayerPrivateGStreamer::configureElement`).
Over a stream source that leaves no queue between urisourcebin's `parsebin`
and `decodebin3`; the only queue is decodebin3's `multiqueue`.

1. `parsebin` exposes both elementary-stream pads and pushes their sticky
   `STREAM_START` and `CAPS`. `qtdemux` pushes the `STREAM_COLLECTION` event on
   a pad only right before that pad's first buffer.
2. decodebin3 postpones a parsed input's events until it has that input's
   collection, and creates the input's identity + multiqueue slot only then.
   The video input gets its collection and starts flowing; the audio input
   stays postponed with no multiqueue queue at all.
3. multiqueue's initial interleave window is 250 ms. WhatsApp's encoder writes
   the first ~0.33 s of video as one chunk before the first audio chunk. After
   8 frames the video queue is full; `single_queue_overrun_cb` grows a queue
   only when another queue is empty, and `calculate_interleave` grows the
   window only for queues that exist but are inactive. Neither sees the audio
   stream, so the demuxer thread blocks on the push.
4. `playsink` keeps both its pads blocked until each has data, so the video
   branch cannot drain either. Nothing ever moves; the element never reaches
   `HAVE_METADATA`.

Any file whose first chunk of one stream is longer than 250 ms triggers it.
ffmpeg's muxer interleaves per frame and puts audio first, which is why
generated test clips and `ffmpeg -c copy` remuxes play. `file://` sources are
unaffected because urisourcebin adds its own multiqueue for non-stream
sources. The GL video sink, the VA-API decoder and the unknown `beam` box in
WhatsApp's files were all ruled out on the way.

## Reproduction

`repro-interleave-deadlock.py` builds playbin3 the way WebKit does and waits
for preroll. `tests/narkina-e2e/fixtures/interleaved-av.mp4` is a 2 s clip
muxed with `mp4mux faststart=true interleave-time=1000000000`.

```bash
cd ../tests/narkina-e2e/fixtures && python3 -m http.server --bind 127.0.0.1 8765 &
./repro-interleave-deadlock.py http://127.0.0.1:8765/interleaved-av.mp4   # TIMEOUT
./repro-interleave-deadlock.py file://$PWD/../tests/narkina-e2e/fixtures/interleaved-av.mp4   # PREROLLED
```

The e2e test `blob_video_coarse_interleave_plays` plays the same fixture
through the app and is skipped until the patched plugin is installed.

## Fix

`decodebin3-parsed-siblings.patch` (against gst-plugins-base 1.28.2):

- when a parsed input receives its stream collection, sibling parsed inputs
  whose postponed `STREAM_START` belongs to that collection are set up too
  (identity, probe removal, postponed events drained), so their multiqueue
  queues exist before any data flows and multiqueue's inactive-stream growth
  applies;
- a parsed input whose `CAPS` arrive after the collection is already known
  from a sibling is set up at once instead of waiting for its own collection
  event.

Built and verified 2026-11-11: the fixture and all 11 distinct WhatsApp
status videos captured on 2026-11-10/11 time out with the system plugin and
preroll in about 0.2 s with the patched one. `build-playback-plugin.sh` does
the whole user-space build (no root), verifies a staged copy of the plugin
with and without the fix, and installs it. Rebuild after every
gst-plugins-base package update. whatsapp.py (and the slack and telegram
wrappers) prepend `~/.local/share/webkit-gst-plugins`
to `GST_PLUGIN_PATH` when it holds a `.so` (GStreamer keeps the first plugin
it sees per basename and scans `GST_PLUGIN_PATH` first; WebKit's sandbox binds
those directories into the web process) and gives the app a private
`GST_REGISTRY` so the desktop's registry cache is not rewritten on every
launch.

## Workaround: blob media never reach HAVE_ENOUGH_DATA

With the deadlock gone, statuses still spun: WhatsApp's status viewer calls
play() only on `canplaythrough`, and WebKitGTK never reports
HAVE_ENOUGH_DATA for a paused blob: element. It sets that from a BUFFERING
message or its download fill timer, disables the fill timer for blob URLs,
and configures urisourcebin with use-buffering=false, so neither ever
happens. `urisourcebin-blob-download-complete.patch` makes urisourcebin post
one BUFFERING 100 % (download mode) for `blob:` URIs after READY→PAUSED;
a blob is in memory, so the download is complete. This is a workaround for
a WebKit bug and is not meant for GStreamer upstream (see `upstream/`).

## Upstream

Report to <https://gitlab.freedesktop.org/gstreamer/gstreamer/-/issues> with
the script, the fixture and this description; mention WebKitGTK 2.52 blob
playback (`use-buffering=false parse-streams=true`) as the affected consumer.
The alternative fix on the WebKit side would be to stop forcing
`parse-streams` for blob URLs, so decodebin3 runs its own parsebin and creates
all slots when that parsebin exposes its pads.
