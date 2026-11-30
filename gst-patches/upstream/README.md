# Upstream reports

Two bugs, two projects. Nothing here has been filed yet.

| Project | Bug | Files |
|---|---|---|
| GStreamer (gitlab.freedesktop.org) | decodebin3 preroll deadlock, parsed inputs + coarse MP4 interleave | `gstreamer-issue.md`, `gstreamer-0001-…patch` |
| WebKit (bugs.webkit.org) | paused blob: media never reach HAVE_ENOUGH_DATA | `webkit-bug.md`, `webkit-0001-…patch` |

Both patches are against the projects' main branches as of 2026-11-11
(GStreamer main; WebKit main at 940a2f2e580c) and apply cleanly there. The
GStreamer patch is the one this app runs (rebased; compile-checked on main).
The WebKit patch is new and untested: building WebKit is out of reach here;
`../urisourcebin-blob-download-complete.patch` is the local workaround with
the same effect and is not meant for GStreamer upstream.

Once WebKit is fixed, the urisourcebin workaround can go; once GStreamer is
fixed (or WebKit stops forcing parse-streams for blobs), the decodebin3 patch
can go, and with both gone the local plugin is no longer needed.
