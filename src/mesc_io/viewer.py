#!/usr/bin/env python3
"""`mesc-io view` — look at a raw `.mesc` in the browser, with the numbers the file actually holds.

The lab has two tools and each is missing what the other has. The native Femtonics reader shows
the MOVIE — scrub it, wind the contrast, see the field before anything has been analysed — and
tells you almost nothing trustworthy about it. Our own report server shows everything about an
analysed master and cannot show you a raw recording at all, because by then the frames have been
through the pipeline.

This is the third thing: the movie, with the file's own truth attached. Frame rate per unit,
pixel size, the values the native reader would display, and the disagreements the file has with
itself — all from `mesc-io`, all read from the file's attributes rather than assumed.

    mesc-io view <recording.mesc> [--port 8020] [--no-browser]

Endpoints:
    GET  /api/file                          → units, rates, pixel sizes, comments, check findings
    GET  /api/frame/{unit}/{ch}/{i}         → PNG of one frame       (?vmin=&vmax= fixed window in
                                              reader units — the viewer's default, from the file's
                                              LUT — or ?lo=&hi= percentiles of the whole unit,
                                              ?n= average of n frames centred on i;
                                              ?win_unit= the percentiles of another unit)
    GET  /api/frames/{unit}/{ch}/{start}    → frames start… as 8-bit bytes, row-major, one after another
                                              (?count= at most MAX_STREAM_FRAMES, clipped at the end;
                                              the same window and ?n= as /api/frame, the same pixels as
                                              its PNG). X-Frames: start,count,height,width. For smooth
                                              playback: one request per block instead of one per frame.
    GET  /api/mean/{unit}/{ch}              → PNG of the mean image  (?lo=&hi=)
    GET  /api/pixel/{unit}/{ch}?x=&y=&i=&n=  → one pixel's value in reader units (n frames averaged;
                                              i omitted = the mean image), for the hover readout
    GET  /api/thumb/{unit}/{ch}             → small PNG of the mean image, for the unit list
    GET  /api/volume/{unit}/{ch}            → a z-stack as raw uint8 (z, y, x) for the 3D view
                                              (?lo=&hi= or ?vmin=&vmax=; ?share=2 when two channels
                                              go to the GPU together); shape and voxel size in the headers
    GET  /api/view                          → the saved view (unit, frame, zoom, …) or {}
    PUT  /api/view                          → replace the saved view (written beside the ROIs)
    GET  /api/trace/{unit}/{ch}?x=&y=&r=    → JSON time course of a disc, in reader units
    GET  /api/rois?unit=                    → that unit's ROI set (+ which units have any)
    PUT  /api/rois                          → replace ONE unit's set  <- {"unit": ..., "rois": [...]}
    POST /api/rois/copy                     → copy a unit's set onto another  <- {"from": ..., "to": ...}
    GET  /api/traces/{unit}/{ch}            → JSON: every ROI's time course, in ONE pass — raw, and
                                              dF/F by the pipeline's method (?q=&win_s= override
                                              the baseline quantile and window), plus the darkest
                                              patch's trace, the background, and the black head
    GET  /api/export/traces/{unit}/{ch}.csv → CSV, one column per ROI
    POST /api/mosaic/register               → the z-stack tiles corrected from their overlaps
                                              <- {"layout": {...}, "channel": 0, "fixed": <unit>}
    POST /api/mosaic/export                 → a cut of the mosaic as a Fiji TIFF, written beside
                                              the view   <- {"layout", "channels", "planes", "crop"}
    GET  /api/export/rois.json              → every unit's ROI set, as stored
    GET  /api/export/rois.zip?unit=         → that unit's ROIs as an ImageJ set, openable in Fiji
                                              and by our own pipeline, which reads exactly this format
    POST /api/rois/import?unit=             → an ImageJ set (.zip) or one .roi ADDED to that unit's
                                              ROIs   <- the file's bytes; composite ROIs (holes,
                                              pieces) become one polygon with zero-width slits

ROIs belong to a UNIT. The field moves between areas and even between repeats of one area,
so a set drawn on MUnit_3 says nothing about MUnit_7; the store is keyed by unit path. A file
in the old shape (one flat list) is carried over onto the first unit and written back in the
new shape, with a line in the log saying so.

The `.mesc` is opened read-only and never written. ROIs live in a sidecar JSON of their own,
NOT beside the raw file: raw data is not ours to add files to.
Bound to 127.0.0.1.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import subprocess
import shutil
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

import numpy as np

from . import MescFile
from .check import check as mesc_check
from .dff import DffParams, compute_dff, darkest_patch
from .values import clamp_raw
from . import mosaic as _mosaic
from . import objects as _objects

PAGE = Path(__file__).resolve().parent / "viewer.html"
# The engine's browser modules (api.js, later image.js, player.js …), served at /static/<name>.js so a
# host that mounts the engine under a prefix gets them under the same prefix.
STATIC = Path(__file__).resolve().parent / "static"
_STATIC_NAME = re.compile(r"^[a-z][a-z0-9_]*\.js$")

#: The most frames one hover or one frame step may average. 256 frames of a 512×512 field
#: is 0.5 GB as float64 -- already a lot for a hover; unbounded, a URL could ask for the whole
#: recording and take the machine down (2026-09-18 review).
MAX_AVG_FRAMES = 256
#: Frames per /api/frames block: 32 frames of 512² are 8 MB of bytes, about one second of playback.
MAX_STREAM_FRAMES = 32
#: The reader's memory guard, kept on for every read this server does. A slice that would
#: exceed it answers 400 with the reader's own message instead of being attempted.
MAX_READ_GB = 2.0
#: The largest z-stack sent whole to the 3D view, in voxels (one byte each). 32 M is 128
#: slices of 512x512, and it fits a WebGL 3D texture on any laptop GPU; bigger stacks are
#: block-averaged in x and y until they fit, and the factor is sent with them. Two channels
#: shown together share the budget (``?share=2``): each gets half, so the GPU holds no more.
MAX_VOLUME_VOXELS = 32 * 1024 * 1024
#: The most channels one volume may be asked to share the budget with.
MAX_VOLUME_SHARE = 4


def _in_polygon(pts: np.ndarray, h: int, w: int) -> np.ndarray:
    """Even-odd ray casting, vectorised over the whole frame. NumPy only.

    This replaces ``matplotlib.path.Path.contains_points``. A lab tool that has to run on a
    colleague's machine should not pull in a plotting library to answer whether a pixel is
    inside a polygon — every extra dependency is one more way for "it does not start" to
    happen on someone else's laptop. Verified against matplotlib on random polygons; see
    ``tests/test_viewer_geometry.py``.
    """
    yy, xx = np.mgrid[0:h, 0:w]
    # a pixel is tested at its CENTRE: pixel (row, col) covers [col, col+1] × [row, row+1], as the
    # viewer draws it and ROIs are clicked, and as ImageJ and the pipeline read the same points.
    # Testing at (col, row) put every mask half a pixel up-left of the drawn ROI (fixed 1.12.2026).
    x = xx + 0.5
    y = yy + 0.5
    inside = np.zeros((h, w), dtype=bool)
    x0, y0 = pts[-1]
    for x1, y1 in pts:
        # does the horizontal ray from the pixel cross the edge (x0,y0)-(x1,y1)
        straddles = ((y0 > y) != (y1 > y))
        with np.errstate(divide="ignore", invalid="ignore"):
            xkreuz = (x1 - x0) * (y - y0) / np.where(y1 != y0, y1 - y0, np.nan) + x0
        inside ^= straddles & (x < xkreuz)
        x0, y0 = x1, y1
    return inside


class _BoundedCache(dict):
    """The server's cache, with a memory ceiling. It used to keep every mean, max, thumbnail,
    window, volume and trace set it ever made; on a 30-unit two-channel file that is hundreds of
    megabytes that never come back. Past ``limit`` bytes the oldest entries go first."""

    def __init__(self, limit: int = 1 << 30):
        super().__init__()
        self.limit = limit

    @staticmethod
    def _size(v) -> int:
        if isinstance(v, np.ndarray):
            return v.nbytes
        if isinstance(v, (tuple, list)):
            return sum(_BoundedCache._size(x) for x in v)
        return 64

    def __setitem__(self, key, value):
        super().pop(key, None)
        super().__setitem__(key, value)          # newest last; dicts keep insertion order
        total = sum(self._size(v) for v in self.values())
        while total > self.limit and len(self) > 1:
            old = next(iter(self))
            total -= self._size(super().pop(old))


def _rlist(a, decimals: int) -> list:
    """An array as a JSON-ready list, rounded, with NaN/inf as None. Vectorised: building the
    traces payload value by value (40 ROIs × 5,000 frames, four arrays each) took 0.2 s."""
    r = np.round(np.asarray(a, dtype=np.float64), decimals)
    out = r.tolist()
    for i in np.flatnonzero(~np.isfinite(r)):
        out[i] = None
    return out


def _reduce(f, unit: str, ch: int, frames, op: str = "mean") -> np.ndarray:
    """The mean (or max) of some frames in reader units, computed on the stored integers.

    The conversion to reader units is linear, so the mean of converted frames is the converted
    mean — and the max is the converted max when the scale is positive. Reducing the integers
    first means no float64 copy of every frame: 300 frames of 512² were 630 MB of float64 for
    one mean image (above 1 GB at the peak), and 0.8–1.6 s; on the integers it is ~0.1 s. The
    result equals the old one to float rounding (1e-16 relative), not bit for bit.
    """
    u = f.unit(unit)
    c = u.channels[ch]
    raw = clamp_raw(f.read(unit, channel=ch, frames=frames, reader_units=False, max_gb=None),
                    c.limits)
    if op == "max" and c.scale > 0:
        red = raw.max(axis=0).astype(np.float64)
    elif op == "max":                       # a negative scale turns the brightest into the darkest
        return f.read(unit, channel=ch, frames=frames, reader_units=True, max_gb=None).max(axis=0)
    else:
        red = raw.sum(axis=0, dtype=np.int64) / max(1, raw.shape[0])
    if not c.converted:
        f._warn_unconverted(u, c)
    return red * float(c.scale) + float(c.offset)


def _in_polygon_box(pts: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> np.ndarray:
    """``_in_polygon`` over the pixels ``[y0:y1, x0:x1]`` only — the same arithmetic on the same
    absolute pixel coordinates, so the answer for every pixel is the one the full frame gives."""
    yy, xx = np.mgrid[y0:y1, x0:x1]
    x = xx + 0.5                            # pixel centres, as _in_polygon
    y = yy + 0.5
    inside = np.zeros(x.shape, dtype=bool)
    ax, ay = pts[-1]
    for bx, by in pts:
        straddles = ((ay > y) != (by > y))
        with np.errstate(divide="ignore", invalid="ignore"):
            xkreuz = (bx - ax) * (y - ay) / np.where(by != ay, by - ay, np.nan) + ax
        inside ^= straddles & (x < xkreuz)
        ax, ay = bx, by
    return inside


def _mask_of(roi: dict, h: int, w: int) -> np.ndarray:
    """Boolean mask for one ROI. Everything is stored as a polygon, including the disc a
    single click makes — one shape means one code path here and one format on export."""
    pts = np.asarray(roi.get("points", []), dtype=float)
    if len(pts) < 3:
        raise ValueError(f"ROI {roi.get('name')!r} has fewer than three points")
    # only the polygon's own box is tested, not the whole frame: 40 discs on 512² took 0.6 s
    # as 40 full-frame scans and take ~7 ms this way. The box is in whole pixels, so every
    # pixel is tested at the same coordinates as before.
    mask = np.zeros((h, w), dtype=bool)
    x0, y0 = max(0, int(np.floor(pts[:, 0].min())) - 1), max(0, int(np.floor(pts[:, 1].min())) - 1)
    x1, y1 = min(w, int(np.ceil(pts[:, 0].max())) + 2), min(h, int(np.ceil(pts[:, 1].max())) + 2)
    if x1 > x0 and y1 > y0:
        mask[y0:y1, x0:x1] = _in_polygon_box(pts, x0, y0, x1, y1)
    if not mask.any():                      # a shape thinner than a pixel still has a centre
        cx, cy = pts[:, 0].mean(), pts[:, 1].mean()
        yi, xi = int(np.floor(cy)), int(np.floor(cx))   # the pixel the centre falls in
        if 0 <= yi < h and 0 <= xi < w:
            mask[yi, xi] = True
    return mask



# -- ImageJ import: the other half of /api/export/rois.zip --------------------------------
_SLIT = np.array([0.2137, 0.1379])     # not a simple fraction: no keyhole slit runs through pixel centres


def _signed_area2(p: np.ndarray) -> float:
    x, y = p[:, 0], p[:, 1]
    return float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _point_in(pt, poly: np.ndarray) -> bool:
    x, y = pt
    xs, ys = poly[:, 0], poly[:, 1]
    xj, yj = np.roll(xs, 1), np.roll(ys, 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        c = ((ys > y) != (yj > y)) & (x < (xj - xs) * (y - ys) / np.where(yj != ys, yj - ys, np.nan) + xs)
    return bool(np.count_nonzero(c) % 2)


def join_rings(rings) -> np.ndarray:
    """Several closed rings (a composite ImageJ ROI: separate pieces, holes) → ONE polygon.

    The store holds one polygon per ROI, and a composite ROI's holes matter — a soma cut out of
    a patch of neuropil must stay cut out. So the rings are joined by zero-width "keyhole" slits:
    outer rings one way round, holes the other, each ring reached by an out-and-back slit. Even-odd
    fill (this viewer, ImageJ) and nonzero winding (matplotlib, the pipeline) then give the same
    pixels. A ring's nesting depth says whether it is a hole (odd) or a piece (even)."""
    rs = [np.asarray(r, float) for r in rings if len(r) >= 3]
    rs = [r[:-1] if np.allclose(r[0], r[-1]) else r for r in rs]
    if not rs:
        return np.empty((0, 2))
    fixed = []
    for i, r in enumerate(rs):
        depth = sum(_point_in(r[0], o) for j, o in enumerate(rs) if j != i)
        if (_signed_area2(r) > 0) != (depth % 2 == 0):
            r = r[::-1]
        fixed.append((depth, -abs(_signed_area2(r)), r))
    fixed.sort(key=lambda t: (t[0], t[1]))
    P = fixed[0][2]
    for _, _, Q in fixed[1:]:
        d = np.hypot(P[:, None, 0] - Q[None, :, 0], P[:, None, 1] - Q[None, :, 1])
        i, j = np.unravel_index(d.argmin(), d.shape)
        Qr = np.roll(Q, -j, axis=0)
        P = np.vstack([P[:i + 1], P[i:i + 1] + _SLIT, Qr[:1] + _SLIT, Qr, Qr[:1],
                       Qr[:1] + _SLIT, P[i:i + 1] + _SLIT, P[i:]])
    return P


def rois_from_imagej(data: bytes):
    """The ROIs in an ImageJ `.zip` set or a single `.roi`, as this viewer stores them.

    Returns ``(rois, skipped)``: rois are ``{"name", "points"}`` in frame pixels (x = column,
    y = row — the same coordinates the export writes, so export → import is the identity);
    skipped is ``[{"name", "why"}]`` for what cannot be an area (points, lines, empty shapes)."""
    try:
        import roifile
    except ImportError as exc:
        raise ValueError("the ImageJ import needs roifile — pip install mesc-io[imagej]") from exc
    import zipfile
    items = []
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for nm in zf.namelist():
                if nm.lower().endswith(".roi"):
                    items.append((Path(nm).stem, zf.read(nm)))
        if not items:
            raise ValueError("the zip holds no .roi files")
    else:
        items.append((None, data))
    rois, skipped = [], []
    for stem, b in items:
        try:
            ij = roifile.ImagejRoi.frombytes(b)
        except Exception as exc:                             # noqa: BLE001
            raise ValueError(f"{stem or 'the file'} is not an ImageJ ROI ({exc})") from exc
        name = ij.name or stem or f"roi{len(rois) + 1}"
        if ij.roitype in (roifile.ROI_TYPE.POINT, roifile.ROI_TYPE.LINE, roifile.ROI_TYPE.POLYLINE,
                          roifile.ROI_TYPE.FREELINE, roifile.ROI_TYPE.ANGLE, roifile.ROI_TYPE.NOROI) and not ij.composite:
            skipped.append({"name": name, "why": f"{ij.roitype.name.lower()}, not an area"})
            continue
        if ij.composite:
            pts = join_rings(ij.coordinates(multi=True))
        else:
            pts = np.asarray(ij.coordinates(), float)
            if len(pts) > 3 and np.allclose(pts[0], pts[-1]):
                pts = pts[:-1]
        if len(pts) < 3 or not np.all(np.isfinite(pts)):
            skipped.append({"name": name, "why": "fewer than three points"})
            continue
        rois.append({"name": str(name), "points": [[float(x), float(y)] for x, y in pts]})
    return rois, skipped

def _mask_means(f, unit: str, ch: int, masks, block: int = 200) -> np.ndarray:
    """The mean of every mask in every frame, in reader units — ``(n_masks, n_frames)``.

    Done on the stored integers and converted afterwards: the conversion is linear, so the
    mean of the converted pixels is the converted mean, and a float64 copy of every whole frame
    (a quarter of a gigabyte per 100 frames at 512²) is never made. All masks are gathered in
    one ``take`` of their pixels and summed with ``reduceat``, instead of each mask scanning
    the whole frame: on a five-year-old Mac the traces took 15–20 minutes (the first user's
    report, 27 Oct 2026), and this pass was most of it.
    """
    idx = [np.flatnonzero(m.ravel()) for m in masks]
    sizes = np.array([len(i) for i in idx])
    if (sizes == 0).any():
        raise ValueError("an ROI covers no pixel")
    flat_idx = np.concatenate(idx)
    starts = np.concatenate([[0], np.cumsum(sizes)[:-1]])
    u = f.unit(unit)
    c = u.channels[ch]
    if not c.converted:
        f._warn_unconverted(u, c)
    out = []
    for raw in f.iter_frames(unit, channel=ch, block=block, reader_units=False):
        g = clamp_raw(raw, c.limits).reshape(len(raw), -1).take(flat_idx, axis=1).astype(np.float64)
        out.append(np.add.reduceat(g, starts, axis=1) / sizes)
    means = np.concatenate(out, axis=0).T
    return means * float(c.scale) + float(c.offset)



#: Public names for the two helpers a host uses to compute ROI traces exactly the viewer's way (the
#: calcium pipeline's playground and bouton pages do). Stable from 0.6.7; the underscored names
#: stay as aliases. `mask_of(roi, h, w)` → boolean mask of one ROI dict (``{"points": [[x, y], …]}``);
#: `mask_means(f, unit, channel, masks)` → ``(n_masks, n_frames)`` means in reader units.
mask_of = _mask_of
mask_means = _mask_means

def _png(img: np.ndarray, window) -> bytes:
    """8-bit PNG of one frame through a display window.

    ``window`` is ``("fixed", lo, hi)`` — values in reader units, the same for every frame, so a
    frame that is dimmer IS darker on screen (bleaching, a laser change, a field leaving focus)
    — or ``("pct", lo_pct, hi_pct)``, stretched on percentiles of ITS OWN values: every frame
    looks equally bright, which shows shape and hides brightness. Percentiles rather than
    min/max there: a single hot pixel otherwise drives the whole frame black.
    """
    a = np.asarray(img, dtype=np.float32)
    kind, p, q = window
    if kind == "fixed":
        lo, hi = float(p), float(q)
    else:
        lo, hi = np.percentile(a, [p, q])
    return _png_grau(_to_u8(a, lo, hi))


def _to_u8(a: np.ndarray, lo: float, hi: float) -> np.ndarray:
    """Values in reader units → 0…255 through the window [lo, hi]. The one mapping /api/frame's PNG
    and /api/frames' bytes share, so a frame looks the same whichever way it travelled."""
    a = np.asarray(a, dtype=np.float32)
    if hi <= lo:
        hi = lo + 1.0
    return (np.clip((a - lo) / (hi - lo), 0, 1) * 255).astype(np.uint8)


def _png_grau(a: np.ndarray) -> bytes:
    """8-bit grayscale PNG, written by hand. Stdlib only.

    Pillow was the only other reason this viewer needed a dependency beyond numpy. A greyscale
    PNG is a fixed header, one IHDR, one zlib-compressed IDAT with a filter byte per row, and
    an IEND — forty lines against a wheel that fails to build often enough to matter on a
    lab machine. The tests do not claim byte-identity with Pillow — zlib settings differ, so
    the bytes are not the same — they claim what matters: Pillow decodes this PNG back to
    exactly the pixels that went in.
    """
    import struct
    import zlib

    h, w = a.shape
    raw = b"".join(b"\x00" + a[y].tobytes() for y in range(h))

    def chunk(kind: bytes, daten: bytes) -> bytes:
        return (struct.pack(">I", len(daten)) + kind + daten
                + struct.pack(">I", zlib.crc32(kind + daten) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1))
            + chunk(b"IEND", b""))


_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _hostname(host: str) -> str:
    """The name of a ``Host`` header without its port: ``127.0.0.1:8020``, ``[::1]:8020``."""
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if ":" in host else host


class _Handler(BaseHTTPRequestHandler):
    mesc_path: Path = None          # set by serve()
    rois_path: Path = None          # ""
    _lock = threading.Lock()
    _store_lock = threading.Lock()      # the ROI store's read-modify-write
    _cache = _BoundedCache()

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):      # quiet: one line per run, not per request
        pass

    def _send(self, body: bytes, ctype: str, code: int = 200, headers: Optional[Dict[str, str]] = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code: int = 200):
        self._send(json.dumps(payload).encode(), "application/json", code)

    def _fail(self, exc: Exception, code: int = 400):
        self._json({"error": f"{type(exc).__name__}: {exc}"}, code)

    #: True for the viewer's own server: only this machine's browser, on this server's own page,
    #: is answered. A host that mounts the routes in its own server (`mesc_io.engine`) decides
    #: who may call them, and switches this off.
    _local_only = True

    def _refused(self) -> bool:
        """Refuse (403) a request that did not come from the viewer's own page on this machine.

        Listening on 127.0.0.1 keeps other machines out, not other web pages: any page open in
        the same browser can send a request here, and a name that resolves to 127.0.0.1 makes
        this server look like that page's own (DNS rebinding) and lets it read the answers —
        frames of a recording nobody has published. So the ``Host`` must be a loopback name,
        and an ``Origin``, when the browser sends one, must be this server. A request with
        neither (curl, a script) is not a browser's and is answered.
        """
        if not self._local_only:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        ok = not host or _hostname(host) in _LOOPBACK
        if ok and origin:
            ok = bool(host) and origin == f"http://{host}"
        if not ok:
            self._json({"error": "this viewer answers only its own page on this machine"}, 403)
        return not ok

    #: How to open the recording. None = the `.mesc` at mesc_path. A host serving another kind of
    #: recording (a master file) passes a zero-argument callable returning an object with
    #: MescFile's reading interface — usually a MescFile subclass (see MescFile._dataset).
    #: Set through `make_server(opener=…)`; the class attribute is internal.
    _opener = None

    #: Time bands to draw on the traces (stimulus epochs, behaviour, anything the host knows about the
    #: recording that the file does not). None = none. A host passes a callable taking a unit path
    #: (`MSession_0/MUnit_3`) and returning a list of {"start": frame, "end": frame, "label": str} —
    #: frames in the unit's own frame index, the same index the traces use, end exclusive. Optional
    #: keys: "kind" (a short word the page colours by, e.g. "moving", "still") and "title" (hover text).
    #: Set through `make_server(epochs=…)`; the class attribute is internal.
    _epochs = None

    def _epochs_for(self, unit_path: str) -> dict:
        op = type(self)._epochs
        if op is None:
            return {"epochs": []}
        try:
            eps = op(unit_path) or []
        except Exception as exc:                          # a broken host hook must not break the viewer
            return {"epochs": [], "error": f"epochs: {exc}"}
        out = []
        for e in eps:
            s, t = int(e["start"]), int(e["end"])
            if t > s:
                out.append({"start": s, "end": t, "label": str(e.get("label", "")),
                            "kind": str(e.get("kind", "")), "title": str(e.get("title", e.get("label", "")))})
        return {"epochs": out}

    def _file(self) -> MescFile:
        op = type(self)._opener
        return op() if op is not None else MescFile(self.mesc_path)

    @property
    def _is_mesc(self) -> bool:
        return type(self)._opener is None

    # -- routes -----------------------------------------------------------
    def do_GET(self):                                        # noqa: N802
        if self._refused():
            return
        url = urlparse(self.path)
        q = parse_qs(url.query)
        parts = [p for p in url.path.split("/") if p]
        try:
            if not parts or parts == ["index.html"]:
                return self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
            if len(parts) == 2 and parts[0] == "static":
                # a fixed folder, a plain file name, nothing else: no "..", no sub-paths
                f = STATIC / parts[1]
                if not _STATIC_NAME.match(parts[1]) or not f.is_file():
                    return self._json({"error": f"no such module: {parts[1]}"}, 404)
                return self._send(f.read_bytes(), "text/javascript; charset=utf-8")
            if parts == ["favicon.ico"]:
                # Answer it rather than 404: an unanswered favicon is a console error, and a
                # console error is exactly what the headless check watches for.
                return self._send(b"", "image/x-icon", 204)
            if parts[:2] == ["api", "file"]:
                return self._json(self._describe())
            if parts[:2] == ["api", "epochs"] and len(parts) >= 3:
                return self._json(self._epochs_for("/".join(parts[2:])))
            # A unit is addressed by its path, `MSession_0/MUnit_0`, which contains a slash —
            # so the unit is everything between the verb and the trailing numbers, not one
            # segment. Splitting naively made every request for a real unit a 404, and the
            # page showed a blank field with nothing in the log.
            if parts[:2] == ["api", "frame"] and len(parts) >= 5:
                return self._frame("/".join(parts[2:-2]), int(parts[-2]), int(parts[-1]), q)
            if parts[:2] == ["api", "frames"] and len(parts) >= 5:
                return self._frames("/".join(parts[2:-2]), int(parts[-2]), int(parts[-1]), q)
            if parts[:2] == ["api", "mean"] and len(parts) >= 4:
                return self._mean("/".join(parts[2:-1]), int(parts[-1]), q)
            if parts[:2] == ["api", "pixel"] and len(parts) >= 4:
                return self._pixel("/".join(parts[2:-1]), int(parts[-1]), q)
            if parts[:2] == ["api", "thumb"] and len(parts) >= 4:
                return self._thumb("/".join(parts[2:-1]), int(parts[-1]), q)
            if parts[:2] == ["api", "volume"] and len(parts) >= 4:
                return self._volume("/".join(parts[2:-1]), int(parts[-1]), q)
            if parts[:2] == ["api", "metadata"] and len(parts) >= 3:
                return self._json(self._metadata("/".join(parts[2:])))
            if parts[:2] == ["api", "view"]:
                return self._json({"view": self._load_view(), "path": str(self.view_path)})
            if parts[:2] == ["api", "trace"] and len(parts) >= 4:
                return self._trace("/".join(parts[2:-1]), int(parts[-1]), q)
            if parts[:2] == ["api", "rois"]:
                unit = (q.get("unit") or [""])[0]
                store = self._load_store()
                return self._json({"unit": unit, "rois": store.get(unit, []) if unit else [],
                                   "units_with_rois": {k: len(v) for k, v in store.items() if v and k != "_legacy"},
                                   "legacy": bool(store.get("_legacy")),
                                   "path": str(self.rois_path)})
            if parts[:2] == ["api", "traces"] and len(parts) >= 4:
                return self._json(self._roi_traces("/".join(parts[2:-1]), int(parts[-1]), q))
            if parts[:3] == ["api", "export", "rois.json"]:
                st = self._load_store(); st.pop("_legacy", None)
                body = json.dumps({"source": str(self.mesc_path), "units": st}, indent=2).encode()
                return self._download(body, "application/json", "rois.json")
            if parts[:3] == ["api", "export", "rois.zip"]:
                return self._export_imagej((q.get("unit") or [""])[0])
            if parts[:3] == ["api", "export", "traces"] and len(parts) >= 5:
                return self._export_csv("/".join(parts[3:-1]), int(parts[-1].split(".")[0]))
            self._json({"error": f"no route for {url.path}"}, 404)
        except Exception as exc:                             # noqa: BLE001
            self._fail(exc)

    def do_PUT(self):                                        # noqa: N802
        if self._refused():
            return
        url = urlparse(self.path)
        try:
            parts = [p for p in url.path.split("/") if p]
            if parts[:2] == ["api", "metadata"] and len(parts) >= 3:
                return self._json(self._metadata("/".join(parts[2:])))
            if parts[:2] == ["api", "view"]:
                n = int(self.headers.get("Content-Length", 0))
                view = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(view, dict):
                    raise ValueError("expected a JSON object")
                with self._store_lock:
                    self._save_view(view)
                return self._json({"saved": True, "path": str(self.view_path)})
            if parts[:2] != ["api", "rois"]:
                return self._json({"error": "no route"}, 404)
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n) or b"{}")
            unit, rois = payload.get("unit"), payload.get("rois", [])
            if not unit or not isinstance(unit, str):
                raise ValueError("expected {'unit': 'MSession_0/MUnit_3', 'rois': [...]}")
            if not isinstance(rois, list):
                raise ValueError("expected {'rois': [...]}")
            for k, r in enumerate(rois):
                # one malformed item used to make _mask_of raise later, taking every ROI's
                # traces and the CSV for the unit down with it
                pts = r.get("points") if isinstance(r, dict) else None
                if (not isinstance(pts, list) or len(pts) < 3
                        or not all(isinstance(q_, (list, tuple)) and len(q_) == 2
                                   and all(isinstance(v, (int, float)) and np.isfinite(v) for v in q_)
                                   for q_ in pts)):
                    raise ValueError(f"roi #{k} needs at least 3 finite [x, y] points")
            # Threaded server: two saves in flight (a spot added twice quickly) must not each
            # read the store, change it and write it back over the other. One step, under the lock.
            with self._store_lock:
                store = self._load_store()
                store.pop("_legacy", None)         # the first save writes the new shape
                if rois:
                    store[unit] = rois
                else:
                    store.pop(unit, None)
                self._save_store(store)
            self._json({"unit": unit, "saved": len(rois), "path": str(self.rois_path)})
        except Exception as exc:                             # noqa: BLE001
            self._fail(exc)

    def do_POST(self):                                       # noqa: N802
        if self._refused():
            return
        url = urlparse(self.path)
        try:
            route = [p for p in url.path.split("/") if p]
            if route == ["api", "object"]:
                n = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(n) or b"{}")
                return self._json(self._object(payload if isinstance(payload, dict) else {}))
            if route[:2] == ["api", "mosaic"] and len(route) == 3 and route[2] in ("register", "export"):
                n = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(n) or b"{}")
                return self._json(self._mosaic(route[2], payload if isinstance(payload, dict) else {}))
            if route == ["api", "rois", "import"]:
                return self._import_imagej((parse_qs(url.query).get("unit") or [""])[0],
                                           self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if route != ["api", "rois", "copy"]:
                return self._json({"error": "no route"}, 404)
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n) or b"{}")
            src, dst = payload.get("from"), payload.get("to")
            if not (src and dst) or src == dst:
                raise ValueError("expected {'from': <unit>, 'to': <another unit>}")
            with self._store_lock:
                store = self._load_store()
                store.pop("_legacy", None)
                if not store.get(src):
                    raise ValueError(f"{src} has no ROIs to copy")
                store[dst] = [dict(r) for r in store[src]]
                self._save_store(store)
            self._json({"unit": dst, "copied": len(store[dst]), "from": src})
        except Exception as exc:                             # noqa: BLE001
            self._fail(exc)

    # -- objects grown from a seed, on the recording's values -------------------------
    def _object(self, payload: dict) -> dict:
        """``{unit, ch, q: [z, y, x], frac, r, down}`` -> ``mesc_io.objects.grow``; the channel's
        background is worked out once per unit and channel and kept."""
        unit, ch = str(payload.get("unit", "")), int(payload.get("ch", 0))
        q = [int(v) for v in payload.get("q", [])]
        if len(q) != 3:
            raise ValueError("expected q: [z, y, x]")
        with self._file() as f:
            key = (str(self.mesc_path), unit, ch, "background")
            with self._lock:
                bg = self._cache.get(key)
            if bg is None:
                bg = _objects.background(f, unit, ch)
                with self._lock:
                    self._cache[key] = bg
            return _objects.grow(f, unit, ch, q, float(payload.get("frac", 0.5)), float(payload.get("r", 15.0)),
                                 down=int(payload.get("down", 1)), bg=bg)

    # -- mosaics of z-stack tiles ---------------------------------------------------
    def _mosaic(self, what: str, payload: dict) -> dict:
        layout = payload.get("layout") if isinstance(payload.get("layout"), dict) else {}
        with self._file() as f:
            ts = _mosaic.tiles(f)
            if len(ts) < 2:
                raise ValueError("a mosaic needs two or more z-stacks with a stage position")
            if what == "register":
                return _mosaic.register(f, ts, layout, channel=int(payload.get("channel", 0)),
                                        fixed=payload.get("fixed"))
            planes = payload.get("planes")      # from–to, either way round
            planes = list(range(min(int(planes[0]), int(planes[1])), max(int(planes[0]), int(planes[1])) + 1)) if planes else None
            crop = payload.get("crop")
            crop = [int(round(float(v))) for v in crop] if crop else None
            chans = payload.get("channels")
            stamp = time.strftime("%Y%m%d_%H%M%S")
            out = self.view_path.parent / f"{self.mesc_path.stem}_mosaic_{stamp}.tif"
            # refuse a cut the disk cannot take, before writing half of it
            nch = len(chans) if chans else len(f.unit(ts[0].path).channels)
            need = _mosaic.tiff_bytes(ts, layout, nch, planes, crop)
            out.parent.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(out.parent).free
            if need > 0.9 * free:
                raise ValueError(f"the cut would take {need / 1e9:.1f} GB and {out.parent} has {free / 1e9:.1f} GB free"
                                 " — crop it, or fewer planes")
            _mosaic.to_tiff(f, ts, layout, out, channels=chans, planes=planes, crop=crop)
        return {"path": str(out), "bytes": out.stat().st_size}

    # -- the ROI store: {unit path: [roi, ...]} ---------------------------------
    def _load_store(self) -> dict:
        """The store as it is on disk. Read-only: a load never writes (the legacy migration
        used to, on a GET, outside the lock -- a concurrent PUT could be written over and
        hand-drawn ROIs lost; 2026-09-18 review)."""
        if not self.rois_path.exists():
            return {}
        try:
            data = json.loads(self.rois_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        src = data.get("source")
        if src and Path(src).name != self.mesc_path.name:
            # The sidecar is named after the recording's stem, so this can only happen when a
            # different recording shares the stem, or the file was copied. Foreign ROIs on the
            # wrong field are worse than none: refuse them, loudly.
            print(f"  {self.rois_path.name} was drawn on {Path(src).name}, not "
                  f"{self.mesc_path.name}: ignoring it. Move or rename it to reuse.", flush=True)
            return {}
        units = data.get("units")
        if isinstance(units, dict):
            return {k: v for k, v in units.items() if isinstance(v, list)}
        legacy = data.get("rois")
        if isinstance(legacy, list) and legacy:
            with self._file() as f:
                first = f.units()[0].path
            if not getattr(self.__class__, "_legacy_said", False):
                self.__class__._legacy_said = True
                print(f"  {self.rois_path.name}: {len(legacy)} ROIs in the old file-wide shape, "
                      f"shown on {first} until saved there; check they belong", flush=True)
            return {first: legacy, "_legacy": True}
        return {}

    def _load_rois(self, unit: str) -> list:
        return self._load_store().get(unit, [])

    def _save_store(self, store: dict):
        """Written through a temporary file and renamed: a crash mid-write would otherwise
        leave a truncated set, and the set is the only record of hand-drawn work."""
        self.rois_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.rois_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"source": str(self.mesc_path), "units": store}, indent=2), encoding="utf-8")
        tmp.replace(self.rois_path)

    # -- the view: where you were looking, saved by itself -------------------
    # Same idea as pupil-monitor's sidecar and the runner's session file: no button. Unit,
    # channel, frame, averaging window, contrast, zoom, trace mode -- written on every change
    # so reopening the file puts you back where you were.
    @property
    def view_path(self) -> Path:
        return self.rois_path.with_name(self.rois_path.stem.replace("_rois", "") + "_view.json")

    def _load_view(self):
        if not self.view_path.exists():
            return {}
        try:
            return json.loads(self.view_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_view(self, view):
        self.view_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.view_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"source": str(self.mesc_path), **view}, indent=1), encoding="utf-8")
        tmp.replace(self.view_path)

    def _download(self, body: bytes, ctype: str, filename: str):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _roi_traces(self, unit: str, ch: int, q=None):
        """Every ROI's time course from ONE pass over the recording.

        One pass, not one per ROI: the file is gigabytes, and reading it once per ROI would
        turn a dozen boutons into a dozen full reads of the same bytes.
        """
        rois = self._load_rois(unit)
        with self._file() as f:
            u = f.unit(unit)
            if not rois:
                return {"unit": u.path, "channel": ch, "frame_rate_hz": u.frame_rate_hz,
                        "names": [], "traces": []}
            masks = [_mask_of(r, u.height, u.width) for r in rois]
            areas = [int(m.sum()) for m in masks]
            # the darkest patch of the mean image rides along in the same pass: it is the
            # background the pipeline subtracts, and the dark current comes off its first frames
            with self._lock:
                mean_img = self._cache.get((str(self.mesc_path), unit, ch, "mean"))   # _mean_image's key
            if mean_img is None:
                mean_img = self._mean_image(unit, ch)
            params = self._dff_params(q)
            y0, x0, y1, x1 = darkest_patch(mean_img, params.bg_patch)
            # the raw means depend only on the ROI shapes and the background patch — a new q or
            # window recomputes dF/F from them instead of reading the recording again
            key = (str(self.mesc_path), unit, ch, "rawtraces", (y0, x0, y1, x1),
                   json.dumps([r.get("points") for r in rois]))
            with self._lock:
                hit = self._cache.get(key)
            if hit is None:
                patch = np.zeros((u.height, u.width), bool); patch[y0:y1, x0:x1] = True
                hit = _mask_means(f, unit, ch, masks + [patch]).astype(np.float64)
                with self._lock:
                    self._cache[key] = hit
            traces = list(hit[:-1])
        bg_trace = hit[-1]
        fs = u.frame_rate_hz
        # No rate, no dF/F: the baseline window is in seconds, and a guessed 30 Hz would turn
        # 60 s into 29 s at our 62 Hz and flatten every event, silently. Raw traces still come.
        r = (compute_dff(np.vstack(traces), bg_trace, fs, params, patch=(y0, x0, y1, x1))
             if fs else None)
        nan_rows = lambda a: [_rlist(t, 4) for t in a]                        # the head is NaN → null
        return {"unit": u.path, "channel": ch, "frame_rate_hz": u.frame_rate_hz,
                "names": [rr.get("name", f"roi{i}") for i, rr in enumerate(rois)],
                "areas_px": areas,
                "traces": [_rlist(t, 2) for t in traces],
                "bg_trace": _rlist(bg_trace, 2),
                "patch": [y0, x0, y1, x1],
                "dff": nan_rows(r.dff) if r else None,
                "baseline": nan_rows(r.baseline) if r else None,
                "background": _rlist(r.background, 4) if r else None,
                "dark": round(r.dark, 2) if r else None, "head": r.head if r else None,
                "eps": round(r.eps, 4) if r else None,
                "dff_unavailable": None if r else "the file states no frame rate",
                "params": {"quantile": params.quantile, "window_s": params.window_s,
                           "savgol": [params.savgol_window, params.savgol_order],
                           "bg_patch": params.bg_patch, "bg_sigma": params.bg_sigma,
                           "bg_degree": params.bg_degree, "bg_coef": params.bg_coef}}

    @staticmethod
    def _dff_params(q):
        """The pipeline's defaults, with the two knobs the page exposes."""
        p = DffParams()
        if not q:
            return p
        kw = {}
        if "q" in q:
            kw["quantile"] = min(0.99, max(0.01, float(q["q"][0])))
        if "win_s" in q:
            kw["window_s"] = max(1.0, float(q["win_s"][0]))
        return DffParams(**{**p.__dict__, **kw})

    def _export_csv(self, unit: str, ch: int):
        d = self._roi_traces(unit, ch)
        if not d["names"]:
            raise ValueError("no ROIs to export")
        fs = d["frame_rate_hz"] or 0.0
        has_dff = d["dff"] is not None
        head = (["frame", "time_s"] + [f"{n}_raw" for n in d["names"]]
                + ([f"{n}_dff" for n in d["names"]] + ["background"] if has_dff else []))
        lines = [",".join(head)]
        n = len(d["traces"][0])
        cell = lambda v, f: "" if v is None else f % v
        for i in range(n):
            row = [str(i), f"{i / fs:.4f}" if fs else ""]
            row += [f"{t[i]:.2f}" for t in d["traces"]]
            if has_dff:
                row += [cell(t[i], "%.4f") for t in d["dff"]]
                row.append(cell(d["background"][i], "%.2f"))
            lines.append(",".join(row))
        name = f"{self.mesc_path.stem}_{unit.replace('/', '_')}_ch{ch}_traces.csv"
        self._download(("\n".join(lines) + "\n").encode(), "text/csv", name)

    def _import_imagej(self, unit: str, data: bytes):
        """An ImageJ set ADDED to one unit's ROIs (Clear all first to replace). A name already on
        the unit gets a suffix, so nothing drawn here is overwritten by an import."""
        if not unit:
            raise ValueError("say which unit: /api/rois/import?unit=MSession_0/MUnit_3")
        if not data:
            raise ValueError("no file in the request")
        rois, skipped = rois_from_imagej(data)
        with self._store_lock:
            store = self._load_store()
            store.pop("_legacy", None)
            have = store.get(unit, [])
            taken = {r.get("name") for r in have}
            for r in rois:
                base, k = r["name"], 2
                while r["name"] in taken:
                    r["name"] = f"{base}_{k}"; k += 1
                taken.add(r["name"])
            store[unit] = have + rois
            self._save_store(store)
        self._json({"unit": unit, "imported": len(rois), "skipped": skipped, "total": len(have) + len(rois),
                    "path": str(self.rois_path)})

    def _export_imagej(self, unit: str):
        """One unit's ROI set as an ImageJ `.zip` — the format Fiji opens and our own pipeline
        reads, so a set drawn here can go straight into an analysis instead of being retyped."""
        try:
            import roifile
        except ImportError as exc:
            raise ValueError("the ImageJ export needs roifile — pip install mesc-io[imagej]") from exc
        if not unit:
            raise ValueError("say which unit: /api/export/rois.zip?unit=MSession_0/MUnit_3")
        rois = self._load_rois(unit)
        if not rois:
            raise ValueError(f"{unit} has no ROIs to export")
        out = io.BytesIO()
        made = []
        for i, r in enumerate(rois):
            pts = np.asarray(r.get("points", []), dtype=np.float32)
            ij = roifile.ImagejRoi.frompoints(pts)
            ij.name = str(r.get("name", f"roi{i}"))
            made.append(ij)
        import zipfile
        with zipfile.ZipFile(out, "w") as zf:
            for ij in made:
                zf.writestr(f"{ij.name}.roi", ij.tobytes())
        self._download(out.getvalue(), "application/zip",
                       f"{self.mesc_path.stem}_{unit.replace('/', '_')}_rois.zip")

    def _describe(self):
        key = (str(self.mesc_path), "describe")
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        out = self._describe_uncached()
        with self._lock:
            self._cache[key] = out
        return out

    def _metadata(self, unit_path):
        """Every attribute the file carries for one unit, decoded, nothing filtered.

        The reader surfaces fifteen of the two hundred and seventy-eight attributes a MESc unit
        holds, which is the right number for code — the rest are format versions, display
        colours and LUT bounds. It is the wrong number for a person deciding whether something
        matters, so this returns all of them and lets the eye do the choosing.

        Grouped by where they live (the unit, its channels, its axes, its curves) because the
        flat list is unreadable, and with the byte-array strings decoded, since Femtonics
        stores text as UTF-16 that prints as "M E S c   4 . 0" if taken literally.
        """
        import h5py
        import numpy as np

        def val(v):
            # h5py hands back an `Empty` for a null attribute — `PointsPositions0..7` are
            # empty unless someone marked points on the rig — and it is not JSON.
            if isinstance(v, h5py.Empty):
                return None
            # a numpy scalar (a bool, an int64, a float32) is not JSON either; a .mesc rarely has
            # one, a pipeline's master file (np.bool_ `is_ignored`) does
            if isinstance(v, np.generic) and not isinstance(v, (np.bytes_, np.str_)):
                return v.item()
            if isinstance(v, bytes):
                return v.decode("utf-8", "replace").rstrip("\x00")
            if isinstance(v, np.ndarray):
                # Femtonics stores text as an integer array, and not always the same integer:
                # `Channel_0_Name` is uint8 ("UG"), `ExperimenterSetupID` is int16. `bytes()`
                # on a multi-byte dtype reads the padding as characters, so each element is
                # narrowed to its low byte first — which is what the file means, since every
                # code point here is ASCII.
                if v.dtype.kind in "iu" and v.size > 1:
                    try:
                        raw = np.asarray(v).ravel()
                        t = bytes(int(x) & 0xFF for x in raw if 0 < int(x) < 256)
                        t = t.decode("utf-8", "replace").rstrip("\x00")
                        if t.strip() and all(ch.isprintable() for ch in t):
                            return t
                    except Exception:
                        pass
                if v.size > 24:
                    return f"<{v.size} values, {v.dtype}>"
                return [val(x) for x in np.ravel(v)]
            if isinstance(v, (np.integer, np.floating)):
                return v.item()
            return v

        def bucket(k):
            if k.startswith("Channel_"):
                return f"channel {k.split('_')[1]}"
            if k[:1] in "XYZ" and "Axis" in k:
                return f"axis {k[0]}"
            if k.startswith("Points"):
                return "points"
            if k.startswith(("Creating", "Experimenter")):
                return "who wrote it"
            if k.startswith(("Measurement", "Comment", "Uuid", "SpaceName", "Type")):
                return "measurement"
            return "other"

        if not self._is_mesc:
            # another recording: whatever attributes it states for the unit, grouped the same way
            with self._file() as f:
                ua = getattr(f, "unit_attributes", None)
                attrs = ua(unit_path) if ua else {}
            if attrs is None:
                return {"error": f"no such unit: {unit_path}"}
            groups = {}
            for k in sorted(attrs):
                groups.setdefault(bucket(k), {})[k] = val(attrs[k])
            return {"unit": unit_path, "session": {}, "groups": groups, "curves": {},
                    "n_attributes": sum(len(v) for v in groups.values())}
        with self._file() as f, h5py.File(self.mesc_path, "r") as h5:
            if unit_path not in h5:
                return {"error": f"no such unit: {unit_path}"}
            g = h5[unit_path]
            groups = {}
            for k in sorted(g.attrs):
                groups.setdefault(bucket(k), {})[k] = val(g.attrs[k])
            curves = {}
            for c in sorted(x for x in g if x.startswith("Curve_")):
                ca = {k: val(g[c].attrs[k]) for k in sorted(g[c].attrs)}
                d = g[c].get("CurveDataYRawData")
                ca["_n_points"] = int(d.size) if d is not None and d.size else 0
                curves[c] = ca
            sess = unit_path.split("/")[0]
            session = {k: val(h5[sess].attrs[k]) for k in sorted(h5[sess].attrs)}
        return {"unit": unit_path, "session": session, "groups": groups, "curves": curves,
                "n_attributes": sum(len(v) for v in groups.values())}

    def _describe_uncached(self):
        with self._file() as f:
            units = [{
                "path": u.path, "name": u.name, "session": u.session,
                "frames": u.n_frames, "height": u.height, "width": u.width,
                "frame_rate_hz": u.frame_rate_hz, "duration_s": u.duration_s,
                "pixel_size_um": u.pixel_size_um, "pixel_size_y_um": u.pixel_size_y_um,
                "z_step_um": u.z_step_um, "comment": u.comment,
                "channels": [c.name for c in u.channels],
                "luts": [list(c.lut) if c.lut else None for c in u.channels],
                "colours": [c.colour for c in u.channels],
                "stage_um": u.stage_um,
                "stage_rel_um": u.stage_rel_um,
                "laser_pockels": u.laser_pockels,
                "pmt_reference_voltage": u.pmt_reference_voltage,
                "laser_im_percent": getattr(u, "laser_im_percent", None),
                "acquired_bits": u.acquired_bits,
                "z0_um": u.z0_um, "z_origin_um": u.z_origin_um,
                "info": [list(r) for r in u.info],
            } for u in f.units()]
        # `mesc-io check` reads a .mesc's own attributes; another recording has no such report
        findings = mesc_check(self.mesc_path).findings if self._is_mesc else []
        return {"file": self.mesc_path.name, "path": str(self.mesc_path), "units": units,
                "findings": [{"level": x.level, "code": x.code, "message": x.message,
                              "units": list(x.units)} for x in findings]}

    @staticmethod
    def _window(q):
        """``?vmin=&vmax=`` (reader units) -> a fixed window; otherwise ``?lo=&hi=`` percentiles."""
        if "vmin" in q and "vmax" in q:
            return ("fixed", float(q["vmin"][0]), float(q["vmax"][0]))
        return ("pct", float(q.get("lo", ["1"])[0]), float(q.get("hi", ["99.5"])[0]))

    def _volume(self, unit, ch, q):
        """A z-stack, whole, as 8-bit voxels for the browser to render in 3D.

        One window for the whole stack, on percentiles of all of it: windowing slice by slice
        would brighten the empty ones and flatten the depth that the 3D view is there to show.
        The voxel size travels with it — x and y from the pixel size, z from the slice step —
        because a stack of thirty 1 µm slices over a 65 µm field is a slab, not a cube, and
        drawn as a cube every axon in it would run at the wrong angle.

        Only for a z-stack: a recording's third axis is time, and a 5000-frame "volume" of it
        is neither small nor meaningful. Above ``MAX_VOLUME_VOXELS`` the frame is block-averaged
        in x and y by an integer factor, which is returned rather than hidden.

        ``?share=n`` says this channel is one of n going to the GPU together (the two-colour
        overlay): the budget is divided by n. The factor depends only on the unit's size and n,
        so every channel asked for with the same n comes back on the same grid, voxel for voxel;
        each still has its own window, since a red channel ten times brighter than the green
        would otherwise leave the green black.
        """
        win = self._window(q)
        share = int(q.get("share", ["1"])[0])
        if not 1 <= share <= MAX_VOLUME_SHARE:
            raise ValueError(f"share={share} is outside 1..{MAX_VOLUME_SHARE}")
        budget = MAX_VOLUME_VOXELS // share
        with self._file() as f:
            u = f.unit(unit)
            if not u.z_step_um:
                raise ValueError(f"{unit} is not a z-stack — its third axis is time, "
                                 "and there is no volume to show")
            k = 1
            while u.n_frames * (u.height // k) * (u.width // k) > budget:
                k += 1
            # the block-averaged volume does not depend on the window: kept, so moving the floor
            # or the window re-maps it to bytes (~40 ms) instead of reading the stack (~0.5 s)
            vkey = (str(self.mesc_path), unit, ch, "volume", k)
            with self._lock:
                vol = self._cache.get(vkey)
            if vol is None:
                hh, ww = (u.height // k) * k, (u.width // k) * k
                c = u.channels[ch]
                vol = np.empty((u.n_frames, hh // k, ww // k), dtype=np.float32)
                for z0 in range(0, u.n_frames, 64):
                    block = clamp_raw(f.read(unit, channel=ch, frames=slice(z0, z0 + 64),
                                             reader_units=False, max_gb=None)[:, :hh, :ww], c.limits)
                    m = block.reshape(len(block), hh // k, k, ww // k, k).sum(axis=(2, 4), dtype=np.int64) / (k * k)
                    vol[z0:z0 + len(block)] = m * float(c.scale) + float(c.offset)
                with self._lock:
                    self._cache[vkey] = vol
        if win[0] == "fixed":
            lo, hi = win[1], win[2]
        else:
            sample = vol[:, ::max(1, vol.shape[1] // 128), ::max(1, vol.shape[2] // 128)]
            lo, hi = np.percentile(sample, [win[1], win[2]])
        if hi <= lo:
            hi = lo + 1.0
        body = (np.clip((vol - lo) / (hi - lo), 0, 1) * 255).astype(np.uint8).tobytes()
        px = u.pixel_size_um or 1.0
        py = u.pixel_size_y_um or px
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Volume-Shape", f"{vol.shape[0]},{vol.shape[1]},{vol.shape[2]}")
        self.send_header("X-Voxel-Um", f"{u.z_step_um},{py * k},{px * k}")
        self.send_header("X-Downsample", str(k))
        self.send_header("X-Window", f"{lo},{hi}")
        self.end_headers()
        self.wfile.write(body)

    def _frame(self, unit, ch, i, q):
        """One frame — or the mean of ``n`` frames centred on it (``?proj=max``: their maximum).

        A single raw frame of a dim bouton is mostly shot noise; averaging a short window
        while scrubbing is what makes the structure visible without committing to the whole
        recording's mean. The window is clipped at the ends, never padded, so the first and
        last frames average fewer neighbours rather than borrowing invented ones. In a z-stack
        the maximum over a slab of slices is what makes a sparse axon read as a line instead
        of a few dots — what a map of a mosaic needs.
        """
        n = max(1, min(MAX_AVG_FRAMES, int(float(q.get("n", ["1"])[0]))))
        op = "max" if q.get("proj", ["mean"])[0] == "max" else "mean"
        with self._file() as f:
            u = f.unit(unit)
            if not (0 <= i < u.n_frames):
                raise ValueError(f"frame {i} is outside 0..{u.n_frames - 1}")
            lo = max(0, i - n // 2)
            hi = min(u.n_frames, lo + n)
            lo = max(0, hi - n)
            img = (f.read(unit, channel=ch, frames=slice(lo, hi), reader_units=True, max_gb=MAX_READ_GB)[0]
                   if n == 1 else _reduce(f, unit, ch, slice(lo, hi), op))
        win = self._window(q)
        if win[0] == "pct":                    # one stretch for the whole recording, not per frame
            # ?win_unit= takes the stretch from another unit: a mosaic's tiles share the first one's
            win = ("fixed", *self._unit_window((q.get("win_unit") or [unit])[0], ch, win[1], win[2], n, op))
        # the floor / ceiling actually used, in reader units: a host switching from auto to a fixed window
        # starts from the picture already on screen (X-Window, as /api/volume sends it)
        self._send(_png(img, win), "image/png", headers={"X-Window": f"{float(win[1]):.6g},{float(win[2]):.6g}"})

    def _frames(self, unit, ch, start, q):
        """A block of frames for playback: what /api/frame gives for start, start+1, … — the same
        averaging window, the same display window, the same 0…255 pixels as its PNG — as raw bytes
        in one answer. One round trip per block instead of per frame is what lets a lab PC on a
        network drive play without stalls; no PNG to encode or decode either."""
        n = max(1, min(MAX_AVG_FRAMES, int(float(q.get("n", ["1"])[0]))))
        op = "max" if q.get("proj", ["mean"])[0] == "max" else "mean"
        count = max(1, min(MAX_STREAM_FRAMES, int(float(q.get("count", ["16"])[0]))))
        with self._file() as f:
            u = f.unit(unit)
            if not (0 <= start < u.n_frames):
                raise ValueError(f"frame {start} is outside 0..{u.n_frames - 1}")
            count = min(count, u.n_frames - start)
            if n == 1:
                imgs = f.read(unit, channel=ch, frames=slice(start, start + count), reader_units=True,
                              max_gb=MAX_READ_GB)
            else:                                   # each frame its own centred window, as /api/frame
                imgs = []
                for i in range(start, start + count):
                    lo = max(0, i - n // 2)
                    hi = min(u.n_frames, lo + n)
                    imgs.append(_reduce(f, unit, ch, slice(max(0, hi - n), hi), op))
                imgs = np.stack(imgs)
            h, w = u.height, u.width
        win = self._window(q)
        if win[0] == "pct":
            win = ("fixed", *self._unit_window((q.get("win_unit") or [unit])[0], ch, win[1], win[2], n, op))
        body = _to_u8(imgs, float(win[1]), float(win[2])).tobytes()
        self._send(body, "application/octet-stream",
                   headers={"X-Frames": f"{start},{count},{h},{w}",
                            "X-Window": f"{float(win[1]):.6g},{float(win[2]):.6g}"})

    #: How many frames (or n-frame averages) the whole-recording percentile window is taken from.
    PCT_SAMPLE = 64

    def _unit_window(self, unit, ch, p_lo, p_hi, n=1, op="mean"):
        """The percentile window of a whole recording, for frames shown one after another.

        Stretching each frame on its own percentiles made the picture flicker while scrubbing:
        a frame with a bright transient was dimmed to fit it, the next was brightened again,
        so brightness on screen said nothing about brightness in the tissue. Instead the window
        comes from ``PCT_SAMPLE`` frames spread evenly over the unit — averaged in groups of
        ``n`` when the view averages, since a mean of n frames has less noise and so tighter
        percentiles than a single one (or maximised, when the view projects a slab: a maximum is
        brighter than any one slice) — and every frame is drawn through it. Cached per unit,
        channel, percentiles, n and the projection.
        """
        key = (str(self.mesc_path), unit, ch, "pctwin", float(p_lo), float(p_hi), int(n), op)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        with self._file() as f:
            u = f.unit(unit)
            k = max(1, min(self.PCT_SAMPLE, u.n_frames // max(1, n)))
            starts = np.unique(np.linspace(0, max(0, u.n_frames - n), k).astype(int))
            imgs = []
            for s0 in starts:
                im = (_reduce(f, unit, ch, slice(s0, s0 + n), op) if n > 1 else
                      f.read(unit, channel=ch, frames=slice(s0, s0 + 1), reader_units=True, max_gb=MAX_READ_GB)[0])
                imgs.append(np.asarray(im, np.float32)[::2, ::2])   # every other pixel: plenty for a percentile
        lo, hi = (float(v) for v in np.percentile(np.stack(imgs), [p_lo, p_hi]))
        if hi <= lo:
            hi = lo + 1.0
        with self._lock:
            self._cache[key] = (lo, hi)
        return lo, hi

    def _pixel(self, unit, ch, q):
        """The value under the cursor, in reader units — of the frame window on screen, or of
        the mean image. A 3×3 patch is read, not one pixel, so a hover across a noisy field
        reads something a person can use; the single pixel is returned beside it."""
        x, y = int(float(q["x"][0])), int(float(q["y"][0]))
        n = max(1, min(MAX_AVG_FRAMES, int(float(q.get("n", ["1"])[0]))))
        if "i" not in q:
            # the projection on screen — mean or max — from the same cache the picture came from;
            # keyed without the mode, it missed every time (a fresh 300-frame mean per hover) and
            # in max mode answered with the mean's value
            mode = "max" if q.get("mode", ["mean"])[0] == "max" else "mean"
            with self._lock:
                img = self._cache.get((str(self.mesc_path), unit, ch, mode))
            if img is None:
                img = self._mean_image(unit, ch, mode)
        else:
            i = int(float(q["i"][0]))
            with self._file() as f:
                u = f.unit(unit)
                if not (0 <= i < u.n_frames):
                    raise ValueError(f"frame {i} is outside 0..{u.n_frames - 1}")
                lo = max(0, i - n // 2); hi = min(u.n_frames, lo + n); lo = max(0, hi - n)
                img = (f.read(unit, channel=ch, frames=slice(lo, hi), reader_units=True, max_gb=MAX_READ_GB)[0]
                       if n == 1 else _reduce(f, unit, ch, slice(lo, hi)))
        h, w = img.shape
        if not (0 <= x < w and 0 <= y < h):
            raise ValueError(f"({x}, {y}) is outside the {w}x{h} field")
        patch = img[max(0, y - 1):y + 2, max(0, x - 1):x + 2]
        return self._json({"x": x, "y": y, "value": round(float(img[y, x]), 2),
                           "patch_mean": round(float(patch.mean()), 2)})

    def _thumb(self, unit, ch, q):
        """A mean image shrunk for the unit list. Block-mean downsample, numpy only.

        Built from 40 frames, not the 300 the full mean uses: at 96 px nobody can tell, and on
        a 30-unit file the list would otherwise wait on thirty 300-frame reads from the HDD.
        """
        key = (str(self.mesc_path), unit, ch, "thumb")
        with self._lock:
            img = self._cache.get(key)
        if img is None:
            with self._file() as f:
                u = f.unit(unit)
                idx = np.unique(np.linspace(0, u.n_frames - 1, min(40, u.n_frames)).astype(int))
                img = _reduce(f, unit, ch, idx)
            with self._lock:
                self._cache[key] = img
        h, w = img.shape
        k = max(1, int(np.ceil(max(h, w) / 96)))
        hh, ww = (h // k) * k, (w // k) * k
        small = img[:hh, :ww].reshape(hh // k, k, ww // k, k).mean(axis=(1, 3))
        self._send(_png(small, self._window(q)), "image/png")

    def _mean_image(self, unit, ch, mode="mean"):
        """The whole third axis collapsed into one picture — averaged, or its brightest.

        A mean is the right collapse for a recording: it averages the noise away and what is
        left is the field. It is the wrong one for a z-stack, where a bouton lives in three or
        four slices out of thirty and is diluted sevenfold by the ones it is absent from. A
        maximum keeps it. Both are offered because both axes exist in these files.
        """
        key = (str(self.mesc_path), unit, ch, mode)
        with self._file() as f:
            u = f.unit(unit)
            idx = np.unique(np.linspace(0, u.n_frames - 1, min(300, u.n_frames)).astype(int))
            img = _reduce(f, unit, ch, idx, "max" if mode == "max" else "mean")
        with self._lock:
            self._cache[key] = img
        return img

    def _mean(self, unit, ch, q):
        mode = "max" if q.get("mode", ["mean"])[0] == "max" else "mean"
        key = (str(self.mesc_path), unit, ch, mode)
        with self._lock:
            img = self._cache.get(key)
        if img is None:
            img = self._mean_image(unit, ch, mode)
        self._send(_png(img, self._window(q)), "image/png")

    def _trace(self, unit, ch, q):
        """The time course of a small disc — click a bouton, see whether it does anything.

        Streamed unit by unit rather than read whole: a recording is gigabytes and this has to
        answer while someone is still looking at the screen.
        """
        x, y = float(q["x"][0]), float(q["y"][0])        # where it was clicked, sub-pixel
        r = float(q.get("r", ["3"])[0])
        with self._file() as f:
            u = f.unit(unit)
            yy, xx = np.mgrid[0:u.height, 0:u.width]
            mask = (yy + 0.5 - y) ** 2 + (xx + 0.5 - x) ** 2 <= r * r      # pixel centres within r
            if not mask.any():
                raise ValueError(f"({x}, {y}) is outside the {u.width}x{u.height} field")
            trace = _mask_means(f, unit, ch, [mask])[0]
        return self._json({"unit": u.path, "channel": ch, "x": x, "y": y, "r": r,
                           "frame_rate_hz": u.frame_rate_hz,
                           "values": _rlist(trace, 2)})


PRIVATE_FLAGS = {          # how each browser is asked for a window that remembers nothing
    "Google Chrome": "--incognito",
    "Brave Browser": "--incognito",
    "Microsoft Edge": "--inprivate",
    "Chromium": "--incognito",
    "Firefox": "-private-window",
}


def open_private(url: str) -> str:
    """Open *url* in a private window. Returns what actually happened, in words.

    Private on purpose: the viewer is opened dozens of times a day against different
    recordings, and a normal window turns that into a history full of `127.0.0.1:8020` entries
    that all look the same and none of which can be gone back to. A private window also starts
    with an empty page state every time, so a stale cached page cannot be mistaken for the
    current recording.

    Nothing of value is lost by it: the regions live in a file on disk, served by this process,
    not in the browser's storage.

    Falls back to the default browser, and SAYS so — a viewer that silently opens the wrong
    kind of window is worse than one that tells you it could not find Chrome.
    """
    if sys.platform == "darwin":
        for app, flag in PRIVATE_FLAGS.items():
            if not Path(f"/Applications/{app}.app").is_dir():
                continue
            try:
                subprocess.Popen(["open", "-na", app, "--args", flag, url],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return f"{app}, private window"
            except OSError:
                continue
        # Safari has no command-line switch for a private window, so it is not attempted:
        # opening a normal Safari window while claiming privacy would be the worst outcome.
        webbrowser.open(url)
        return "default browser (no Chrome/Firefox/Edge found — NOT private)"
    if sys.platform.startswith("win"):
        # Windows: the browsers are not on PATH; look where their installers put them.
        env = os.environ
        for base, rel, flag, label in (
                ("ProgramFiles", ("Google", "Chrome", "Application", "chrome.exe"), "--incognito", "Chrome"),
                ("ProgramFiles(x86)", ("Google", "Chrome", "Application", "chrome.exe"), "--incognito", "Chrome"),
                ("LocalAppData", ("Google", "Chrome", "Application", "chrome.exe"), "--incognito", "Chrome"),
                ("ProgramFiles(x86)", ("Microsoft", "Edge", "Application", "msedge.exe"), "--inprivate", "Edge"),
                ("ProgramFiles", ("Microsoft", "Edge", "Application", "msedge.exe"), "--inprivate", "Edge"),
                ("ProgramFiles", ("Mozilla Firefox", "firefox.exe"), "-private-window", "Firefox")):
            exe = Path(env.get(base, ""), *rel)
            if env.get(base) and exe.is_file():
                try:
                    subprocess.Popen([str(exe), flag, url],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return f"{label}, private window"
                except OSError:
                    continue
        webbrowser.open(url)
        return "default browser (no Chrome/Edge/Firefox found — NOT private)"
    for exe, flag in (("google-chrome", "--incognito"), ("chromium", "--incognito"),
                      ("firefox", "-private-window")):
        try:
            subprocess.Popen([exe, flag, url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return f"{exe}, private window"
        except OSError:
            continue
    webbrowser.open(url)
    return "default browser (NOT private)"


STATE_DIR = Path.home() / "mesc-viewer"


def default_rois_path(mesc_path: Path) -> Path:
    """Where a recording's ROI set and view live when --rois is not given: one folder in the
    home directory, not beside the recording (raw data is not ours to add files to, and its
    disk is often read-only or simply not ours) and not the working directory (launched from
    home, every recording left two files in its root). A set already in the working directory,
    where versions up to 0.3.8 wrote it, is still used, so nothing drawn there is lost."""
    name = f"{Path(mesc_path).stem}_rois.json"
    old = Path.cwd() / name
    if old.exists() and not (STATE_DIR / name).exists():
        return old
    return STATE_DIR / name


class _Server(ThreadingHTTPServer):
    # The listen backlog is 5 by default: a mosaic asks for every tile's frame at once, the unit
    # list for every thumbnail, and on a reload both arrive together — the sixth connection was
    # reset by the kernel and its picture never came. Room for a page's worth.
    request_queue_size = 128


def make_server(mesc_path: Path, port: int = 8020, rois_path: Path = None, *, opener=None,
                epochs=None) -> "_Server":
    """A viewer server for one recording, bound to 127.0.0.1:`port`, not yet serving.

    The public way for a HOST — a program that knows more about the recording than the file
    does — to run the viewer:

    * `opener`: a zero-argument callable returning an object with `MescFile`'s reading interface
      (usually a `MescFile` subclass) — for a recording that is not a `.mesc`, e.g. a pipeline's
      master file. None opens `mesc_path` as a `.mesc`.
    * `epochs`: a callable taking a unit path (``MSession_0/MUnit_3``) and returning time bands
      ``[{"start": frame, "end": frame, "label": str, "kind": str, "title": str}]`` in the unit's
      own frame index, end exclusive; drawn on the traces under a **Stimuli** toggle. None = none.

    Each server gets its own handler class, so two viewers in one process never share a
    recording, an opener or a cache. The recording is opened once here, so a file that cannot
    be read fails before the browser does. Call ``serve_forever()`` on the result.
    """
    mesc_path = Path(mesc_path)
    handler = type("ViewerHandler", (_Handler,), {
        "mesc_path": mesc_path,
        "rois_path": Path(rois_path) if rois_path else default_rois_path(mesc_path),
        "_opener": staticmethod(opener) if opener is not None else None,
        "_epochs": staticmethod(epochs) if epochs is not None else None,
        "_cache": _BoundedCache(),
    })
    with (opener() if opener is not None else MescFile(mesc_path)) as f:   # fail here, not in the browser
        handler.n_units = len(f.units())
    # Threaded, and it matters: on a 30-unit recording the page asks for 30 thumbnails at once
    # and Chrome opens six connections for them. A single-threaded server with its five-deep
    # backlog answered the first, queued four, and REFUSED the rest -- the page sat blank and
    # curl got "connection refused" while the process was busy at 65 % CPU. Each request opens
    # its own MescFile, so there is no shared handle to protect.
    httpd = _Server(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    return httpd


def serve(mesc_path: Path, port: int = 8020, open_browser: bool = True,
          rois_path: Path = None, *, opener=None, epochs=None, label: str = None) -> None:
    """Serve the viewer until ctrl-c. `opener` and `epochs` as in `make_server`; `label` is what
    the start line calls the recording (default: the file name)."""
    httpd = make_server(mesc_path, port, rois_path, opener=opener, epochs=epochs)
    h = httpd.RequestHandlerClass
    url = f"http://127.0.0.1:{port}/"
    print(f"  {label or Path(mesc_path).name}: {h.n_units} units  →  {url}   (ctrl-c to stop)")
    if rois_path or opener is not None:
        print(f"  ROIs: {h.rois_path}")
    if open_browser:
        def _launch():
            print(f"  opening: {open_private(url)}", flush=True)
        threading.Timer(0.6, _launch).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped")
    finally:
        httpd.server_close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mesc", type=Path)
    ap.add_argument("--port", type=int, default=8020)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--rois", type=Path, default=None,
                    help="where the ROI set lives (default: ~/mesc-viewer/<name>_rois.json)")
    a = ap.parse_args()
    if not a.mesc.exists():
        print(f"  not found: {a.mesc}")
        return 1
    serve(a.mesc, a.port, not a.no_browser, a.rois)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
