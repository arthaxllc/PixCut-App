"""Offline regression tests for protocol safety, alpha compositing, CLI, and kiosk audit fixes.

All tests run 100% offline with in-memory fake transports and temporary files;
no USB hardware, serial/BLE device, or network socket is touched.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util
import io
import json
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image
import usb.core

from pixcut import cli as pixcut_cli
from pixcut import image_to_cut, logging_utils, orchestrator
from pixcut.framing import chunk_payload, parse_balanced_json
from pixcut.image_to_cut import LayoutCanvas, _load_rgba, _threshold_print_alpha, process_images
from pixcut.orchestrator import (
    JobConfig,
    PixcutClient,
    TransferError,
    _describe_alerts,
    _extract_alert_codes,
    run_job_session,
)
from pixcut.svg_to_plt import convert_svg_to_plt


class _SilentLogger:
    keep_json = True

    def log_bytes(self, *args, **kwargs):
        pass

    def log_json(self, *args, **kwargs):
        pass

    def log_text_block(self, *args, **kwargs):
        pass

    def describe(self) -> str:
        return "(memory)"


class _ScriptedTransport:
    def __init__(self, reads=None, timeout_ms: int = 500):
        self.cfg = SimpleNamespace(
            out_ep=0x06,
            in_ep=0x86,
            data_out_ep=0x04,
            data_in_ep=0x84,
            timeout_ms=timeout_ms,
        )
        self.writes = []
        self._reads = list(reads or [])

    def open(self):
        pass

    def close(self):
        pass

    def write(self, data: bytes, endpoint=None) -> int:
        self.writes.append((endpoint, bytes(data)))
        return len(data)

    def read(self, size: int = 4096, timeout_ms=None, endpoint=None) -> bytes:
        if self._reads:
            item = self._reads.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                return item(size=size, timeout_ms=timeout_ms, endpoint=endpoint)
            return bytes(item)
        return b""


def _install_skimage_fallback_if_missing():
    """Provide a minimal bounding-contour find_contours stub when scikit-image is absent."""
    if importlib.util.find_spec("skimage") is not None:
        return None

    skimage_mod = types.ModuleType("skimage")
    measure_mod = types.ModuleType("skimage.measure")

    def _find_contours(array, level=0.5):
        mask = np.asarray(array) > level
        ys, xs = np.where(mask)
        if len(xs) == 0:
            return []
        y0, y1 = float(ys.min()) - 0.5, float(ys.max()) + 0.5
        x0, x1 = float(xs.min()) - 0.5, float(xs.max()) + 0.5
        return [np.array([[y0, x0], [y0, x1], [y1, x1], [y1, x0], [y0, x0]], dtype=float)]

    measure_mod.find_contours = _find_contours  # type: ignore[attr-defined]
    skimage_mod.measure = measure_mod  # type: ignore[attr-defined]
    saved = {k: sys.modules.get(k) for k in ("skimage", "skimage.measure")}
    sys.modules["skimage"] = skimage_mod
    sys.modules["skimage.measure"] = measure_mod
    return saved


def _restore_modules(saved):
    if not saved:
        return
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


def _load_server_module_offline():
    """Import server.py offline, supplying lightweight FastAPI/Pydantic stubs if absent."""
    saved = {}
    need_fastapi = importlib.util.find_spec("fastapi") is None
    need_pydantic = importlib.util.find_spec("pydantic") is None

    if need_fastapi:
        for name in (
            "fastapi",
            "fastapi.middleware",
            "fastapi.middleware.cors",
            "fastapi.responses",
            "fastapi.staticfiles",
        ):
            saved[name] = sys.modules.get(name)

        class HTTPException(Exception):
            def __init__(self, status_code: int, detail: str = ""):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        class FastAPI:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.mounts = []

            def add_middleware(self, *args, **kwargs):
                pass

            def mount(self, path, app, name=None):
                self.mounts.append((path, app, name))

            def get(self, _path):
                return lambda fn: fn

            def post(self, _path):
                return lambda fn: fn

        class StaticFiles:
            def __init__(self, directory: str, check_dir: bool = True):
                if check_dir and not Path(directory).is_dir():
                    raise RuntimeError(f"Directory '{directory}' does not exist")
                self.directory = directory
                self.check_dir = check_dir

        class Response:
            def __init__(self, content=b"", media_type="", headers=None):
                self.content = content
                self.media_type = media_type
                self.headers = headers or {}

        class FileResponse(Response):
            def __init__(self, path: str, headers=None):
                super().__init__(content=path, headers=headers)
                self.path = path

        fastapi_mod = types.ModuleType("fastapi")
        fastapi_mod.FastAPI = FastAPI  # type: ignore[attr-defined]
        fastapi_mod.HTTPException = HTTPException  # type: ignore[attr-defined]

        mw_mod = types.ModuleType("fastapi.middleware")
        cors_mod = types.ModuleType("fastapi.middleware.cors")
        cors_mod.CORSMiddleware = object  # type: ignore[attr-defined]

        resp_mod = types.ModuleType("fastapi.responses")
        resp_mod.FileResponse = FileResponse  # type: ignore[attr-defined]
        resp_mod.Response = Response  # type: ignore[attr-defined]

        static_mod = types.ModuleType("fastapi.staticfiles")
        static_mod.StaticFiles = StaticFiles  # type: ignore[attr-defined]

        sys.modules["fastapi"] = fastapi_mod
        sys.modules["fastapi.middleware"] = mw_mod
        sys.modules["fastapi.middleware.cors"] = cors_mod
        sys.modules["fastapi.responses"] = resp_mod
        sys.modules["fastapi.staticfiles"] = static_mod

    if need_pydantic:
        saved["pydantic"] = sys.modules.get("pydantic")

        class BaseModel:
            def __init__(self, **kwargs):
                for cls in reversed(self.__class__.__mro__):
                    for k, v in cls.__dict__.items():
                        if not k.startswith("_") and not callable(v):
                            setattr(self, k, v)
                for k, v in kwargs.items():
                    setattr(self, k, v)

        pydantic_mod = types.ModuleType("pydantic")
        pydantic_mod.BaseModel = BaseModel  # type: ignore[attr-defined]
        sys.modules["pydantic"] = pydantic_mod

    saved["server"] = sys.modules.get("server")
    sys.modules.pop("server", None)
    server_mod = importlib.import_module("server")
    return server_mod, saved


class FramingAndDataAckTests(unittest.TestCase):
    def test_parse_balanced_json_skips_corrupt_brace_prefix(self):
        buf = b'{not-valid-json}\ncmd json\n{"id":124,"result":["20","2000","::0"]}'
        parsed = parse_balanced_json(buf, 0)
        self.assertIsNotNone(parsed)
        obj, end = parsed  # type: ignore[misc]
        self.assertEqual(obj["id"], 124)
        self.assertEqual(end, len(buf))

    def test_chunk_payload_rejects_non_advancing_extlen_and_bad_job_id(self):
        for bad_extlen in (4, 0, -5, True, 8.5):
            with self.subTest(extlen=bad_extlen):
                with self.assertRaises(ValueError):
                    list(chunk_payload(b"abc", chunk_extlen=bad_extlen, job_id=1))  # type: ignore[arg-type]

        for bad_job_id in (None, -1, -2**32, True, False, 0.0, 1.5, "7", 0xFFFFFFFF + 1, 1 << 64):
            with self.subTest(job_id=bad_job_id):
                with self.assertRaises(ValueError):
                    list(chunk_payload(b"abc", chunk_extlen=16, job_id=bad_job_id))  # type: ignore[arg-type]

    def test_chunk_payload_accepts_uint32_boundary_job_ids(self):
        pkt_zero = list(chunk_payload(b"abc", chunk_extlen=16, job_id=0))
        self.assertEqual(pkt_zero, [b"cmd data EXTLEN=7\n\x00\x00\x00\x00abc"])

        pkt_max = list(chunk_payload(b"abc", chunk_extlen=16, job_id=0xFFFFFFFF))
        self.assertEqual(pkt_max, [b"cmd data EXTLEN=7\n\xff\xff\xff\xffabc"])

    def test_ack_preceding_interleaved_json_is_not_discarded(self):
        combined = (
            b"cmd data EXTLEN=14 OK\n"
            b'cmd json\n{"id":124,"result":["40","3002","::0"]}'
        )
        transport = _ScriptedTransport(reads=[combined])
        cfg = JobConfig(chunk_delay_ms=0, ack_timeout_s=0.5)
        client = PixcutClient(transport, _SilentLogger(), job_cfg=cfg)

        next_idx = client._send_data_chunks(b"0123456789", chunk_extlen=4075, job_id=9, job_cfg=cfg)
        self.assertEqual(next_idx, 1)

    def test_partial_json_containing_error_or_ok_substrings_does_not_false_match(self):
        reads = [
            b'cmd json\n{"note":"ERROR_TOKEN_OK',
            b'"}\ncmd data EXTLEN=14 OK',
        ]
        transport = _ScriptedTransport(reads=reads)
        cfg = JobConfig(chunk_delay_ms=0, ack_timeout_s=0.5)
        client = PixcutClient(transport, _SilentLogger(), job_cfg=cfg)

        next_idx = client._send_data_chunks(b"0123456789", chunk_extlen=4075, job_id=9, job_cfg=cfg)
        self.assertEqual(next_idx, 1)

    def test_usb_timeout_during_ack_read_retries_while_device_disconnect_fails_fast(self):
        timeout_err = usb.core.USBTimeoutError("Operation timed out", -7, 110)
        transport = _ScriptedTransport(reads=[timeout_err, b"cmd data EXTLEN=8 OK"])
        cfg = JobConfig(chunk_delay_ms=0, ack_timeout_s=1.0)
        client = PixcutClient(transport, _SilentLogger(), job_cfg=cfg)
        self.assertEqual(client._send_data_chunks(b"abcd", chunk_extlen=4075, job_id=3, job_cfg=cfg), 1)

        disconnect_err = usb.core.USBError("No such device", -4, 19)
        bad_transport = _ScriptedTransport(reads=[disconnect_err])
        bad_client = PixcutClient(bad_transport, _SilentLogger(), job_cfg=JobConfig(chunk_delay_ms=0, ack_timeout_s=5.0))
        t0 = time.monotonic()
        with self.assertRaisesRegex(TransferError, "read failed"):
            bad_client._send_data_chunks(b"abcd", chunk_extlen=4075, job_id=3, job_cfg=bad_client.job_cfg)
        self.assertLess(time.monotonic() - t0, 1.0)


class FailureRecoveryTests(unittest.TestCase):
    def test_send_json_survives_transient_pyusb_timeout_before_deadline(self):
        timeout_err = usb.core.USBTimeoutError("Operation timed out", -7, 110)
        reply = b'cmd json\n{"id":77,"result":["20","2000","::0"]}'
        transport = _ScriptedTransport(reads=[timeout_err, reply], timeout_ms=200)
        client = PixcutClient(transport, _SilentLogger())

        resp = client.send_command({"id": 77, "method": "get-prop", "params": ["printer-state"]})
        self.assertEqual(resp["result"], ["20", "2000", "::0"])

    def test_poll_job_recovers_stale_job_id_on_pyusb_timeouts_and_tolerates_big_data_timeout(self):
        client = PixcutClient(_ScriptedTransport(), _SilentLogger())
        job_info_attempts = {"old": 0, "new": 0}
        idle_after_done = {"count": 0}

        def fake_send(obj, expect_response=True, quiet=False):
            method = obj.get("method")
            params = obj.get("params")
            if method == "get-prop" and params == ["printer-state", "printer-sub-state", "printer-state-alerts"]:
                if job_info_attempts["new"] == 0:
                    return {"result": ["40", "3030", "::0"]}
                idle_after_done["count"] += 1
                return {"result": ["20", "2000", "::0"]}
            if method == "get-job-info":
                jid = params["job-id"]
                if jid == 10:
                    job_info_attempts["old"] += 1
                    # Simulate _send_json hitting its deadline after USBTimeoutError reads.
                    raise TimeoutError("timed out waiting for JSON response")
                job_info_attempts["new"] += 1
                return {
                    "result": [
                        {
                            "job-id": 11,
                            "job-state": 9,
                            "job-sub-state": 9000,
                            "cutting-progress": 4,
                            "cut-contours": 4,
                            "transfer-status": 0,
                        }
                    ]
                }
            if method == "get-job-id-list":
                return {"result": {"job-id-list": [11]}}
            if method == "get-prop" and params == ["big-data"]:
                raise TimeoutError("big-data timed out after completion")
            return {"result": []}

        client._send_json = fake_send  # type: ignore[method-assign]
        res = client.poll_job(10, JobConfig(poll_interval=0.0))
        self.assertNotIn("error", res)
        self.assertEqual(job_info_attempts["old"], 3)
        self.assertGreaterEqual(job_info_attempts["new"], 3)
        self.assertIsNone(res["big_data"])

    def test_confirm_job_raises_on_error_code_or_rpt_err(self):
        client = PixcutClient(_ScriptedTransport(), _SilentLogger())
        client._send_json = lambda obj, expect_response=True, quiet=False: {  # type: ignore[method-assign]
            "result": {"error-code": 8001}
        }
        with self.assertRaisesRegex(RuntimeError, "8001"):
            client.confirm_job(42)

        client._send_json = lambda obj, expect_response=True, quiet=False: {  # type: ignore[method-assign]
            "method": "event.rpt_err",
            "params": {"code": 2},
        }
        with self.assertRaisesRegex(RuntimeError, "event.rpt_err"):
            client.confirm_job(42)

    def test_run_job_session_catches_poll_timeout_error(self):
        cfg = JobConfig(heartbeat_interval_s=0)
        with mock.patch.object(PixcutClient, "open"), \
             mock.patch.object(PixcutClient, "close"), \
             mock.patch.object(PixcutClient, "preflight"), \
             mock.patch.object(PixcutClient, "create_combo_job", return_value=(15, {"jpg": b"j", "plt": b"p"})), \
             mock.patch.object(PixcutClient, "upload_documents"), \
             mock.patch.object(PixcutClient, "poll_job", side_effect=TimeoutError("usb poll timed out")):
            result = run_job_session(
                _ScriptedTransport(), _SilentLogger(), jpg_path=Path("a.jpg"), plt_path=Path("a.plt"), job_cfg=cfg
            )
        self.assertEqual(result["job_id"], 15)
        self.assertIn("timed out", result["error"])
        self.assertIn("timed out", result["message"])


class StatusCallbackAndMappingTests(unittest.TestCase):
    def test_mechanism_fault_substate_and_boolean_alert_safety(self):
        client = PixcutClient.__new__(PixcutClient)
        self.assertEqual(client._human_printer_sub_state(5000), "Mechanism Fault")
        self.assertEqual(_extract_alert_codes(True), set())
        self.assertEqual(_extract_alert_codes(("::5001", 8102)), {5001, 8102})
        self.assertIn("Paper feed/media fault", _describe_alerts((5498,)))

    def test_poll_job_updates_status_callback_through_recoverable_alert_and_phases(self):
        client = PixcutClient(_ScriptedTransport(), _SilentLogger())
        prop_seq = [
            ["60", "3001", "::5506"],  # cover open (recoverable)
            ["40", "3018", "::0"],     # cover closed -> printing yellow
            ["40", "3030", "::0"],     # cutting
            ["20", "2000", "::0"],     # idle 1
            ["20", "2000", "::0"],     # idle 2
            ["20", "2000", "::0"],     # idle 3
        ]
        info_seq = [
            {"job-state": 3, "job-sub-state": 3005, "cutting-progress": 0, "cut-contours": 0, "transfer-status": 0},
            {"job-state": 3, "job-sub-state": 3005, "cutting-progress": 2, "cut-contours": 4, "transfer-status": 0},
            {"job-state": 9, "job-sub-state": 9000, "cutting-progress": 4, "cut-contours": 4, "transfer-status": 0},
            {"job-state": 9, "job-sub-state": 9000, "cutting-progress": 4, "cut-contours": 4, "transfer-status": 0},
            {"job-state": 9, "job-sub-state": 9000, "cutting-progress": 4, "cut-contours": 4, "transfer-status": 0},
        ]

        def fake_send(obj, expect_response=True, quiet=False):
            if obj.get("method") == "get-prop" and "printer-state" in obj.get("params", []):
                return {"result": prop_seq.pop(0)}
            if obj.get("method") == "get-job-info":
                return {"result": [info_seq.pop(0)]}
            return {"result": [{}]}

        client._send_json = fake_send  # type: ignore[method-assign]
        messages = []
        res = client.poll_job(21, JobConfig(poll_interval=0.0), status_callback=messages.append)
        self.assertNotIn("error", res)
        self.assertTrue(any("cover is open" in m for m in messages), messages)
        self.assertIn("Printer resumed…", messages)
        self.assertTrue(any("Printing Yellow" in m for m in messages), messages)
        self.assertTrue(any("Cutting (2/4 — 50%)" in m for m in messages), messages)

    def test_terminal_error_substate_populates_human_message_without_alert_code(self):
        client = PixcutClient(_ScriptedTransport(), _SilentLogger())
        client._send_json = lambda obj, expect_response=True, quiet=False: {  # type: ignore[method-assign]
            "result": ["60", "6000", "::0"]
        }
        res = client.poll_job(22, JobConfig(poll_interval=0.0))
        self.assertEqual(res["error"], "printer_error")
        self.assertIn("hardware error state", res["message"])


class AlphaAndConversionTests(unittest.TestCase):
    def setUp(self):
        self._saved_skimage = _install_skimage_fallback_if_missing()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()
        _restore_modules(self._saved_skimage)

    def test_threshold_print_alpha_preserves_straight_rgb_without_black_halo(self):
        # White sticker with anti-aliased edge alpha=140 and alpha=200 plus soft shadow alpha=90.
        sticker = Image.new("RGBA", (60, 60), (255, 255, 255, 255))
        for x in range(60):
            sticker.putpixel((x, 0), (255, 255, 255, 140))
            sticker.putpixel((x, 1), (255, 255, 255, 200))
            sticker.putpixel((x, 59), (0, 0, 0, 90))
        sticker_path = self.tmp_dir / "white_edge.png"
        sticker.save(sticker_path, format="PNG")

        hard = _threshold_print_alpha(sticker)
        self.assertEqual(hard.getpixel((10, 0)), (255, 255, 255, 255))
        self.assertEqual(hard.getpixel((10, 1)), (255, 255, 255, 255))
        self.assertEqual(hard.getpixel((10, 59))[3], 0)

        # CLI process_images composite over pure white should have zero dark gray fringe.
        results = process_images([sticker_path], dpi=100, margin_mm=0.0, padding_mm=0.0)
        self.assertEqual(len(results), 1)
        placed = results[0].placed[0]
        comp = results[0].composite
        self.assertEqual(comp.getpixel((placed.x + 10, placed.y + 0)), (255, 255, 255))
        self.assertEqual(comp.getpixel((placed.x + 10, placed.y + 1)), (255, 255, 255))
        self.assertEqual(comp.getpixel((placed.x + 10, placed.y + 59)), (255, 255, 255))

        # Kiosk LayoutCanvas composite should likewise keep edge pixels pure white.
        canvas = LayoutCanvas(dpi=100, margin_mm=0.0, padding_mm=0.0, left_margin_mm=0.0)
        state = canvas.add(sticker_path)
        self.assertEqual(state["total_placed"], 1)
        kiosk_comp = canvas._result.composite  # type: ignore[union-attr]
        kiosk_placed = canvas._result.placed[0]  # type: ignore[union-attr]
        self.assertEqual(kiosk_comp.getpixel((kiosk_placed.x + 10, kiosk_placed.y + 0)), (255, 255, 255))
        self.assertEqual(kiosk_comp.getpixel((kiosk_placed.x + 10, kiosk_placed.y + 1)), (255, 255, 255))

    def test_load_rgba_preserves_palette_transparency_and_bg_white_transparent_borders(self):
        # 8-bit palette PNG where index 0 is transparent black and index 1 is white content.
        pal = Image.new("P", (20, 20), 0)
        pal.putpalette([0, 0, 0, 255, 255, 255, 220, 30, 30] + [0] * (768 - 9))
        for y in range(5, 15):
            for x in range(5, 15):
                pal.putpixel((x, y), 1 if x < 10 else 2)
        pal_path = self.tmp_dir / "palette_sticker.png"
        pal.save(pal_path, format="PNG", transparency=0)

        loaded = _load_rgba(pal_path, bg_white=False)
        # Autocropped to the 10x10 opaque square; white half remains opaque instead of punched out.
        self.assertEqual(loaded.size, (10, 10))
        self.assertEqual(loaded.getpixel((2, 2)), (255, 255, 255, 255))

        # RGBA image with (0, 0, 0, 0) transparent border under bg_white=True must not turn black.
        rgba = Image.new("RGBA", (20, 20), (0, 0, 0, 0))
        for y in range(6, 14):
            for x in range(6, 14):
                rgba.putpixel((x, y), (30, 120, 240, 255))
        rgba_path = self.tmp_dir / "rgba_border.png"
        rgba.save(rgba_path, format="PNG")

        loaded_bg_white = _load_rgba(rgba_path, bg_white=True)
        self.assertEqual(loaded_bg_white.size, (8, 8))

    def test_process_images_validates_dpi_and_excessive_margins(self):
        img = Image.new("RGBA", (40, 40), (255, 0, 0, 255))
        img_path = self.tmp_dir / "dot.png"
        img.save(img_path, format="PNG")

        with self.assertRaises(ValueError):
            process_images([img_path], dpi=0)
        with self.assertRaises(ValueError):
            process_images([img_path], dpi=100, margin_mm=60.0)

    def test_svg_converter_skips_unstroked_and_hidden_elements(self):
        svg_path = self.tmp_dir / "artboard_and_cut.svg"
        svg_path.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 700">'
            '<rect x="0" y="0" width="400" height="700" fill="none" stroke="none"/>'
            '<rect x="10" y="10" width="50" height="50" fill="#00ff00"/>'
            '<rect x="20" y="20" width="60" height="60" fill="none" stroke="#000000" display="none"/>'
            '<rect x="100" y="100" width="100" height="100" fill="none" stroke="#ff0000"/>'
            "</svg>",
            encoding="utf-8",
        )
        plt = convert_svg_to_plt(svg_path)
        # Only the single stroked rectangle + final park move U6476,0 should emit U moves.
        u_tokens = [tok for tok in plt.split() if tok.startswith("U")]
        self.assertEqual(len(u_tokens), 2, plt)
        self.assertEqual(u_tokens[-1], "U6476,0")


class CliRegressionTests(unittest.TestCase):
    def setUp(self):
        self._orig_configured = logging_utils._logging_configured
        self._orig_handlers = list(logging.getLogger().handlers)
        self._orig_level = logging.getLogger().level

    def tearDown(self):
        root = logging.getLogger()
        root.handlers = self._orig_handlers
        root.setLevel(self._orig_level)
        logging_utils._logging_configured = self._orig_configured

    def test_hex_endpoints_parse_on_all_usb_subcommands(self):
        parser = pixcut_cli.build_parser()
        cases = [
            ["send", "--jpg", "a.jpg", "--plt", "a.plt", "--out-ep", "0x06", "--in-ep", "0x86"],
            ["query", "--props", "printer-state", "--out-ep", "0x06", "--in-ep", "0x86"],
            ["printer", "--resume", "--out-ep", "0x06", "--in-ep", "0x86"],
            ["job", "--list", "--out-ep", "0x06", "--in-ep", "0x86"],
            ["probe", "--out-ep", "0x06", "--in-ep", "0x86", "--data-out-ep", "0x04", "--data-in-ep", "0x84"],
        ]
        for argv in cases:
            with self.subTest(cmd=argv[0]):
                args = parser.parse_args(argv)
                self.assertEqual(args.out_ep, 0x06)
                self.assertEqual(args.in_ep, 0x86)

    def test_cmd_send_exits_nonzero_on_job_error_and_cleans_up_temp_svg_plt(self):
        with tempfile.TemporaryDirectory() as tmp:
            svg_path = Path(tmp) / "cut.svg"
            svg_path.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
                '<rect x="10" y="10" width="40" height="40" fill="none" stroke="#ff0000"/>'
                "</svg>",
                encoding="utf-8",
            )
            jpg_path = Path(tmp) / "art.jpg"
            Image.new("RGB", (20, 20), "white").save(jpg_path, format="JPEG")

            captured_plt = {}

            def fake_run_job_session(*, plt_path=None, **kwargs):
                captured_plt["path"] = plt_path
                self.assertTrue(plt_path.is_file())
                return {"job_id": 5, "error": "transfer_failed", "message": "failed"}

            parser = pixcut_cli.build_parser()
            args = parser.parse_args(["send", "--jpg", str(jpg_path), "--svg", str(svg_path)])
            with mock.patch.object(pixcut_cli, "_resolve_transport", return_value=_ScriptedTransport()), \
                 mock.patch.object(pixcut_cli, "run_job_session", side_effect=fake_run_job_session):
                with self.assertRaises(SystemExit) as ctx:
                    pixcut_cli.cmd_send(args)
            self.assertEqual(ctx.exception.code, 1)
            self.assertFalse(captured_plt["path"].exists())

    def test_cmd_layout_exits_nonzero_on_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            parser = pixcut_cli.build_parser()
            args = parser.parse_args(["layout", str(Path(tmp) / "missing.png"), "--out-dir", tmp])
            with mock.patch.object(image_to_cut, "process_images", side_effect=ValueError("No usable images")):
                with self.assertRaises(SystemExit) as ctx:
                    pixcut_cli.cmd_layout(args)
            self.assertEqual(ctx.exception.code, 1)


class KioskServerTests(unittest.TestCase):
    def setUp(self):
        self._saved_skimage = _install_skimage_fallback_if_missing()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self._orig_cwd = os.getcwd()
        # Verify server.py imports cleanly even when CWD has no stickers/ or static/ directory.
        os.chdir(self.tmp_dir)
        self.server, self._saved_modules = _load_server_module_offline()

        self.stickers_dir = self.tmp_dir / "stickers"
        self.bg_dir = self.tmp_dir / "backgrounds"
        self.stickers_dir.mkdir()
        self.bg_dir.mkdir()
        self.server._cfg["stickers_dir"] = self.stickers_dir
        self.server._cfg["backgrounds_dir"] = Path("backgrounds")  # intentionally relative!
        self.server._cfg["config_path"] = self.tmp_dir / "server.json"
        self.server._cfg["usb"] = False
        self.server._canvas = None

    def tearDown(self):
        os.chdir(self._orig_cwd)
        _restore_modules(self._saved_modules)
        _restore_modules(self._saved_skimage)
        self._tmp.cleanup()

    def test_config_loader_and_usb_id_parser_handle_null_and_malformed_inputs(self):
        bad_cfg = self.tmp_dir / "bad.json"
        for raw in ("null", "[1, 2, 3]", "{broken"):
            bad_cfg.write_text(raw, encoding="utf-8")
            self.assertEqual(self.server._load_config(bad_cfg), {})

        parser = argparse.ArgumentParser()
        parser.add_argument("--kp", type=int, default=42)
        parser.add_argument("--dpi", type=int, default=300)
        parser.add_argument("--vid", default=None)
        parser.add_argument("--no-usb", action="store_true")
        self.server._apply_config_defaults(
            parser,
            {"kp": None, "dpi": None, "vid": "0x302C", "usb": False},
        )
        parsed = parser.parse_args([])
        self.assertEqual(parsed.kp, 42)
        self.assertEqual(parsed.dpi, 300)
        self.assertEqual(parsed.vid, "0x302C")
        self.assertTrue(parsed.no_usb)

        self.assertEqual(self.server._parse_usb_id("0x302C", "vid"), 0x302C)
        self.assertEqual(self.server._parse_usb_id(0x3101, "pid"), 0x3101)
        self.assertIsNone(self.server._parse_usb_id(None, "vid"))
        with self.assertRaises(ValueError):
            self.server._parse_usb_id(True, "vid")
        with self.assertRaises(ValueError):
            self.server._parse_usb_id(0x1FFFF, "vid")

    def test_update_settings_accepts_relative_backgrounds_dir_and_blocks_traversal(self):
        bg_file = self.bg_dir / "sheet.jpg"
        Image.new("RGB", (40, 70), "blue").save(bg_file, format="JPEG")
        outside = self.tmp_dir / "secret.jpg"
        Image.new("RGB", (40, 70), "red").save(outside, format="JPEG")

        req = self.server.SettingsRequest(bg_image="sheet.jpg", kp=45)
        state = asyncio.run(self.server.update_settings(req))
        self.assertEqual(state["kp"], 45)
        self.assertEqual(self.server._cfg["bg_image"], bg_file.resolve())

        saved_json = json.loads((self.tmp_dir / "server.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_json["bg_image"], "sheet.jpg")
        self.assertEqual(list(self.tmp_dir.glob("*.tmp")), [])

        bad_req = self.server.SettingsRequest(bg_image="../secret.jpg")
        with self.assertRaises(self.server.HTTPException) as ctx:
            asyncio.run(self.server.update_settings(bad_req))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_blank_sticker_reports_zero_placed_and_invalid_counts_are_rejected(self):
        blank = self.stickers_dir / "blank.png"
        Image.new("RGBA", (50, 50), (0, 0, 0, 0)).save(blank, format="PNG")

        state = asyncio.run(self.server.canvas_add(self.server.CanvasAddRequest(name="blank.png", count=1)))
        self.assertEqual(state["total_requested"], 1)
        self.assertEqual(state["total_placed"], 0)
        self.assertTrue(self.server._get_canvas().is_empty)

        with self.assertRaises(self.server.HTTPException) as ctx:
            asyncio.run(self.server.canvas_add(self.server.CanvasAddRequest(name="blank.png", count=0)))
        self.assertEqual(ctx.exception.status_code, 400)

        subdir = self.stickers_dir / "dogs"
        subdir.mkdir()
        with self.assertRaises(self.server.HTTPException) as ctx2:
            asyncio.run(self.server.canvas_set_count(self.server.CanvasSetCountRequest(name="dogs", count=2)))
        self.assertEqual(ctx2.exception.status_code, 404)

    def test_set_count_zero_removes_selection_after_usb_sticker_is_unmounted(self):
        usb_sticker = self.tmp_dir / "usb-stick" / "dot.png"
        usb_sticker.parent.mkdir()
        Image.new("RGBA", (80, 80), (255, 40, 40, 255)).save(usb_sticker, format="PNG")
        self.server._cfg["usb"] = True
        with mock.patch.object(self.server, "_usb_sticker_dirs", return_value=[usb_sticker.parent]):
            name = "usb/usb-stick/dot.png"
            asyncio.run(self.server.canvas_add(self.server.CanvasAddRequest(name=name, count=2)))

        with mock.patch.object(self.server, "_usb_sticker_dirs", return_value=[]):
            state = asyncio.run(self.server.canvas_set_count(self.server.CanvasSetCountRequest(name=name, count=0)))

        self.assertEqual(state["selections"], [])
        self.assertEqual(state["total_requested"], 0)

    def test_print_start_prevents_double_tap_race_and_recovers_on_finalize_error(self):
        sticker = self.stickers_dir / "dot.png"
        Image.new("RGBA", (80, 80), (255, 40, 40, 255)).save(sticker, format="PNG")
        asyncio.run(self.server.canvas_add(self.server.CanvasAddRequest(name="dot.png", count=1)))

        entered = threading.Event()
        release = threading.Event()
        spawned_jobs = []

        def slow_finalize():
            entered.set()
            release.wait(timeout=2.0)
            return b"fake-jpg", b"IN VER0.1.0 KP42 U6476,0 @", "<svg/>"

        async def double_tap():
            t1 = asyncio.create_task(self.server.print_start())
            await asyncio.to_thread(entered.wait, 2.0)
            with self.assertRaises(self.server.HTTPException) as dup:
                await self.server.print_start()
            self.assertEqual(dup.exception.status_code, 409)
            release.set()
            return await t1

        canvas = self.server._get_canvas()
        with mock.patch.object(canvas, "finalize", side_effect=slow_finalize), \
             mock.patch.object(self.server, "_run_print_job", side_effect=lambda *a: spawned_jobs.append(a)):
            res = asyncio.run(double_tap())
            if self.server._print_thread is not None:
                self.server._print_thread.join(timeout=1.0)

        self.assertEqual(res, {"status": "started"})
        self.assertEqual(len(spawned_jobs), 1)

        # Reset state and confirm a finalize() failure leaves status idle instead of wedged in printing.
        self.server._print_state.update({"status": "idle", "message": "", "error": None, "job_id": None})
        with mock.patch.object(canvas, "finalize", side_effect=ValueError("bad canvas")):
            with self.assertRaises(self.server.HTTPException) as err_ctx:
                asyncio.run(self.server.print_start())
        self.assertEqual(err_ctx.exception.status_code, 400)
        self.assertEqual(self.server._print_state["status"], "idle")

    def test_manual_usb_mode_without_vid_pid_reports_clean_error(self):
        self.server._cfg["auto_detect"] = False
        self.server._cfg["vid"] = None
        self.server._cfg["pid"] = None
        self.server._run_print_job(b"fake-jpg", b"IN VER0.1.0 KP42 U6476,0 @")
        self.assertEqual(self.server._print_state["status"], "error")
        self.assertIn("--vid and --pid", self.server._print_state["message"])


if __name__ == "__main__":
    unittest.main()
