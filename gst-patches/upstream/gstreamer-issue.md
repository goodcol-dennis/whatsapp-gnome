# decodebin3: preroll deadlock with parsed inputs and coarsely interleaved MP4

File at: https://gitlab.freedesktop.org/gstreamer/gstreamer/-/issues/new
Labels: gst-plugins-base, decodebin3. Attach `repro-interleave-deadlock.py`
and `interleaved-av.mp4` (from `../` and `../../tests/narkina-e2e/fixtures/`),
then open a merge request with
`gstreamer-0001-decodebin3-set-up-sibling-parsed-inputs.patch` and link it.

---

**Summary**

playbin3 never prerolls an MP4 whose first chunk of one stream holds more than
250 ms of data before the other stream's first chunk, when urisourcebin runs
with `parse-streams=true use-buffering=false` over a stream (HTTP) source.
This is WebKitGTK's configuration for `blob:` media (2.52 and main), so
WhatsApp Web status videos (≈0.33 s video-first chunks) never play in
WebKitGTK-based browsers.

**Versions**: gst-plugins-base 1.28.2 (Ubuntu 26.04); the code is unchanged on
main (checked 2026-11-11).

**Reproduce**

```
python3 -m http.server --bind 127.0.0.1 8765 &      # in the fixture's dir
./repro-interleave-deadlock.py http://127.0.0.1:8765/interleaved-av.mp4   # TIMEOUT
./repro-interleave-deadlock.py file:///…/interleaved-av.mp4               # PREROLLED
```

The fixture is a 2 s H.264 + AAC clip muxed with
`mp4mux faststart=true interleave-time=1000000000 interleave-bytes=0`.
ffmpeg-muxed files (per-frame interleave) and file:// sources (urisourcebin
adds its own multiqueue) are not affected.

**Analysis**

1. Each elementary stream reaches decodebin3 as its own parsed input
   (`urisourcebin-parsed-data`). decodebin3 postpones the input's events in
   `events_waiting_for_collection` and creates its identity + multiqueue slot
   only when that input receives STREAM_COLLECTION.
2. qtdemux pushes STREAM_COLLECTION on a pad right before that pad's first
   buffer. The audio input therefore stays postponed, with no multiqueue
   queue, while video flows.
3. multiqueue's initial interleave is 250 ms. `single_queue_overrun_cb` grows
   a full queue only if another queue is empty, and `calculate_interleave`
   grows the window only for queues that exist but are inactive. Neither
   sees the audio stream; the video queue blocks qtdemux before it reaches
   the first audio chunk; playsink waits for audio; nothing drains.

**Fix (MR attached)**: when a parsed input receives its collection, set up
sibling parsed inputs whose postponed STREAM_START belongs to it, and set up a
parsed input at CAPS time if its stream is already in the known collection.
The audio slot exists from the first video buffer and multiqueue's
inactive-stream growth lets the window cover the chunk. Verified: the fixture
and 11 captured WhatsApp status videos time out on 1.28.2 and preroll in
≈0.2 s with the patch.
