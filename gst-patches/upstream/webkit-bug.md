# [GStreamer] Paused blob: media never reach HAVE_ENOUGH_DATA / canplaythrough

File at: https://bugs.webkit.org/enter_bug.cgi?product=WebKit
Component: Media. Keywords: GStreamer. Platform: Linux. Then replace the
`NNNNNN` in `webkit-0001-gstreamer-blob-media-have-enough-data.patch` with the
bug number and open a pull request on github.com/WebKit/WebKit
(`Tools/Scripts/git-webkit pr`), per WebKit's contribution guide.

---

**Summary**

With the GStreamer media player, an `HTMLMediaElement` playing a `blob:` URL
never reaches `HAVE_ENOUGH_DATA` while paused, so `canplaythrough` never fires
and autoplay-on-canplaythrough logic never starts playback. WhatsApp Web's
status viewer seeks to 1 s and calls `play()` only on `canplaythrough`: every
status video spins until WhatsApp's own 20 s load timeout.

**Versions**: WebKitGTK 2.52.6 (Ubuntu 26.04). Same code in 2.54.1 and main
(checked 2026-11-11).

**Reproduce**

```html
<video id=v muted preload=metadata></video>
<script>
fetch('clip.mp4').then(r => r.blob()).then(b => { v.src = URL.createObjectURL(b); });
v.onloadedmetadata = () => { v.currentTime = 1; };
v.onseeked = () => console.log('seeked, readyState', v.readyState);   // 3, stays 3
v.oncanplaythrough = () => v.play();                                   // never fires
</script>
```

**Analysis**

`MediaPlayerPrivateGStreamer::updateStates()` reports `HaveEnoughData` for a
paused, non-looping element only when `m_didDownloadFinish` is set. That flag
comes from a `GST_MESSAGE_BUFFERING` or from the download fill timer. For blob
URLs `updateDownloadBufferingFlag()` disables download buffering, so the fill
timer never runs, and `configureElement()` sets urisourcebin
`use-buffering=false`, so no buffering message is posted. Blob data is in
memory, so it is by definition fully downloaded.

**Fix (patch attached)**: treat non-MSE blob URLs as downloaded in
`updateStates()`. Not built or tested against WebKit itself; the same effect,
produced by having GStreamer's urisourcebin post BUFFERING 100 % for blob URIs,
was verified live on WhatsApp Web.

**Related**: blob playback also forces `parse-streams=true`, which exposes a
GStreamer decodebin3 preroll deadlock on coarsely interleaved MP4 (GStreamer
issue <link once filed>). Not forcing parse-streams for blob URLs would avoid
it on the WebKit side.
