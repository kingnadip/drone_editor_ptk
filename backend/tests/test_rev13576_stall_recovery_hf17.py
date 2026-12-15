from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace


def test_open_capture_uses_bounded_ffmpeg_open_and_read_timeouts(monkeypatch):
    from app.services import video_service

    calls = []

    class FakeCapture:
        def isOpened(self):
            return True

        def release(self):
            pass

    def video_capture(path, backend, params):
        calls.append((path, backend, list(params)))
        return FakeCapture()

    fake_cv2 = SimpleNamespace(
        CAP_PROP_OPEN_TIMEOUT_MSEC=53,
        CAP_PROP_READ_TIMEOUT_MSEC=54,
        CAP_FFMPEG=1900,
        CAP_ANY=0,
        VideoCapture=video_capture,
    )
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)
    monkeypatch.setenv("DVP_OPENCV_OPEN_TIMEOUT_MS", "9000")
    monkeypatch.setenv("DVP_OPENCV_READ_TIMEOUT_MS", "17000")

    cap = video_service.open_capture("sample.mp4")

    assert cap.isOpened()
    assert calls == [("sample.mp4", 1900, [53, 9000, 54, 17000])]


def test_open_capture_falls_back_only_to_another_bounded_backend(monkeypatch):
    from app.services import video_service

    calls = []

    class FakeCapture:
        def __init__(self, opened):
            self.opened = opened
            self.released = False

        def isOpened(self):
            return self.opened

        def getBackendName(self):
            return "FFMPEG"

        def release(self):
            self.released = True

    captures = [FakeCapture(False), FakeCapture(True)]

    def video_capture(path, backend, params):
        calls.append((backend, list(params)))
        return captures[len(calls) - 1]

    fake_cv2 = SimpleNamespace(
        CAP_PROP_OPEN_TIMEOUT_MSEC=53,
        CAP_PROP_READ_TIMEOUT_MSEC=54,
        CAP_FFMPEG=1900,
        CAP_ANY=0,
        VideoCapture=video_capture,
    )
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)

    cap = video_service.open_capture("sample.mp4")

    assert cap is captures[1]
    assert captures[0].released is True
    assert [row[0] for row in calls] == [1900, 0]
    assert all(53 in row[1] and 54 in row[1] for row in calls)


def test_open_capture_refuses_unbounded_opencv_build(monkeypatch):
    from app.services import video_service

    fake_cv2 = SimpleNamespace(CAP_FFMPEG=1900, CAP_ANY=0, VideoCapture=lambda *args: None)
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)

    try:
        video_service.open_capture("sample.mp4")
    except RuntimeError as exc:
        assert "timeout decoder FFmpeg" in str(exc)
    else:
        raise AssertionError("A decoder without bounded timeout support must not be opened.")




def test_open_capture_rejects_backend_without_ffmpeg_timeout_guarantee(monkeypatch):
    from app.services import video_service

    class FakeCapture:
        def __init__(self):
            self.released = False

        def isOpened(self):
            return True

        def getBackendName(self):
            return "MSMF"

        def release(self):
            self.released = True

    captures = [FakeCapture(), FakeCapture()]
    calls = []

    def video_capture(path, backend, params):
        calls.append(backend)
        return captures[len(calls) - 1]

    fake_cv2 = SimpleNamespace(
        CAP_PROP_OPEN_TIMEOUT_MSEC=53,
        CAP_PROP_READ_TIMEOUT_MSEC=54,
        CAP_FFMPEG=1900,
        CAP_ANY=0,
        VideoCapture=video_capture,
    )
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)

    try:
        video_service.open_capture("sample.mp4")
    except RuntimeError as exc:
        assert "tidak menjamin timeout FFmpeg" in str(exc)
    else:
        raise AssertionError("An unverified non-FFmpeg backend must be rejected.")
    assert all(cap.released for cap in captures)

def test_trimmer_watchdog_requests_cooperative_cancel_without_releasing_reservation(monkeypatch):
    from app.workers import batch_worker

    item_id = 8123
    cancel = threading.Event()
    updates = []
    now = time.time()

    monkeypatch.setattr(batch_worker, "_active", {item_id})
    monkeypatch.setattr(batch_worker, "_cancel_flags", {item_id: cancel})
    monkeypatch.setattr(batch_worker, "_worker_activity", {
        item_id: {
            "item_id": item_id,
            "started_at": now - 700,
            "last_progress_at": now - 700,
            "stage": "PASS 5/8 · Audit frame asli 2880/5040",
            "phase": "analysis",
        }
    })
    monkeypatch.setattr(batch_worker, "_worker_stall_timeout_seconds", lambda: 300)
    monkeypatch.setattr(batch_worker.db, "update", lambda table, key, values: updates.append((table, key, values)))

    recovered = batch_worker._watch_stalled_workers()

    assert recovered == 1
    assert cancel.is_set()
    assert item_id in batch_worker._active  # lease/reservation remains held until worker exits
    assert updates[0][0:2] == ("batch_items", item_id)
    assert updates[0][2]["error_code"] == "WORKER_PROGRESS_STALLED"
    assert updates[0][2]["defer_kind"] == "watchdog"


def test_queue_snapshot_timeout_invalidates_old_refresh_generation(monkeypatch):
    from app.services import trimmer_operations as service

    first_started = threading.Event()
    release_first = threading.Event()
    calls = {"count": 0}

    def fake_build():
        calls["count"] += 1
        if calls["count"] == 1:
            first_started.set()
            release_first.wait(3)
            return {"marker": "late-old"}
        return {"marker": "fresh"}

    monkeypatch.setattr(service, "_build_queue_status", fake_build)
    monkeypatch.setattr(service, "_persist_queue_status", lambda _result: None)
    monkeypatch.setattr(service, "_load_persisted_queue_status", lambda: None)
    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE", {"marker": "old"})
    monkeypatch.setattr(service, "_QUEUE_STATUS_CACHE_AT", time.monotonic() - 10)
    monkeypatch.setattr(service, "_QUEUE_STATUS_TTL_SECONDS", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(service, "_QUEUE_STATUS_MAX_REFRESH_THREADS", 2)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESHING", False)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_STARTED_AT", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_GENERATION", 0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_REFRESH_THREADS", set())
    monkeypatch.setattr(service, "_QUEUE_STATUS_FAILURES", 0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_RETRY_AFTER", 0.0)
    monkeypatch.setattr(service, "_QUEUE_STATUS_LAST_ERROR", None)

    try:
        service.queue_status()
        assert first_started.wait(1)
        time.sleep(0.03)
        service.queue_status()

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with service._QUEUE_STATUS_LOCK:
                marker = service._QUEUE_STATUS_CACHE.get("marker")
            if marker == "fresh":
                break
            time.sleep(0.01)
        assert marker == "fresh"

        release_first.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with service._QUEUE_STATUS_LOCK:
                active = [thread for thread in service._QUEUE_STATUS_REFRESH_THREADS if thread.is_alive()]
            if not active:
                break
            time.sleep(0.01)
        with service._QUEUE_STATUS_LOCK:
            assert service._QUEUE_STATUS_CACHE.get("marker") == "fresh"
    finally:
        release_first.set()



def test_ffmpeg_pipe_reader_has_deadline_and_kills_blocked_decoder():
    from app.services.video_service import _iter_ffmpeg_pipe_frames

    class FakeStdout:
        def __init__(self, owner):
            self.owner = owner

        def read(self, _size):
            self.owner.killed.wait(2)
            return b""

    class FakeProcess:
        def __init__(self):
            self.killed = threading.Event()
            self.stdout = FakeStdout(self)

        def poll(self):
            return 0 if self.killed.is_set() else None

        def kill(self):
            self.killed.set()

        def wait(self, timeout=None):
            self.killed.wait(timeout or 0.1)
            return 0

    process = FakeProcess()
    reader = _iter_ffmpeg_pipe_frames(process, 1024, timeout_seconds=0.05)
    try:
        next(reader)
    except TimeoutError as exc:
        assert "tidak mengirim frame" in str(exc)
    else:
        raise AssertionError("Blocked FFmpeg pipe must time out.")
    assert process.killed.is_set()
