from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path

import pytest

from app.downloader.jobs import Batch, BatchManager, Job, JobStatus
from app.downloader.ytdlp import DownloadFailedError, YtDlpDownloader, _youtube_retry_policy, translate_error
from app.services.cloud_source_ingestion import PublicSharePointClient


class _FakeDownloader:
    def download(self, *args, **kwargs):  # pragma: no cover - not invoked by scheduler tests
        raise AssertionError("fake downloader should not be invoked")


class _Response(io.BytesIO):
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
        super().__init__(body)
        self.status = status
        self.headers = headers or {}

    def getcode(self):
        return self.status


class _BrokenResponse(_Response):
    def __init__(self, first_chunk: bytes, *, headers: dict[str, str]):
        super().__init__(first_chunk, status=200, headers=headers)
        self._raised = False

    def read(self, size=-1):
        if not self._raised:
            self._raised = True
            return super().read(size)
        raise OSError("network connection dropped during transfer")


def _sharepoint_client(monkeypatch, response_factory):
    client = PublicSharePointClient.__new__(PublicSharePointClient)
    requests = []

    def fake_open(url, accept="*/*", headers=None):
        requests.append(dict(headers or {}))
        return response_factory(url, accept, headers or {})

    monkeypatch.setattr(client, "open", fake_open)
    return client, requests


def _write_resume_sidecar(part: Path, url: str, *, size: int = 6):
    import hashlib

    sidecar = part.with_name(part.name + ".meta.json")
    sidecar.write_text(json.dumps({
        "schema_version": 1,
        "url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest(),
        "expected_size": size,
        "source_etag": "graph-etag-1",
        "source_modified": "Tue, 08 Dec 2026 00:00:00 GMT",
        "http_etag": '"http-etag-1"',
        "http_last_modified": "Tue, 08 Dec 2026 00:00:00 GMT",
    }), encoding="utf-8")
    return sidecar


def test_sharepoint_resumes_with_range_and_if_range_and_publishes_only_complete_file(monkeypatch, tmp_path):
    url = "https://tenant.sharepoint.com/download/file-token"
    target = tmp_path / "clip.mp4"
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"abc")
    sidecar = _write_resume_sidecar(part, url)
    headers = {
        "Content-Range": "bytes 3-5/6",
        "Content-Length": "3",
        "ETag": '"http-etag-1"',
        "Last-Modified": "Tue, 08 Dec 2026 00:00:00 GMT",
    }
    client, requests = _sharepoint_client(monkeypatch, lambda *_: _Response(b"def", status=206, headers=headers))

    size = client.download(url, target, expected_size=6, etag="graph-etag-1",
                           modified="Tue, 08 Dec 2026 00:00:00 GMT")

    assert size == 6
    assert target.read_bytes() == b"abcdef"
    assert not part.exists() and not sidecar.exists()
    assert requests[0]["Range"] == "bytes=3-"
    assert requests[0]["If-Range"] == '"http-etag-1"'


def test_sharepoint_network_failure_keeps_part_and_next_attempt_resumes(monkeypatch, tmp_path):
    url = "https://tenant.sharepoint.com/download/file-token"
    target = tmp_path / "clip.mp4"
    part = target.with_name(target.name + ".part")
    first_headers = {"Content-Length": "6", "ETag": '"http-etag-1"',
                     "Last-Modified": "Tue, 08 Dec 2026 00:00:00 GMT"}
    client, first_requests = _sharepoint_client(
        monkeypatch, lambda *_: _BrokenResponse(b"abc", headers=first_headers))

    with pytest.raises(OSError, match="network connection dropped"):
        client.download(url, target, expected_size=6, etag="graph-etag-1",
                        modified="Tue, 08 Dec 2026 00:00:00 GMT")

    sidecar = part.with_name(part.name + ".meta.json")
    assert part.read_bytes() == b"abc"
    assert sidecar.is_file()
    assert not target.exists()

    second_headers = {"Content-Range": "bytes 3-5/6", "Content-Length": "3",
                      "ETag": '"http-etag-1"',
                      "Last-Modified": "Tue, 08 Dec 2026 00:00:00 GMT"}
    client, second_requests = _sharepoint_client(
        monkeypatch, lambda *_: _Response(b"def", status=206, headers=second_headers))
    assert client.download(url, target, expected_size=6, etag="graph-etag-1",
                           modified="Tue, 08 Dec 2026 00:00:00 GMT") == 6
    assert target.read_bytes() == b"abcdef"
    assert second_requests[0]["Range"] == "bytes=3-"
    assert second_requests[0]["If-Range"] == '"http-etag-1"'
    assert first_requests[0] == {}


def test_sharepoint_server_ignoring_range_restarts_instead_of_appending(monkeypatch, tmp_path):
    url = "https://tenant.sharepoint.com/download/file-token"
    target = tmp_path / "clip.mp4"
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"abc")
    sidecar = _write_resume_sidecar(part, url)
    headers = {"Content-Length": "6", "ETag": '"http-etag-1"',
               "Last-Modified": "Tue, 08 Dec 2026 00:00:00 GMT"}
    client, requests = _sharepoint_client(monkeypatch, lambda *_: _Response(b"abcdef", status=200, headers=headers))

    assert client.download(url, target, expected_size=6, etag="graph-etag-1",
                           modified="Tue, 08 Dec 2026 00:00:00 GMT") == 6
    assert target.read_bytes() == b"abcdef"
    assert requests[0]["Range"] == "bytes=3-"
    assert not part.exists() and not sidecar.exists()


def test_sharepoint_size_mismatch_never_publishes_partial_target(monkeypatch, tmp_path):
    url = "https://tenant.sharepoint.com/download/file-token"
    target = tmp_path / "clip.mp4"
    headers = {"Content-Length": "6", "ETag": '"http-etag-1"'}
    client, _ = _sharepoint_client(monkeypatch, lambda *_: _Response(b"abc", status=200, headers=headers))

    with pytest.raises(RuntimeError, match="belum lengkap"):
        client.download(url, target, expected_size=6, etag="graph-etag-1")
    assert not target.exists()
    assert target.with_name(target.name + ".part").read_bytes() == b"abc"


def test_ytdlp_retry_policy_schedules_429_but_not_auth_or_antibot_challenges():
    message, retryable = translate_error("HTTP Error 429: Too Many Requests")
    assert "HTTP 429" in message
    assert _youtube_retry_policy("HTTP Error 429: Too Many Requests", retryable) == (True, 900)

    message, retryable = translate_error("HTTP Error 403: Forbidden")
    assert retryable is False
    assert _youtube_retry_policy("HTTP Error 403: Forbidden", retryable) == (False, None)

    message, retryable = translate_error("Sign in to confirm you're not a bot")
    assert retryable is False
    assert _youtube_retry_policy("Sign in to confirm you're not a bot", retryable) == (False, None)

    options = YtDlpDownloader()._base_opts(1080)
    assert options["continuedl"] is True
    assert options["nopart"] is False


def test_persistent_retry_schedule_survives_history_reload_and_dispatches_when_due(tmp_path, monkeypatch):
    job = Job(id="job-1", batch_id="batch-1", index=1, url="https://www.youtube.com/watch?v=abcdefghijk",
              base_name="Clip", metadata={}, attempts=1)
    batch = Batch(id="batch-1", created_at="2026-12-08T00:00:00+00:00", quality=1080,
                  parallel=1, output_dir=str(tmp_path), conflict_behavior="rename", jobs=[job])
    manager = BatchManager(_FakeDownloader(), tmp_path / "history")
    manager.batches[batch.id] = batch

    asyncio.run(manager._schedule_retry(batch, job, "Koneksi terputus"))
    scheduled_at = job.retry_at
    assert job.status == JobStatus.RETRY_WAIT
    assert job.retry_reason == "transient_network"
    assert scheduled_at is not None and scheduled_at > time.time()
    assert batch.summary()["retry_wait"] == 1
    assert batch.summary()["finished"] is False

    manager.save(batch)
    recovered = BatchManager(_FakeDownloader(), tmp_path / "history")
    assert recovered.load_history() == 1
    restored = recovered.get(batch.id).jobs[0]
    assert restored.status == JobStatus.RETRY_WAIT
    assert restored.retry_at == scheduled_at

    restored.retry_at = time.time() - 1
    recovered.save(recovered.get(batch.id))
    started = []
    monkeypatch.setattr(recovered, "start", lambda _batch, jobs=None: started.extend(jobs or []))
    assert recovered._dispatch_due_retries() == 1
    assert restored.status == JobStatus.PENDING
    assert restored.retry_at is None
    assert started == [restored]


def test_retry_delay_is_exponential_bounded_and_provider_delay_is_respected(tmp_path):
    job = Job(id="job-2", batch_id="batch-2", index=1, url="https://www.youtube.com/watch?v=abcdefghijk",
              base_name="Clip", metadata={})
    manager = BatchManager(_FakeDownloader(), tmp_path / "history")
    assert manager._retry_delay_seconds(job) == 60
    job.attempts = 2
    assert manager._retry_delay_seconds(job) == 120
    job.attempts = 20
    assert manager._retry_delay_seconds(job) == 1800
    assert manager._retry_delay_seconds(job, 900) == 900
    assert manager._retry_delay_seconds(job, 7200) == 1800


def test_uaip_network_retry_baseline_is_five_minutes():
    root = Path(__file__).resolve().parents[2]
    config = json.loads((root / "config/uaip/provisioning.json").read_text(encoding="utf-8"))
    assert config["transient_failure_retry_seconds"] == 300

    from app.core.uaip import provisioning
    settings = {"automatic_transient_failure_retries": True,
                "transient_failure_retry_seconds": 300,
                "transient_failure_retry_max_seconds": 28800}
    row = {"attempt": 1, "error": "URLError: connection timed out", "result": {"retryable": True}}
    assert provisioning._transient_failure_retry_delay(row, settings) == 300
    row["attempt"] = 2
    assert provisioning._transient_failure_retry_delay(row, settings) == 600


def test_cloud_import_reuses_failed_job_folder_when_operator_resubmits_same_public_link(monkeypatch):
    import hashlib
    from app.api import routes_sources

    url = "https://tenant.sharepoint.com/:f:/s/public-folder"
    digest = hashlib.sha256(url.encode()).hexdigest()
    existing_job_id = "cloud-job-preserve-part"
    payload = {"source_url_sha256": digest}

    class FakeDB:
        def query(self, *_args, **_kwargs):
            return [{"job_id": existing_job_id, "status": "failed",
                     "payload_text": json.dumps(payload)}]

    class FakeExecutor:
        def __init__(self):
            self.calls = []

        def submit(self, *args):
            self.calls.append(args)

    executor = FakeExecutor()
    updates = []
    monkeypatch.setattr(routes_sources, "db", FakeDB())
    monkeypatch.setattr(routes_sources, "_CLOUD_IMPORT_EXECUTOR", executor)
    monkeypatch.setattr(routes_sources, "_cloud_job_update", lambda job_id, values: updates.append((job_id, values)))
    monkeypatch.setattr(routes_sources, "_now", lambda: "2026-12-08T00:00:00+00:00")
    monkeypatch.setattr("app.services.cloud_source_ingestion.classify_cloud_url", lambda _url: "sharepoint")

    body = routes_sources.CloudSourceImportBody(url=url, rights_confirmed=True)
    result = routes_sources.start_cloud_source_import(body)

    assert result["job_id"] == existing_job_id
    assert result["resumed_existing_job"] is True
    assert executor.calls[0][1] == existing_job_id
    assert executor.calls[0][2] == url
    assert updates[0][0] == existing_job_id
    assert updates[0][1]["status"] == "queued"


def test_network_recovery_accelerates_transient_jobs_but_not_provider_cooldowns(tmp_path, monkeypatch):
    network_job = Job(id="network-job", batch_id="batch-network", index=1,
                      url="https://www.youtube.com/watch?v=abcdefghijk", base_name="Network",
                      metadata={}, status=JobStatus.RETRY_WAIT,
                      retry_at=time.time() + 1200, retry_reason="transient_network")
    cooldown_job = Job(id="cooldown-job", batch_id="batch-network", index=2,
                       url="https://www.youtube.com/watch?v=abcdefghijk", base_name="Cooldown",
                       metadata={}, status=JobStatus.RETRY_WAIT,
                       retry_at=time.time() + 120, retry_reason="provider_cooldown")
    batch = Batch(id="batch-network", created_at="2026-12-08T00:00:00+00:00", quality=1080,
                  parallel=1, output_dir=str(tmp_path), conflict_behavior="rename",
                  jobs=[network_job, cooldown_job])
    manager = BatchManager(_FakeDownloader(), tmp_path / "history")
    manager.batches[batch.id] = batch
    started = []
    monkeypatch.setattr(manager, "start", lambda _batch, jobs=None: started.extend(jobs or []))

    assert manager._dispatch_due_retries(network_online=True) == 1
    assert network_job.status == JobStatus.PENDING
    assert cooldown_job.status == JobStatus.RETRY_WAIT
    assert started == [network_job]
