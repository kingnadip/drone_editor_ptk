from app.core.uaip import resources

GB = 1024 ** 3


def _profile(gpu):
    return resources._classify_profile(
        cpu={"physical": 8, "logical": 16, "percent": 35, "identity": {}},
        memory={"total_bytes": 32 * GB, "available_bytes": 18 * GB},
        gpu=gpu, os_name="nt",
    )[2]["recommendations"]


def test_gpu_admission_closes_when_vram_headroom_is_below_two_gb():
    rec = _profile({"available": True, "provider": "nvidia", "devices": ["GPU"], "cuda": True,
                    "free_memory_mb": 1500, "total_memory_mb": 8192, "utilization_percent": 30})
    assert rec["max_gpu_jobs"] == 0
    assert rec["gpu_admission_reason"] == "gpu_vram_guard"


def test_gpu_admission_opens_one_bounded_slot_when_headroom_is_sufficient():
    rec = _profile({"available": True, "provider": "nvidia", "devices": ["GPU"], "cuda": True,
                    "free_memory_mb": 6144, "total_memory_mb": 8192, "utilization_percent": 40})
    assert rec["max_gpu_jobs"] == 1
    assert rec["gpu_admission_reason"] == "single_gpu_slot"


def test_gpu_admission_closes_when_device_utilization_is_saturated():
    rec = _profile({"available": True, "provider": "nvidia", "devices": ["GPU"], "cuda": True,
                    "free_memory_mb": 6144, "total_memory_mb": 8192, "utilization_percent": 97})
    assert rec["max_gpu_jobs"] == 0
    assert rec["gpu_admission_reason"] == "gpu_utilization_guard"


def test_gpu_admission_also_respects_critical_system_ram_headroom():
    profile_id, profile_label, policy = resources._classify_profile(
        cpu={"physical": 8, "logical": 16, "percent": 20, "identity": {}},
        memory={"total_bytes": 8 * GB, "available_bytes": 2 * GB},
        gpu={"available": True, "provider": "nvidia", "devices": ["GPU"], "cuda": True,
             "free_memory_mb": 6144, "total_memory_mb": 8192, "utilization_percent": 20},
        os_name="nt",
    )
    assert policy["recommendations"]["max_gpu_jobs"] == 0
    assert policy["recommendations"]["gpu_admission_reason"] == "system_ram_guard"
