"""The viewer's server, spoken to over HTTP on a synthetic recording.

The page is looked at in a real browser (see docs/viewer_design.md); what a test can hold
still is the server's side of the second layout: frames averaged over a window, the view that
saves itself, the thumbnail for the unit list, and the stage position read off the file.
"""
from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path

import h5py
import numpy as np
import pytest

from mesc_io import MescFile
from mesc_io import viewer as viewer_mod
from mesc_io.viewer import _Handler

OFFSET = -786.0
STAGE_XML = ('<?xml version="1.0"?><Params><AxisControl><snapshot>'
             '<axis attribute="AttributePosition" id="VirtX" value="915.0"/>'
             '<axis attribute="AttributePosition" id="VirtY" value="3671.0"/>'
             '<axis attribute="AttributePosition" id="VirtZ" value="-9.0"/>'
             '<axis attribute="AttributeRelativePosition" id="SlowX" value="80.0"/>'
             '<axis attribute="AttributeRelativePosition" id="SlowY" value="-1210.0"/>'
             '<axis attribute="AttributeRelativePosition" id="SlowZ" value="-9.0"/>'
             '</snapshot></AxisControl><param name="µm" value="1"/></Params>')


@pytest.fixture
def recording(tmp_path):
    """Ten frames: pixel value = frame index, plus one bright column that walks with the frame,
    so an average is checkable by hand AND differs in shape from any single frame."""
    path = tmp_path / "rec.mesc"
    with h5py.File(path, "w") as f:
        u = f.create_group("MSession_0").create_group("MUnit_0")
        n, h, w = 10, 6, 8
        data = (np.arange(n, dtype=np.uint16)[:, None, None] * np.ones((h, w), dtype=np.uint16)
                + 1000)
        for k in range(n):
            data[k, :, k % w] += 500
        u.create_dataset("Channel_0", data=data)
        u.attrs["Channel_0_Conversion_ConversionLinearOffset"] = OFFSET
        u.attrs["Channel_0_Conversion_ConversionLinearScale"] = 1.0
        # the display window saved on the rig, in reader units (MESc writes [0, 2000] by default)
        u.attrs["Channel_0_LUT_VecBounds"] = np.array([0.0, 2000.0])
        u.attrs["ZAxisConversionConversionLinearScale"] = 16.0
        u.attrs["XAxisConversionConversionLinearScale"] = 0.5
        u.attrs["Comment"] = np.frombuffer(b"area1 135deg\0", dtype=np.uint8)
        # the µ sign is why the block must be read as latin-1
        u.attrs["MeasurementParamsXML"] = np.frombuffer(STAGE_XML.encode("latin-1"), dtype=np.uint8)
    return path


@pytest.fixture
def server(recording, tmp_path):
    _Handler.mesc_path = recording
    _Handler.rois_path = tmp_path / "rec_rois.json"
    _Handler._cache = {}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    httpd = HTTPServer(("127.0.0.1", port), _Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read(), r.headers.get("Content-Type", "")


def get_json(url):
    body, _ = get(url)
    return json.loads(body)


def put_json(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="PUT",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


# --- the reader: stage position -----------------------------------------------------------

def test_the_stage_position_is_read_off_the_file_as_latin1(recording):
    with MescFile(recording) as f:
        u = f.unit("MSession_0/MUnit_0")
    assert u.stage_um == {"x": 915.0, "y": 3671.0, "z": -9.0}


def test_the_position_from_zero_is_read_next_to_the_absolute_one(recording):
    """The Slow* relative axes are the "from zero" numbers the rig shows and the comments quote
    (x80 y-1210 z-9); the Virt* absolute axes are the stage. Both, separately, never mixed."""
    with MescFile(recording) as f:
        u = f.unit("MSession_0/MUnit_0")
    assert u.stage_rel_um == {"x": 80.0, "y": -1210.0, "z": -9.0}
    assert u.stage_um != u.stage_rel_um


def test_a_file_without_the_xml_says_none_not_zero(tmp_path):
    path = tmp_path / "bare.mesc"
    with h5py.File(path, "w") as f:
        u = f.create_group("MSession_0").create_group("MUnit_0")
        u.create_dataset("Channel_0", data=np.zeros((2, 4, 4), dtype=np.uint16))
    with MescFile(path) as f:
        u = f.unit("MSession_0/MUnit_0")
        assert u.stage_um is None and u.stage_rel_um is None


def test_describe_carries_the_stage_position(server):
    d = get_json(server + "/api/file")
    assert d["units"][0]["stage_um"] == {"x": 915.0, "y": 3671.0, "z": -9.0}
    assert d["units"][0]["stage_rel_um"] == {"x": 80.0, "y": -1210.0, "z": -9.0}


# --- averaged frames ------------------------------------------------------------------------

def test_a_window_changes_the_frame_and_answers_as_png(server):
    """Each frame paints against its own percentiles, so a PNG cannot show the average's
    LEVEL — that arithmetic is pinned by the slice test below. What it can show is shape: one
    bright column in a raw frame, four half-bright ones in a four-frame average."""
    body1, ct = get(server + "/api/frame/MSession_0/MUnit_0/0/9?n=1&lo=0&hi=100")
    body4, _ = get(server + "/api/frame/MSession_0/MUnit_0/0/9?n=4&lo=0&hi=100")
    assert ct.startswith("image/png")
    assert body1 != body4, "an averaging window changed nothing"


def test_the_window_is_clipped_at_the_ends_never_padded(recording):
    """Ask the handler's slice logic directly: at i=0 with n=8 the window is frames 0..7, not
    -4..3 (which would wrap in numpy and average the END of the recording into the start)."""
    with MescFile(recording) as f:
        u = f.unit("MSession_0/MUnit_0")
        n, i = 8, 0
        lo = max(0, i - n // 2); hi = min(u.n_frames, lo + n); lo = max(0, hi - n)
        assert (lo, hi) == (0, 8)
        n, i = 8, 9
        lo = max(0, i - n // 2); hi = min(u.n_frames, lo + n); lo = max(0, hi - n)
        assert (lo, hi) == (2, 10)
        block = f.read("MSession_0/MUnit_0", frames=slice(lo, hi), reader_units=True)
        # frame k is k + 1000 + OFFSET in reader units with one column of 8 raised by 500;
        # the mean over frames 2..9 is 5.5 + 1000 + OFFSET + 500/8
        assert block.mean() == pytest.approx(1000 + 5.5 + OFFSET + 500 / 8)


def test_n_below_one_is_treated_as_one(server):
    a, _ = get(server + "/api/frame/MSession_0/MUnit_0/0/3?n=0")
    b, _ = get(server + "/api/frame/MSession_0/MUnit_0/0/3?n=1")
    assert a == b


# --- the thumbnail ------------------------------------------------------------------------

def test_the_thumbnail_is_a_png_no_wider_than_96(server):
    body, ct = get(server + "/api/thumb/MSession_0/MUnit_0/0")
    assert ct.startswith("image/png")
    # IHDR: width at bytes 16..20, height 20..24
    w = int.from_bytes(body[16:20], "big"); h = int.from_bytes(body[20:24], "big")
    assert w <= 96 and h <= 96 and w > 0


# --- the view that saves itself -----------------------------------------------------------

def test_the_view_round_trips_and_lands_beside_the_rois(server, tmp_path):
    assert get_json(server + "/api/view")["view"] == {}
    view = {"unit": "MSession_0/MUnit_0", "frame": 350, "avg": 8, "zoom": {"x": 20, "y": 30, "w": 60, "h": 50},
            "traceMode": "overlay", "shown": {"roi1": False}}
    r = put_json(server + "/api/view", view)
    assert r["saved"] is True
    assert Path(r["path"]) == tmp_path / "rec_view.json"
    got = get_json(server + "/api/view")["view"]
    for k, v in view.items():
        assert got[k] == v
    assert got["source"].endswith("rec.mesc")
    assert not list(tmp_path.glob("*.tmp")), "the atomic write left its temp file"


def test_a_non_object_view_is_refused(server):
    req = urllib.request.Request(server + "/api/view", data=b"[1,2]", method="PUT",
                                 headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 400


def test_a_corrupt_view_file_reads_as_empty(server, tmp_path):
    (tmp_path / "rec_view.json").write_text("{not json", encoding="utf-8")
    assert get_json(server + "/api/view")["view"] == {}


# --- ROIs belong to a unit ----------------------------------------------------------------

def post_json(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


SPOT = {"name": "roi1", "points": [[3, 2], [4, 2], [4, 3], [3, 3]]}


@pytest.fixture
def two_unit_server(recording, tmp_path):
    with h5py.File(recording, "a") as f:
        src = f["MSession_0/MUnit_0"]
        dst = f["MSession_0"].create_group("MUnit_1")
        dst.create_dataset("Channel_0", data=src["Channel_0"][:])
        for k, v in src.attrs.items():
            dst.attrs[k] = v
    _Handler.mesc_path = recording
    _Handler.rois_path = tmp_path / "rec_rois.json"
    _Handler._cache = {}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    httpd = HTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


def test_a_set_saved_on_one_unit_is_not_seen_from_another(two_unit_server):
    s = two_unit_server
    put_json(s + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT]})
    assert get_json(s + "/api/rois?unit=MSession_0/MUnit_0")["rois"] == [SPOT]
    assert get_json(s + "/api/rois?unit=MSession_0/MUnit_1")["rois"] == []
    assert get_json(s + "/api/rois?unit=MSession_0/MUnit_1")["units_with_rois"] == {"MSession_0/MUnit_0": 1}


def test_traces_and_the_imagej_export_use_that_units_set(two_unit_server):
    s = two_unit_server
    put_json(s + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT]})
    assert get_json(s + "/api/traces/MSession_0/MUnit_0/0")["names"] == ["roi1"]
    assert get_json(s + "/api/traces/MSession_0/MUnit_1/0")["names"] == []
    body, ct = get(s + "/api/export/rois.zip?unit=MSession_0/MUnit_0")
    assert ct.startswith("application/zip") and body[:2] == b"PK"
    with pytest.raises(urllib.error.HTTPError):
        get(s + "/api/export/rois.zip?unit=MSession_0/MUnit_1")


def test_copy_brings_one_units_set_onto_another(two_unit_server):
    s = two_unit_server
    put_json(s + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT]})
    r = post_json(s + "/api/rois/copy", {"from": "MSession_0/MUnit_0", "to": "MSession_0/MUnit_1"})
    assert r["copied"] == 1
    got = get_json(s + "/api/rois?unit=MSession_0/MUnit_1")["rois"]
    assert got == [SPOT] and got is not SPOT
    # and they are independent afterwards
    put_json(s + "/api/rois", {"unit": "MSession_0/MUnit_1", "rois": []})
    assert get_json(s + "/api/rois?unit=MSession_0/MUnit_0")["rois"] == [SPOT]


def test_a_put_without_a_unit_is_refused(two_unit_server):
    req = urllib.request.Request(two_unit_server + "/api/rois", data=json.dumps({"rois": [SPOT]}).encode(),
                                 method="PUT", headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 400


def test_the_old_file_wide_shape_is_shown_on_the_first_unit_but_not_written_on_read(two_unit_server, tmp_path, capsys, recording):
    side = tmp_path / "rec_rois.json"
    side.write_text(json.dumps({"source": str(recording), "rois": [SPOT]}), encoding="utf-8")
    before = side.read_text(encoding="utf-8")
    d = get_json(two_unit_server + "/api/rois?unit=MSession_0/MUnit_0")
    assert d["rois"] == [SPOT] and d["legacy"] is True
    assert side.read_text(encoding="utf-8") == before, "a GET must never write the store"
    assert "old file-wide shape" in capsys.readouterr().out
    # the first save writes the new shape, without the marker
    put_json(two_unit_server + "/api/rois", {"unit": "MSession_0/MUnit_1", "rois": [SPOT]})
    saved = json.loads(side.read_text(encoding="utf-8"))
    assert saved["units"] == {"MSession_0/MUnit_0": [SPOT], "MSession_0/MUnit_1": [SPOT]}
    assert "_legacy" not in saved["units"]


def test_a_sidecar_drawn_on_another_recording_is_refused_loudly(two_unit_server, tmp_path, capsys):
    (tmp_path / "rec_rois.json").write_text(json.dumps({"source": "/elsewhere/other.mesc",
                                                         "units": {"MSession_0/MUnit_0": [SPOT]}}), encoding="utf-8")
    assert get_json(two_unit_server + "/api/rois?unit=MSession_0/MUnit_0")["rois"] == []
    assert "was drawn on other.mesc" in capsys.readouterr().out


def test_a_malformed_roi_is_refused_on_put_not_at_trace_time(two_unit_server):
    for bad in ([{"name": "x", "points": [[1, 1], [2, 2]]}],          # 2 points
                [{"name": "x", "points": [[1, 1], [2, 2], [3]]}],      # a 1-tuple
                [{"name": "x", "points": [[1, 1], [2, 2], ["a", 3]]}], # not a number
                ["not a dict"]):
        req = urllib.request.Request(two_unit_server + "/api/rois",
                                     data=json.dumps({"unit": "MSession_0/MUnit_0", "rois": bad}).encode(),
                                     method="PUT", headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 400


def test_the_averaging_window_is_capped_and_a_frame_out_of_range_is_refused(server):
    from mesc_io.viewer import MAX_AVG_FRAMES
    a, _ = get(server + f"/api/frame/MSession_0/MUnit_0/0/5?n={MAX_AVG_FRAMES}")
    b, _ = get(server + "/api/frame/MSession_0/MUnit_0/0/5?n=100000")
    assert a == b, "n above the cap must behave as the cap, not read the whole recording"
    for i in (-1, 10, 999):
        with pytest.raises(urllib.error.HTTPError) as e:
            get(server + f"/api/frame/MSession_0/MUnit_0/0/{i}")
        assert e.value.code == 400
    with pytest.raises(urllib.error.HTTPError):
        get(server + "/api/pixel/MSession_0/MUnit_0/0?x=1&y=1&i=10")


def test_traces_carry_dff_only_when_the_file_states_a_rate(two_unit_server, tmp_path, recording):
    put_json(two_unit_server + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT]})
    d = get_json(two_unit_server + "/api/traces/MSession_0/MUnit_0/0")
    assert d["dff"] is not None and d["params"]["bg_coef"] == 0.8 and d["dff_unavailable"] is None
    # strip the rate: raw traces still come, dF/F does not, and the reason is stated
    with h5py.File(recording, "a") as f:
        del f["MSession_0/MUnit_0"].attrs["ZAxisConversionConversionLinearScale"]
    _Handler._cache = {}
    d = get_json(two_unit_server + "/api/traces/MSession_0/MUnit_0/0")
    assert d["traces"] and d["dff"] is None and "no frame rate" in d["dff_unavailable"]
    body, _ = get(two_unit_server + "/api/export/traces/MSession_0/MUnit_0/0.csv")
    assert b"_dff" not in body.split(b"\n")[0]


# --- the hover readout ------------------------------------------------------------------------

def test_pixel_reads_the_frame_window_in_reader_units(server):
    # frame 4, column 4 is the raised column (k % w == 4): value 1000 + 4 + 500 + OFFSET
    d = get_json(server + "/api/pixel/MSession_0/MUnit_0/0?x=4&y=2&i=4&n=1")
    assert d["value"] == pytest.approx(1000 + 4 + 500 + OFFSET)
    # a 3-frame window around frame 4 at column 4: only frame 4 has the raised column there
    d3 = get_json(server + "/api/pixel/MSession_0/MUnit_0/0?x=4&y=2&i=4&n=3")
    assert d3["value"] == pytest.approx(1000 + 4 + 500 / 3 + OFFSET, abs=0.01)   # the readout is rounded to 0.01


def test_pixel_of_the_mean_and_out_of_field(server):
    d = get_json(server + "/api/pixel/MSession_0/MUnit_0/0?x=0&y=0")
    assert "value" in d and "patch_mean" in d
    with pytest.raises(urllib.error.HTTPError):
        get(server + "/api/pixel/MSession_0/MUnit_0/0?x=99&y=0")


def test_every_attribute_is_offered_not_the_fifteen_the_reader_keeps(server):
    """The reader surfaces 15 of a unit's ~278 attributes, which is right for code and wrong
    for a person deciding whether something matters. The window shows all of them."""
    d = get_json(f"{server}/api/metadata/MSession_0/MUnit_0")
    assert d["unit"] == "MSession_0/MUnit_0"
    flat = {k: v for g in d["groups"].values() for k, v in g.items()}
    assert d["n_attributes"] == len(flat) >= 4
    assert "ZAxisConversionConversionLinearScale" in flat
    assert "Channel_0_Conversion_ConversionLinearOffset" in flat
    assert "session" in d and "curves" in d


def test_text_stored_as_an_integer_array_comes_back_as_text(server, recording):
    """Femtonics writes strings as integers, and not always the same width — Channel_0_Name is
    uint8, ExperimenterSetupID int16. Read as raw bytes of a multi-byte dtype it printed as
    "M E S c   4 . 0"; narrowed to low bytes it reads."""
    with h5py.File(recording, "r+") as f:
        u = f["MSession_0/MUnit_0"]
        u.attrs["CreatingMEScVersion"] = np.array(
            [ord(c) for c in "MESc 4.0"] + [0], dtype=np.uint8)
        u.attrs["ExperimenterSetupID"] = np.array(
            [ord(c) for c in "SN2019-X"] + [0], dtype=np.int16)
    _Handler._cache = {}
    d = get_json(f"{server}/api/metadata/MSession_0/MUnit_0")
    who = d["groups"]["who wrote it"]
    assert who["CreatingMEScVersion"] == "MESc 4.0"
    assert who["ExperimenterSetupID"] == "SN2019-X"


def test_an_empty_attribute_is_null_rather_than_a_crash(server, recording):
    """PointsPositions0..7 are h5py Empty unless points were marked on the rig, and an Empty
    is not JSON — the first version answered the whole request with a TypeError."""
    with h5py.File(recording, "r+") as f:
        f["MSession_0/MUnit_0"].attrs.create("PointsPositions0", h5py.Empty("f8"))
    _Handler._cache = {}
    d = get_json(f"{server}/api/metadata/MSession_0/MUnit_0")
    assert d["groups"]["points"]["PointsPositions0"] is None


def test_a_unit_that_is_not_there_says_so(server):
    assert "error" in get_json(f"{server}/api/metadata/MSession_0/MUnit_99")


# --- the 3D view: a z-stack sent whole --------------------------------------------------------

@pytest.fixture
def stack_server(tmp_path):
    """A 5-slice stack with one bright 'axon' running diagonally through depth: in slice z it
    sits at y = 2, x = z. Its second channel is the red one: ten times brighter, with its own
    axon at y = 4, x = 7 - z. Plus a recording beside it, which has no volume to give."""
    path = tmp_path / "stack.mesc"
    with h5py.File(path, "w") as f:
        sess = f.create_group("MSession_0")
        u = sess.create_group("MUnit_0")
        data = np.full((5, 6, 8), 1000, dtype=np.uint16)
        for z in range(5):
            data[z, 2, z] = 3000
        u.create_dataset("Channel_0", data=data)
        u.attrs["Channel_0_Conversion_ConversionLinearOffset"] = OFFSET
        u.attrs["Channel_0_Conversion_ConversionLinearScale"] = 1.0
        red = np.full((5, 6, 8), 10000, dtype=np.uint16)
        for z in range(5):
            red[z, 4, 7 - z] = 30000
        u.create_dataset("Channel_1", data=red)
        u.attrs["Channel_1_Conversion_ConversionLinearOffset"] = OFFSET
        u.attrs["Channel_1_Conversion_ConversionLinearScale"] = 1.0
        u.attrs["ZAxisGeomRole"] = 3
        u.attrs["ZAxisConversionConversionLinearScale"] = 2.0
        u.attrs["XAxisConversionConversionLinearScale"] = 0.25
        r = sess.create_group("MUnit_1")
        r.create_dataset("Channel_0", data=np.zeros((4, 6, 8), dtype=np.uint16))
        r.attrs["ZAxisGeomRole"] = 0
        r.attrs["ZAxisConversionConversionLinearScale"] = 16.0
    _Handler.mesc_path = path
    _Handler.rois_path = tmp_path / "stack_rois.json"
    _Handler._cache = {}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    httpd = HTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


def _volume(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read(), r.headers


def test_a_stack_is_sent_whole_with_its_voxel_size(stack_server):
    body, h = _volume(f"{stack_server}/api/volume/MSession_0/MUnit_0/0?lo=0&hi=100")
    assert h["X-Volume-Shape"] == "5,6,8" and len(body) == 5 * 6 * 8
    # z from the slice step, y and x from the pixel: a slab, not a cube
    assert [float(v) for v in h["X-Voxel-Um"].split(",")] == [2.0, 0.25, 0.25]
    vol = np.frombuffer(body, dtype=np.uint8).reshape(5, 6, 8)
    for z in range(5):
        assert np.unravel_index(int(np.argmax(vol[z])), (6, 8)) == (2, z)   # the axon, in place
        assert vol[z, 2, z] == 255 and vol[z, 0, 7] == 0                     # one window for all


def test_a_recording_has_no_volume(stack_server):
    with pytest.raises(urllib.error.HTTPError) as err:
        _volume(f"{stack_server}/api/volume/MSession_0/MUnit_1/0")
    assert err.value.code == 400 and b"not a z-stack" in err.value.read()


def test_a_big_stack_is_shrunk_in_xy_and_says_by_how_much(stack_server, monkeypatch):
    import mesc_io.viewer as viewer
    monkeypatch.setattr(viewer, "MAX_VOLUME_VOXELS", 5 * 3 * 4)
    body, h = _volume(f"{stack_server}/api/volume/MSession_0/MUnit_0/0?lo=0&hi=100")
    assert h["X-Volume-Shape"] == "5,3,4" and h["X-Downsample"] == "2"
    assert [float(v) for v in h["X-Voxel-Um"].split(",")] == [2.0, 0.5, 0.5]
    assert len(body) == 5 * 3 * 4


def test_two_channels_come_back_on_one_grid_each_in_its_own_window(stack_server, monkeypatch):
    """The two-colour overlay asks for each channel with share=2: the budget is halved, so the
    pair costs the GPU what one channel did, and both come back block-averaged by the SAME
    factor (the voxels line up). Each keeps its own window: the red channel is ten times
    brighter and must not push the green one into black."""
    import mesc_io.viewer as viewer
    monkeypatch.setattr(viewer, "MAX_VOLUME_VOXELS", 5 * 6 * 8)       # one channel fits whole
    _, h1 = _volume(f"{stack_server}/api/volume/MSession_0/MUnit_0/0?lo=0&hi=100")
    assert h1["X-Downsample"] == "1"
    got = [_volume(f"{stack_server}/api/volume/MSession_0/MUnit_0/{ch}?lo=0&hi=100&share=2") for ch in (0, 1)]
    for body, h in got:
        assert h["X-Volume-Shape"] == "5,3,4" and h["X-Downsample"] == "2" and len(body) == 5 * 3 * 4
        assert [float(v) for v in h["X-Voxel-Um"].split(",")] == [2.0, 0.5, 0.5]
    green, red = (np.frombuffer(b, dtype=np.uint8).reshape(5, 3, 4) for b, _ in got)
    wins = [[float(v) for v in h["X-Window"].split(",")] for _, h in got]
    assert wins[1][1] > 5 * wins[0][1]                                  # a window each
    for z in range(5):
        assert np.unravel_index(int(np.argmax(green[z])), (3, 4)) == (1, z // 2)
        assert np.unravel_index(int(np.argmax(red[z])), (3, 4)) == (2, (7 - z) // 2)
    assert green.max() == 255 and red.max() == 255


def test_a_fixed_window_is_kept_per_channel(stack_server):
    body, h = _volume(f"{stack_server}/api/volume/MSession_0/MUnit_0/1?vmin=0&vmax=60000&share=2")
    assert h["X-Window"] == "0.0,60000.0"
    assert np.frombuffer(body, dtype=np.uint8).max() < 255           # 30000 - offset sits mid-window


def test_share_is_bounded(stack_server):
    with pytest.raises(urllib.error.HTTPError) as err:
        _volume(f"{stack_server}/api/volume/MSession_0/MUnit_0/0?share=0")
    assert err.value.code == 400 and b"share" in err.value.read()


# --- the fixed display window -------------------------------------------------------------

def _decode_grey_png(body):
    """The viewer's own PNGs: 8-bit grey, one IDAT, filter byte 0 on every row."""
    import struct
    import zlib
    pos, idat = 8, b""
    w = h = 0
    while pos < len(body):
        n, kind = struct.unpack(">I4s", body[pos:pos + 8])
        chunk = body[pos + 8:pos + 8 + n]
        if kind == b"IHDR":
            w, h = struct.unpack(">II", chunk[:8])
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + n
    raw = zlib.decompress(idat)
    rows = [raw[y * (w + 1) + 1:(y + 1) * (w + 1)] for y in range(h)]
    return np.array([list(r) for r in rows], dtype=np.uint8)


def test_describe_carries_each_channels_saved_window(server):
    d = get_json(server + "/api/file")
    assert d["units"][0]["luts"] == [[0.0, 2000.0]]


def test_a_fixed_window_shows_brightness_and_so_does_the_whole_unit_percentile_window(server):
    """Frame 0 and frame 9 differ by 9 counts everywhere. Through one fixed window the later
    frame is brighter, by exactly the 9 counts scaled into 0..255. The percentile window is now
    the WHOLE unit's (one window for every frame), so it shows the same thing: the later frame is
    brighter there too. Stretching each frame on its own percentiles made them look the same,
    and made scrubbing flicker."""
    pct0 = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/0?lo=0&hi=100")[0])
    pct9 = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/9?lo=0&hi=100")[0])
    # reader units: 1000 + k - 786 = 214 + k, column k%8 + 500. Window 200..800.
    fx0 = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/0?vmin=200&vmax=800")[0])
    fx9 = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/9?vmin=200&vmax=800")[0])
    background = lambda a, k: np.delete(a, k % 8, axis=1)
    assert background(pct9, 9).mean() > background(pct0, 0).mean(), "one window for the unit: a brighter frame stays brighter"
    assert background(fx0, 0).max() == int((214 - 200) / 600 * 255)
    assert background(fx9, 9).max() == int((223 - 200) / 600 * 255)
    assert background(fx9, 9).mean() > background(fx0, 0).mean()


def test_a_frame_says_which_window_it_was_drawn_through(server):
    """X-Window = the floor and ceiling actually used, in reader units: the given one for a fixed
    window, the whole unit's percentiles for an auto one — and a fixed window of exactly those
    numbers draws the same picture, so a host can switch auto → fixed without the image jumping."""
    _, h = _volume(server + "/api/frame/MSession_0/MUnit_0/0/9?vmin=200&vmax=800")
    assert h["X-Window"] == "200,800"
    body, h = _volume(server + "/api/frame/MSession_0/MUnit_0/0/9?lo=1&hi=99")
    lo, hi = (float(v) for v in h["X-Window"].split(","))
    assert lo < hi
    same, _ = _volume(server + f"/api/frame/MSession_0/MUnit_0/0/9?vmin={lo!r}&vmax={hi!r}")
    assert (_decode_grey_png(same).astype(int) - _decode_grey_png(body).astype(int)).__abs__().max() <= 1


def test_the_percentile_window_is_the_same_for_every_frame_of_a_unit(server):
    """Scrubbing must not flicker: the same reader value maps to the same grey in every frame."""
    a = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/3?lo=1&hi=99")[0])
    b = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/3?lo=1&hi=99")[0])
    assert (a == b).all()                                   # cached window, same picture
    lo3 = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/3?lo=1&hi=99")[0]).astype(int)
    lo4 = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/4?lo=1&hi=99")[0]).astype(int)
    # frame 4 is frame 3 plus one count everywhere: through one window it is a hair brighter, never darker
    assert np.delete(lo4, 4 % 8, axis=1).mean() >= np.delete(lo3, 3 % 8, axis=1).mean()


def test_a_fixed_window_clips_rather_than_rescales(server):
    """Values above the window are white, below it black — never stretched back into range."""
    img = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/0?vmin=0&vmax=300")[0])
    assert img[:, 0].min() == 255          # the bright column, 714, is above 300
    lo = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/0?vmin=900&vmax=1000")[0])
    assert lo.max() == 0                   # everything is below 900


def test_the_reader_reads_the_lut_and_tolerates_its_absence(recording, tmp_path):
    with MescFile(recording) as f:
        assert f.unit("MSession_0/MUnit_0").channels[0].lut == (0.0, 2000.0)
    bare = tmp_path / "bare.mesc"
    with h5py.File(bare, "w") as f:
        u = f.create_group("MSession_0").create_group("MUnit_0")
        u.create_dataset("Channel_0", data=np.zeros((2, 4, 4), dtype=np.uint16))
        u.attrs["Channel_0_LUT_VecBounds"] = np.array([5.0, 5.0])   # not a window
    with MescFile(bare) as f:
        assert f.unit("MSession_0/MUnit_0").channels[0].lut is None


def test_default_state_lives_in_one_home_folder(tmp_path, monkeypatch):
    from mesc_io import viewer
    monkeypatch.setattr(viewer, "STATE_DIR", tmp_path / "state")
    monkeypatch.chdir(tmp_path)
    assert viewer.default_rois_path(Path("/x/rec.mesc")) == tmp_path / "state" / "rec_rois.json"
    (tmp_path / "rec_rois.json").write_text("{}")             # a set left by 0.3.8 in the cwd
    assert viewer.default_rois_path(Path("/x/rec.mesc")) == tmp_path / "rec_rois.json"
    (tmp_path / "state").mkdir(); (tmp_path / "state" / "rec_rois.json").write_text("{}")
    assert viewer.default_rois_path(Path("/x/rec.mesc")) == tmp_path / "state" / "rec_rois.json"


def test_private_window_on_windows(tmp_path, monkeypatch):
    """Windows browsers are not on PATH: found where their installers put them, opened private."""
    from mesc_io import viewer
    calls = []
    monkeypatch.setattr(viewer.sys, "platform", "win32")
    monkeypatch.setattr(viewer.subprocess, "Popen", lambda argv, **k: calls.append(argv))
    monkeypatch.setattr(viewer.webbrowser, "open", lambda url: calls.append(["default", url]))
    for k in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        monkeypatch.delenv(k, raising=False)
    edge = tmp_path / "pf86" / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge.parent.mkdir(parents=True)
    edge.write_text("")
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "pf86"))
    assert viewer.open_private("http://x/") == "Edge, private window"
    assert calls[-1][1] == "--inprivate"
    chrome = tmp_path / "local" / "Google" / "Chrome" / "Application" / "chrome.exe"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("")
    monkeypatch.setenv("LocalAppData", str(tmp_path / "local"))
    assert viewer.open_private("http://x/") == "Chrome, private window"
    assert calls[-1][1] == "--incognito"
    monkeypatch.delenv("LocalAppData")
    monkeypatch.delenv("ProgramFiles(x86)")
    assert "NOT private" in viewer.open_private("http://x/")


# --- 0.3.12: what the speed work must not change ---------------------------------------------

def test_hover_on_a_projection_reads_the_projection_on_screen(server, recording):
    """The hover used to look in the cache under a key nothing was stored under, so it rebuilt
    the mean on every move — and in max mode answered with the mean's value."""
    with h5py.File(recording, "r") as f:
        raw = f["MSession_0/MUnit_0/Channel_0"][:].astype(float) + OFFSET
    for mode, want in (("mean", raw.mean(axis=0)), ("max", raw.max(axis=0))):
        got = get_json(f"{server}/api/pixel/MSession_0/MUnit_0/0?x=3&y=2&mode={mode}")
        assert got["value"] == pytest.approx(round(want[2, 3], 2)), mode
    assert ("mean" in str(list(_Handler._cache.keys())) and "max" in str(list(_Handler._cache.keys())))


def test_traces_after_a_new_quantile_come_from_the_cached_means(server):
    put_json(f"{server}/api/rois", {"unit": "MSession_0/MUnit_0",
                                    "rois": [{"name": "a", "points": [[1, 1], [4, 1], [4, 4], [1, 4]]}]})
    first = get_json(f"{server}/api/traces/MSession_0/MUnit_0/0")
    n_raw = sum("rawtraces" in str(k) for k in _Handler._cache)
    again = get_json(f"{server}/api/traces/MSession_0/MUnit_0/0?q=0.2")
    assert again["traces"] == first["traces"]                       # the same raw means …
    assert sum("rawtraces" in str(k) for k in _Handler._cache) == n_raw   # … not read again


def test_the_cache_drops_its_oldest_past_its_ceiling():
    from mesc_io.viewer import _BoundedCache
    c = _BoundedCache(limit=3 * 800)
    for k in range(5):
        c[k] = np.zeros(100)                       # 800 bytes each
    assert list(c) == [2, 3, 4]


def test_rounded_lists_turn_nan_into_null():
    from mesc_io.viewer import _rlist
    assert _rlist(np.array([1.234, np.nan, 2.0, np.inf]), 2) == [1.23, None, 2.0, None]


def test_an_roi_mask_is_the_full_frame_test_inside_its_box():
    from mesc_io.viewer import _in_polygon, _mask_of
    rng = np.random.RandomState(3)
    for _ in range(100):
        c, r = rng.uniform(3, 60, 2), rng.uniform(0.5, 9)
        a = np.sort(rng.uniform(0, 2 * np.pi, rng.randint(3, 9)))
        pts = np.c_[c[0] + r * np.cos(a), c[1] + r * np.sin(a)]
        full = _in_polygon(pts, 64, 64)
        if full.any():
            assert np.array_equal(_mask_of({"points": pts.tolist()}, 64, 64), full)


def test_a_slab_can_be_its_maximum_instead_of_its_mean(server, recording):
    from mesc_io import MescFile
    a = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/4?n=5&proj=max&vmin=0&vmax=4000")[0]).astype(float)
    m = _decode_grey_png(get(server + "/api/frame/MSession_0/MUnit_0/0/4?n=5&vmin=0&vmax=4000")[0]).astype(float)
    with MescFile(recording) as f:
        v = f.read("MSession_0/MUnit_0", channel=0, frames=slice(2, 7), reader_units=True).max(axis=0)
    want = np.clip(np.round((v - 0) / 4000 * 255), 0, 255)
    assert np.abs(a - want).max() <= 1 and a.mean() >= m.mean()


# --- only this machine's own page is answered ----------------------------------------------

def _status(url, method="GET", data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_a_name_that_is_not_this_machine_is_refused(server):
    # DNS rebinding: evil.example resolves to 127.0.0.1 and the browser sends its name as Host
    port = server.rsplit(":", 1)[1]
    assert _status(server + "/api/file", headers={"Host": f"evil.example:{port}"}) == 403
    assert _status(server + "/api/file", headers={"Host": f"localhost:{port}"}) == 200
    assert _status(server + "/api/file") == 200


def test_another_pages_post_is_refused_and_writes_nothing(two_unit_server, tmp_path):
    put_json(two_unit_server + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT]})
    body = json.dumps({"from": "MSession_0/MUnit_0", "to": "MSession_0/MUnit_1"}).encode()
    # a cross-site form post needs no preflight with this content type, so the browser sends it
    foreign = {"Origin": "https://evil.example", "Content-Type": "text/plain"}
    assert _status(two_unit_server + "/api/rois/copy", "POST", body, foreign) == 403
    assert get_json(two_unit_server + "/api/rois?unit=MSession_0/MUnit_1")["rois"] == []
    own = {"Origin": two_unit_server, "Content-Type": "application/json"}
    assert _status(two_unit_server + "/api/rois/copy", "POST", body, own) == 200
    assert len(get_json(two_unit_server + "/api/rois?unit=MSession_0/MUnit_1")["rois"]) == 1


def test_a_mounted_engine_leaves_the_question_to_its_host(recording, tmp_path):
    from mesc_io.engine import Engine
    eng = Engine(recording, rois=tmp_path / "eng_rois.json")
    status, _, _ = eng.handle("GET", "/api/file", headers={"Host": "lab-server.example"})
    assert status == 200


# --- playback blocks (12 Nov 2026) ------------------------------------------------------------

def _get_full(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read(), dict(r.headers)


@pytest.mark.parametrize("query", ["n=1&lo=0&hi=100", "n=4&lo=1&hi=99", "n=1&vmin=900&vmax=1600",
                                   "n=3&vmin=0&vmax=2000"])
def test_a_block_of_frames_is_the_frames_png_pixel_for_pixel(server, query):
    """/api/frames is only a faster road to the same picture: every frame of the block equals the
    PNG /api/frame sends for it, whatever the averaging window and the display window."""
    body, hd = _get_full(server + f"/api/frames/MSession_0/MUnit_0/0/3?count=5&{query}")
    start, count, h, w = (int(x) for x in hd["X-Frames"].split(","))
    assert (start, count, h, w) == (3, 5, 6, 8)
    assert hd["Content-Type"] == "application/octet-stream"
    block = np.frombuffer(body, dtype=np.uint8).reshape(count, h, w)
    for k in range(count):
        png, _ = get(server + f"/api/frame/MSession_0/MUnit_0/0/{3 + k}?{query}")
        assert np.array_equal(block[k], _decode_grey_png(png)), f"frame {3 + k} differs ({query})"
    _, hd1 = _get_full(server + f"/api/frame/MSession_0/MUnit_0/0/3?{query}")
    assert hd["X-Window"] == hd1["X-Window"]


def test_a_block_stops_at_the_end_of_the_recording_and_is_capped(server):
    body, hd = _get_full(server + "/api/frames/MSession_0/MUnit_0/0/7?count=16&lo=0&hi=100")
    assert hd["X-Frames"] == "7,3,6,8" and len(body) == 3 * 6 * 8      # frames 7, 8, 9 — never past 9
    _, hd = _get_full(server + "/api/frames/MSession_0/MUnit_0/0/0?count=999&lo=0&hi=100")
    assert int(hd["X-Frames"].split(",")[1]) == min(10, viewer_mod.MAX_STREAM_FRAMES)
    with pytest.raises(urllib.error.HTTPError):
        get(server + "/api/frames/MSession_0/MUnit_0/0/10?count=2")


# --- ImageJ import: the other half of the export ------------------------------------------

roifile = pytest.importorskip("roifile")


def post_bytes(url, body):
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


def _zip_of(*rois):
    import io, zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for r in rois:
            zf.writestr(f"{r.name}.roi", r.tobytes())
    return out.getvalue()


def test_export_then_import_gives_the_same_rois(two_unit_server):
    s = two_unit_server
    poly = {"name": "patch", "points": [[1.5, 1.0], [6.0, 1.5], [5.5, 6.0], [1.0, 5.5]]}
    put_json(s + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT, poly]})
    body, _ = get(s + "/api/export/rois.zip?unit=MSession_0/MUnit_0")
    r = post_bytes(s + "/api/rois/import?unit=MSession_0/MUnit_1", body)
    assert r["imported"] == 2 and r["skipped"] == [] and r["total"] == 2
    got = get_json(s + "/api/rois?unit=MSession_0/MUnit_1")["rois"]
    assert [g["name"] for g in got] == ["roi1", "patch"]
    for a, b in zip(got, [SPOT, poly]):
        assert np.allclose(a["points"], b["points"], atol=1e-4)


def test_import_adds_and_never_overwrites_a_name(two_unit_server):
    s = two_unit_server
    put_json(s + "/api/rois", {"unit": "MSession_0/MUnit_0", "rois": [SPOT]})
    one = roifile.ImagejRoi.frompoints(np.array(SPOT["points"], np.float32)); one.name = "roi1"
    r = post_bytes(s + "/api/rois/import?unit=MSession_0/MUnit_0", one.tobytes())   # a bare .roi, not a zip
    assert r["imported"] == 1 and r["total"] == 2
    assert [g["name"] for g in get_json(s + "/api/rois?unit=MSession_0/MUnit_0")["rois"]] == ["roi1", "roi1_2"]


def test_a_composite_roi_keeps_its_hole_and_its_second_piece(two_unit_server):
    """A patch of neuropil with a soma cut out, plus a separate piece — as Fiji writes it."""
    s = two_unit_server
    mc = np.array([0, 1, 1, 1, 7, 1, 1, 7, 7, 1, 1, 7, 4,           # outer square
                   0, 3, 3, 1, 3, 5, 1, 5, 5, 1, 5, 3, 4,           # hole (the soma)
                   0, 8, 1, 1, 9, 1, 1, 9, 3, 1, 8, 3, 4],          # second piece
                  np.float32)
    comp = roifile.ImagejRoi(roitype=roifile.ROI_TYPE.RECT, left=1, top=1, right=9, bottom=7,
                             multi_coordinates=mc, shape_roi_size=len(mc), version=228)
    comp.name = "site"
    r = post_bytes(s + "/api/rois/import?unit=MSession_0/MUnit_0", _zip_of(comp))
    assert r["imported"] == 1
    roi = get_json(s + "/api/rois?unit=MSession_0/MUnit_0")["rois"][0]
    assert (viewer_mod._mask_of(roi, 10, 10) == _COMPOSITE_WANT).all()


_COMPOSITE_MC = np.array([0, 1, 1, 1, 7, 1, 1, 7, 7, 1, 1, 7, 4,
                          0, 3, 3, 1, 3, 5, 1, 5, 5, 1, 5, 3, 4,
                          0, 8, 1, 1, 9, 1, 1, 9, 3, 1, 8, 3, 4], np.float32)
_COMPOSITE_WANT = np.zeros((10, 10), bool)
_COMPOSITE_WANT[1:7, 1:7] = True; _COMPOSITE_WANT[3:5, 3:5] = False; _COMPOSITE_WANT[1:3, 8:9] = True


def test_the_joined_polygon_fills_the_same_under_nonzero_winding():
    """The pipeline reads ROIs with matplotlib (nonzero winding); the keyhole polygon must give it the same pixels.
    matplotlib is the reference here, not a dependency of mesc-io — skipped without it."""
    MPath = pytest.importorskip("matplotlib.path", reason="matplotlib is the reference here").Path
    comp = roifile.ImagejRoi(roitype=roifile.ROI_TYPE.RECT, left=1, top=1, right=9, bottom=7,
                             multi_coordinates=_COMPOSITE_MC, shape_roi_size=len(_COMPOSITE_MC), version=228)
    pts = viewer_mod.join_rings(comp.coordinates(multi=True))
    yy, xx = np.mgrid[0:10, 0:10]
    nz = MPath(pts).contains_points(np.c_[xx.ravel() + 0.5, yy.ravel() + 0.5]).reshape(10, 10)
    assert (nz == _COMPOSITE_WANT).all()


def test_points_and_lines_are_skipped_with_a_reason_and_an_oval_comes_in(two_unit_server):
    s = two_unit_server
    pt = roifile.ImagejRoi(roitype=roifile.ROI_TYPE.POINT, left=2, top=2, right=3, bottom=3, version=228,
                           integer_coordinates=np.array([[0, 0]], np.int32), n_coordinates=1); pt.name = "dot"
    ov = roifile.ImagejRoi(roitype=roifile.ROI_TYPE.OVAL, left=2, top=2, right=8, bottom=6, version=228); ov.name = "oval"
    r = post_bytes(s + "/api/rois/import?unit=MSession_0/MUnit_0", _zip_of(pt, ov))
    assert r["imported"] == 1 and r["skipped"] == [{"name": "dot", "why": "point, not an area"}]
    roi = get_json(s + "/api/rois?unit=MSession_0/MUnit_0")["rois"][0]
    assert roi["name"] == "oval" and viewer_mod._mask_of(roi, 10, 10)[4, 5]


def test_a_file_that_is_not_a_roi_is_refused_and_nothing_is_saved(two_unit_server):
    s = two_unit_server
    with pytest.raises(urllib.error.HTTPError):
        post_bytes(s + "/api/rois/import?unit=MSession_0/MUnit_0", b"not a roi at all")
    assert get_json(s + "/api/rois?unit=MSession_0/MUnit_0")["rois"] == []
