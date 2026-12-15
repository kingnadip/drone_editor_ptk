from __future__ import annotations
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..core.uaip import UAIP_VERSION
from ..core.release_identity import RECOVERY_REVISION
from ..core.uaip import artifacts, datasets, models, resources, store, provisioning
from ..core.uaip.orchestrator import WorkflowError, get_orchestrator

router = APIRouter(prefix="/api/v2", tags=["UAIP Rev133"])


class DatasetRegistration(BaseModel):
    dataset_id: str = Field(min_length=2, max_length=100)
    name: str = Field(min_length=2, max_length=200)
    version: str = Field(default="unversioned", max_length=80)
    license: str = Field(min_length=2, max_length=300)
    source_url: str | None = Field(default=None, max_length=1000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ArtifactRegistration(BaseModel):
    path: str = Field(min_length=1, max_length=2000)
    kind: str = Field(min_length=2, max_length=100)
    media_id: str | None = None
    job_id: str | None = None
    schema_version: str = "1"
    metadata: dict[str, Any] = Field(default_factory=dict)
    input_artifact_ids: list[str] = Field(default_factory=list, max_length=200)


class ArtifactDependencyRequest(BaseModel):
    artifact_id: str = Field(min_length=5, max_length=160)
    depends_on_artifact_id: str = Field(min_length=5, max_length=160)
    relation: str = Field(default="input", min_length=2, max_length=80)


class OperatorProvisioningRequest(BaseModel):
    profile: str = Field(min_length=2, max_length=40)
    acknowledge_agpl: bool = False



@router.get("/uaip/status")
def uaip_status():
    store.init_db()
    model_rows = models.list_models()
    dataset_rows = datasets.list_datasets()
    with store.connect() as con:
        counts = {row["status"]: row["n"] for row in con.execute("SELECT status, count(*) n FROM uaip_jobs GROUP BY status")}
    return {"name": "Unified AI Processing Platform", "revision": "Rev" + RECOVERY_REVISION,
            "version": UAIP_VERSION, "control_plane": "ready", "database": str(store.db_path()),
            "models": {"total": len(model_rows), "installed": sum(x["status"] in {"installed","validated","production_ready"} for x in model_rows),
                       "catalogued": len(model_rows)},
            "datasets": {"total": len(dataset_rows), "registered": sum(x["status"] == "registered" for x in dataset_rows)},
            "jobs": {"total": sum(counts.values()), "by_status": counts}, "resource_tier": resources.resource_snapshot()["resource_tier"]}


@router.get("/workflows")
def workflows():
    return {"workflows": [
        {"workflow_id":"system_diagnostics","title":"System diagnostics","available":True,
         "description":"Pemeriksaan runtime, storage, GPU provider, model dan dataset registry.","handlers":["uaip.system_diagnostics"]},
        {"workflow_id":"artifact_integrity","title":"Artifact integrity audit","available":True,
         "description":"Memeriksa keberadaan file dan SHA-256 artefak terdaftar.","handlers":["uaip.artifact_integrity"]},
        {"workflow_id":"uaip_first_run_provisioning","title":"Automatic background provisioning","available":True,
         "description":"Standalone control-plane worker; mulai sebelum backend/frontend siap, menggunakan checkpoint persisten dan resource/license gates.","handlers":["uaip.provision_item"]},
        {"workflow_id":"legacy_compatibility","title":"Rev132.1 compatibility jobs","available":True,
         "description":"Job lama tetap berjalan pada queue aslinya; Global Registry dapat menyimpan referensinya."}
    ], "registered_handlers": get_orchestrator().handlers()}


@router.get("/provisioning/status")
def provisioning_status():
    return provisioning.provisioning_status(read_only=True)


@router.get("/provisioning/profiles")
def provisioning_profiles():
    """List selectable model/runtime profiles and explicit operator selections."""
    return provisioning.operator_profile_catalog()


@router.post("/provisioning/operator-setup")
def start_operator_provisioning(body: OperatorProvisioningRequest):
    """Enable optional runtime/model components through a persistent, serialized DAG."""
    try:
        orchestrator = None if str(provisioning.config().get("execution_mode") or "").casefold() == "standalone_worker" else get_orchestrator()
        return provisioning.enable_operator_profile(body.profile, acknowledge_agpl=body.acknowledge_agpl,
                                                     orchestrator=orchestrator)
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except WorkflowError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"Tidak dapat menjadwalkan profil AI: {exc}")


@router.post("/provisioning/start")
def start_provisioning(retry_failed:bool=False):
    """Queue incomplete provisioning components; validated installations are reused."""
    try:
        if str(provisioning.config().get("execution_mode") or "").casefold() == "standalone_worker":
            worker = provisioning.launch_standalone_worker()
            return {"state": "worker_started" if worker.get("state") == "requested" else "worker_start_failed",
                    "worker": worker, "provisioning": provisioning.provisioning_status()}
        orchestrator = get_orchestrator()
        provisioning.register_handler(orchestrator)
        job = provisioning.ensure_provisioning_job(orchestrator, retry_failed=retry_failed)
        return {"state": "scheduled" if job else "nothing_to_install",
                "job": job, "provisioning": provisioning.provisioning_status()}
    except WorkflowError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"Tidak dapat menjadwalkan provisioning: {exc}")



@router.post("/provisioning/items/{item_id}/retry")
def retry_provisioning_item(item_id: str):
    try:
        orchestrator = None if str(provisioning.config().get("execution_mode") or "").casefold() == "standalone_worker" else get_orchestrator()
        job = provisioning.retry_item(orchestrator, item_id)
        return {"state": "scheduled" if job.get("job_id") else job.get("state", "queued"),
                "job": job, "provisioning": provisioning.provisioning_status()}
    except KeyError:
        raise HTTPException(404, "Provisioning item tidak ditemukan.")
    except WorkflowError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"Tidak dapat mengulang provisioning: {exc}")


@router.get("/jobs")
def list_jobs(limit: int = 100, status: str | None = None):
    return {"jobs": get_orchestrator().list_jobs(limit, status)}


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    try: return get_orchestrator().get_job(job_id)
    except KeyError: raise HTTPException(404, "Job tidak ditemukan.")


@router.post("/jobs/system-diagnostics")
def create_diagnostics_job():
    return get_orchestrator().create_diagnostic_job()


@router.post("/jobs/artifact-integrity")
def create_artifact_audit_job(limit: int = 500):
    if limit < 1 or limit > 5000: raise HTTPException(400, "limit harus 1–5000.")
    return get_orchestrator().create_job("artifact_integrity", "UAIP artifact integrity audit", [
        {"task_key":"verify_artifacts","title":"Verifikasi file dan hash artifact","handler":"uaip.artifact_integrity",
         "worker_pool":"io","payload":{"limit":limit},"max_attempts":2}])


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    try: return get_orchestrator().cancel_job(job_id)
    except KeyError: raise HTTPException(404, "Job tidak ditemukan.")


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str):
    try: return get_orchestrator().retry_job(job_id)
    except KeyError: raise HTTPException(404, "Job tidak ditemukan.")
    except WorkflowError as exc: raise HTTPException(409, str(exc))


@router.get("/resources")
def resource_status(): return resources.resource_snapshot()


@router.get("/bootstrap/status")
def bootstrap_status():
    from ..core.config import paths
    import json
    status_file = Path(paths.data) / "models" / "ollama_bootstrap_status.json"
    if not status_file.is_file():
        return {"state":"not_started","message":"Ollama/Moondream bootstrap belum berjalan atau belum menulis status."}
    try:
        payload = json.loads(status_file.read_text(encoding="utf-8"))
        # Reflect only a successful image self-test as a validated model state.
        # Merely pulling a tag never changes the registry to production_ready.
        if payload.get("state") == "ready" and payload.get("self_test") == "passed":
            try:
                digest = str(payload.get("model_digest") or "")
                digest = digest.removeprefix("sha256:")
                digest = digest if len(digest) == 64 and all(c in "0123456789abcdefABCDEF" for c in digest) else None
                models.update_model_state("moondream_vision", "validated", sha256=digest, metadata={
                    "bootstrap_validated_at": payload.get("updated_at"),
                    "selected_model": payload.get("selected_model"),
                    "model_digest": payload.get("model_digest"),
                    "capabilities": payload.get("capabilities", []),
                    "self_test": "passed",
                })
            except Exception:
                pass
        return payload
    except (OSError, ValueError): return {"state":"unreadable","message":"Status bootstrap tidak dapat dibaca."}


@router.post("/bootstrap/ollama")
def launch_ollama_bootstrap():
    """Compatibility endpoint backed by the unified persistent provisioning DAG."""
    try:
        orchestrator = None if str(provisioning.config().get("execution_mode") or "").casefold() == "standalone_worker" else get_orchestrator()
        job = provisioning.retry_item(orchestrator, "ollama_moondream_vision")
        return {"state": "scheduled" if job.get("job_id") else job.get("state", "ready"),
                "job": job, "message": "Ollama/Moondream dikelola oleh provisioning UAIP dan tidak akan diunduh ulang jika sudah tervalidasi."}
    except KeyError:
        raise HTTPException(404, "Ollama provisioning item tidak ditemukan.")
    except Exception as exc:
        raise HTTPException(500, f"Tidak dapat menjadwalkan Ollama bootstrap: {exc}")


@router.get("/models")
def list_models(): return {"models": models.list_models(), "catalog_version": models.catalog().get("catalog_version")}


@router.get("/models/{model_id}/preflight")
def model_preflight(model_id: str):
    try: return models.installation_preflight(model_id)
    except KeyError: raise HTTPException(404, "Model tidak ditemukan.")


@router.get("/datasets")
def list_datasets(): return {"datasets": datasets.list_datasets()}


@router.post("/datasets")
def add_dataset(payload: DatasetRegistration):
    try:
        return datasets.register_dataset(payload.dataset_id, payload.name, payload.version, payload.license,
                                         payload.source_url, payload.metadata)
    except Exception as exc: raise HTTPException(400, str(exc))


@router.get("/artifacts")
def list_artifacts(limit: int = 100, media_id: str | None = None, kind: str | None = None):
    return {"artifacts": artifacts.list_artifacts(limit, media_id, kind)}


@router.post("/artifacts/register")
def register_artifact(payload: ArtifactRegistration):
    from ..core.config import paths
    root = Path(paths.data).resolve()
    source = Path(payload.path).expanduser().resolve()
    try: source.relative_to(root)
    except ValueError: raise HTTPException(403, "Artifact hanya boleh diregistrasikan dari dalam direktori data aplikasi.")
    try:
        registered = artifacts.register_file(source, payload.kind, media_id=payload.media_id, job_id=payload.job_id,
                                             schema_version=payload.schema_version, metadata=payload.metadata)
        for input_id in payload.input_artifact_ids:
            artifacts.add_dependency(registered["artifact_id"], input_id, "input")
        registered["dependencies"] = artifacts.dependencies(registered["artifact_id"])
        return registered
    except FileNotFoundError: raise HTTPException(404, "File artifact tidak ditemukan.")
    except KeyError as exc: raise HTTPException(404, f"Input artifact tidak ditemukan: {exc.args[0]}")
    except ValueError as exc: raise HTTPException(409, str(exc))


@router.post("/artifacts/dependencies")
def add_artifact_dependency(payload: ArtifactDependencyRequest):
    try:
        return artifacts.add_dependency(payload.artifact_id, payload.depends_on_artifact_id, payload.relation)
    except KeyError as exc:
        raise HTTPException(404, f"Artifact tidak ditemukan: {exc.args[0]}")
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.get("/artifacts/{artifact_id}/dependencies")
def get_artifact_dependencies(artifact_id: str):
    if not artifacts.get_artifact(artifact_id):
        raise HTTPException(404, "Artifact tidak ditemukan.")
    return {"artifact_id": artifact_id, "dependencies": artifacts.dependencies(artifact_id)}


@router.get("/ontology/transport")
def transport_ontology():
    from ..services.shared_ai.canonical_vehicle_taxonomy import ontology_payload
    return ontology_payload()
