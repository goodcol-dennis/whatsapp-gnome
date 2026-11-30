#!/usr/bin/env python3
"""Standalone reproduction of the blob-video preroll deadlock (GStreamer 1.28.2).

playbin3 is configured exactly as WebKitGTK configures it for blob: URLs with
preload=metadata: urisourcebin use-buffering=false parse-streams=true, no
download buffering. The pipeline is set to PAUSED and we wait for preroll.

A progressive MP4 whose first mdat chunk holds more than 250 ms of one stream
before the first chunk of the other (WhatsApp's status videos: ~0.33 s of
video, then audio; tests/narkina-e2e/fixtures/interleaved-av.mp4: 1 s) never
prerolls when served over HTTP ("stream" source, so urisourcebin adds no
multiqueue after parsebin). The same file prerolls from file:// (urisourcebin
adds its own multiqueue) and a finely interleaved remux prerolls over HTTP.

Mechanism: decodebin3 creates a stream's multiqueue slot only when that
stream's first buffer arrives, and the demuxer pushes the STREAM_COLLECTION
event per pad right before that pad's first buffer. With the audio input not
set up yet, multiqueue has a single queue; it fills at the initial 250 ms
interleave, the overrun callback finds no other queue to justify growing it
(and multiqueue's "inactive stream" growth never triggers because the audio
queue does not exist), so the demuxer thread blocks before it reaches the
audio chunk; playsink waits for both pads; nothing drains the video queue.

Usage:
    python3 -m http.server --bind 127.0.0.1 8765 &   # in the fixture's directory
    ./repro-interleave-deadlock.py http://127.0.0.1:8765/interleaved-av.mp4
    ./repro-interleave-deadlock.py file:///.../interleaved-av.mp4   # control

Exit status 0 = prerolled, 1 = timed out or errored.
"""
import sys
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)

if len(sys.argv) < 2:
    sys.exit(__doc__)
uri = sys.argv[1]
timeout = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0

playbin = Gst.ElementFactory.make("playbin3")
playbin.set_property("uri", uri)
playbin.set_property("video-sink", Gst.ElementFactory.make("fakesink"))
playbin.set_property("audio-sink", Gst.ElementFactory.make("fakesink"))


def element_setup(_bin, element):
    if element.get_name().startswith("urisourcebin"):
        element.set_property("use-buffering", False)
        element.set_property("parse-streams", True)


playbin.connect("element-setup", element_setup)
playbin.set_state(Gst.State.PAUSED)

bus = playbin.get_bus()
start = time.time()
result = "TIMEOUT (never prerolled)"
while time.time() - start < timeout:
    msg = bus.timed_pop_filtered(
        200 * Gst.MSECOND, Gst.MessageType.ASYNC_DONE | Gst.MessageType.ERROR)
    if msg is None:
        continue
    if msg.type == Gst.MessageType.ASYNC_DONE:
        result = "PREROLLED in %.2fs" % (time.time() - start)
    else:
        result = "ERROR %s" % msg.parse_error()[0].message
    break

print(result)
playbin.set_state(Gst.State.NULL)
sys.exit(0 if result.startswith("PREROLLED") else 1)
