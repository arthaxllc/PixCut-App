"""Offline regression tests for issue #2 section 1 transfer reliability.

No USB hardware is touched: the transport and logger are in-memory fakes.
"""
import io
import random
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from pixcut import orchestrator
from pixcut.image_to_cut import encode_print_jpeg
from pixcut.orchestrator import (
    DEFAULT_CHUNK_DELAY_MS,
    JobConfig,
    PixcutClient,
    TRANSFER_FAILED_MESSAGE,
    TransferError,
    run_job_session,
)


class FakeLogger:
    keep_json = True  # verbose path: no progress bar on stdout

    def log_bytes(self, *args, **kwargs):
        pass

    def log_json(self, *args, **kwargs):
        pass

    def log_text_block(self, *args, **kwargs):
        pass


class FakeTransport:
    """Records writes; answers each chunk with the next scripted reply."""

    def __init__(self, replies=None):
        self.cfg = SimpleNamespace(out_ep=0x06, in_ep=0x86, data_out_ep=0x04, data_in_ep=0x84)
        self.writes = []
        self._replies = list(replies or [])

    def write(self, data, endpoint=None):
        self.writes.append(bytes(data))
        return len(data)

    def read(self, size=4096, timeout_ms=None, endpoint=None):
        if self._replies:
            return self._replies.pop(0)
        # Default: ACK whatever was written last.
        header = self.writes[-1].split(b"\n", 1)[0]
        return header + b" OK"


def _client(transport, **cfg):
    job_cfg = JobConfig(**cfg)
    return PixcutClient(transport, FakeLogger(), job_cfg=job_cfg), job_cfg


def _state_client(result):
    client, _ = _client(FakeTransport())

    def fake_send(obj, expect_response=True, quiet=False):
        params = obj.get("params")
        if obj.get("method") == "get-prop" and isinstance(params, list) and "printer-state" in params:
            if isinstance(result, Exception):
                raise result
            return result
        if obj.get("method") == "get-job-id-list":
            return {"result": []}
        return {"result": []}

    client._send_json = fake_send  # type: ignore[method-assign]
    return client


class ReadinessGateTests(unittest.TestCase):
    def test_ready_state_20_is_accepted(self):
        _state_client({"result": ["20", "2000", "::0"]}).preflight()

    def test_numeric_ready_state_is_accepted(self):
        _state_client({"result": [20, 2000, 0]}).preflight()

    def test_non_ready_states_are_rejected(self):
        for state in ("10", "30", "40", "50", "60", "99", ""):
            with self.subTest(state=state):
                with self.assertRaises(RuntimeError):
                    _state_client({"result": [state, "2000", "::0"]}).preflight()

    def test_sleep_state_message_names_sleep(self):
        with self.assertRaisesRegex(RuntimeError, "asleep"):
            _state_client({"result": ["30", "2000", "::0"]}).preflight()

    def test_missing_state_is_rejected(self):
        for resp in (None, {}, {"result": []}, {"result": None}, {"result": {"printer-state": "20"}}):
            with self.subTest(resp=resp):
                with self.assertRaises(RuntimeError):
                    _state_client(resp).preflight()

    def test_state_query_failure_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Could not read printer state"):
            _state_client(OSError("usb timeout")).preflight()


def _noise_image(size=(320, 320), seed=2):
    rng = random.Random(seed)
    data = bytes(rng.randrange(256) for _ in range(size[0] * size[1] * 3))
    return Image.frombytes("RGB", size, data)


def _jpeg_size(image, quality):
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality)
    return len(buf.getvalue())


class JpegBudgetTests(unittest.TestCase):
    def setUp(self):
        self.image = _noise_image()
        self.sizes = {q: _jpeg_size(self.image, q) for q in (92, 90, 85, 80, 75, 70, 65, 60)}
        # Sanity: noise must shrink monotonically across these steps for the thresholds below.
        ordered = [self.sizes[q] for q in (92, 90, 85, 80, 75, 70, 65, 60)]
        self.assertEqual(ordered, sorted(ordered, reverse=True))

    def test_keeps_requested_quality_when_under_target(self):
        data, quality = encode_print_jpeg(self.image, quality=92, target_bytes=self.sizes[92])
        self.assertEqual(quality, 92)
        self.assertLessEqual(len(data), self.sizes[92])

    def test_steps_down_until_target_fits(self):
        data, quality = encode_print_jpeg(self.image, quality=92, target_bytes=self.sizes[80])
        self.assertEqual(quality, 80)
        self.assertLessEqual(len(data), self.sizes[80])

    def test_soft_target_never_drops_below_q70(self):
        # Target only reachable at q60, but q70 is within the hard limit.
        data, quality = encode_print_jpeg(
            self.image, quality=92, target_bytes=self.sizes[60], max_bytes=self.sizes[70]
        )
        self.assertEqual(quality, 70)
        self.assertEqual(len(data), self.sizes[70])

    def test_hard_limit_may_go_below_q70(self):
        data, quality = encode_print_jpeg(
            self.image, quality=92, target_bytes=self.sizes[60], max_bytes=self.sizes[65]
        )
        self.assertEqual(quality, 65)
        self.assertLessEqual(len(data), self.sizes[65])

    def test_default_target_is_500kb(self):
        self.assertEqual(orchestrator.JPG_TRANSFER_TARGET_BYTES, 500_000)


class UploadErrorTests(unittest.TestCase):
    def test_rpt_err_event_raises_transfer_error(self):
        transport = FakeTransport(replies=[b'{"method":"event.rpt_err","params":{"code":1}}'])
        client, job_cfg = _client(transport, chunk_delay_ms=0)
        with self.assertRaisesRegex(TransferError, "device reported an error"):
            client._send_data_chunks(b"x" * 10000, chunk_extlen=4075, job_id=7, job_cfg=job_cfg)
        # Upload stops at the failing chunk instead of continuing.
        self.assertEqual(len(transport.writes), 1)

    def test_er_ack_raises_transfer_error(self):
        transport = FakeTransport(replies=[b"cmd data EXTLEN=4075 ER unsupported cmd"])
        client, job_cfg = _client(transport, chunk_delay_ms=0)
        with self.assertRaises(TransferError):
            client._send_data_chunks(b"x" * 100, chunk_extlen=4075, job_id=7, job_cfg=job_cfg)

    def test_run_job_session_reports_transfer_failed(self):
        job_cfg = JobConfig(heartbeat_interval_s=0)
        with mock.patch.object(PixcutClient, "open"), \
             mock.patch.object(PixcutClient, "close"), \
             mock.patch.object(PixcutClient, "preflight"), \
             mock.patch.object(PixcutClient, "create_combo_job", return_value=(7, {"jpg": b"j", "plt": b"p"})), \
             mock.patch.object(PixcutClient, "upload_documents", side_effect=TransferError("boom")), \
             mock.patch.object(PixcutClient, "poll_job") as poll:
            result = run_job_session(
                FakeTransport(), FakeLogger(), jpg_path="a.jpg", plt_path="a.plt", job_cfg=job_cfg
            )
        poll.assert_not_called()
        self.assertEqual(result["error"], "transfer_failed")
        self.assertEqual(result["message"], TRANSFER_FAILED_MESSAGE)
        self.assertEqual(result["job_id"], 7)


class ChunkPacingTests(unittest.TestCase):
    def test_default_pacing_is_250ms(self):
        self.assertEqual(DEFAULT_CHUNK_DELAY_MS, 250)
        self.assertEqual(JobConfig().chunk_delay_ms, 250)

    def test_sleeps_after_every_acked_chunk(self):
        transport = FakeTransport()
        client, job_cfg = _client(transport)
        with mock.patch.object(orchestrator.time, "sleep") as sleep:
            client._send_data_chunks(b"x" * 10000, chunk_extlen=4075, job_id=7, job_cfg=job_cfg)
        self.assertEqual(len(transport.writes), 3)
        self.assertEqual([c.args for c in sleep.call_args_list], [(0.25,)] * 3)

    def test_chunk_delay_override_is_respected(self):
        transport = FakeTransport()
        client, job_cfg = _client(transport, chunk_delay_ms=120)
        with mock.patch.object(orchestrator.time, "sleep") as sleep:
            client._send_data_chunks(b"x" * 100, chunk_extlen=4075, job_id=7, job_cfg=job_cfg)
        self.assertEqual([c.args for c in sleep.call_args_list], [(0.12,)])


if __name__ == "__main__":
    unittest.main()
