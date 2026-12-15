"""Shared AI infrastructure for DroneVideoPlatform.

The package is intentionally dependency-light. It coordinates evidence reuse
without coupling Trimmer, AI Analysis, or Transport business logic.
"""
from .policy import SamplingPolicy, resolve_sampling_policy
from .detection import detect_regions_shared, clear_detection_cache, detection_cache_stats
from .evidence_store import SharedDetectionEvidenceStore, get_shared_detection_store
from .frame_broker import SharedFrameBroker, read_frame_shared, frame_broker_stats
from .scheduler import DAGScheduler, JobSpec, JobResult, get_shared_scheduler
from .evidence import provenance_for_file
from .canonical_vehicle_taxonomy import normalize_class_label, class_group
from .orchestration import SharedDAGOrchestrator, get_shared_orchestrator

__all__ = [
    "SamplingPolicy", "resolve_sampling_policy",
    "detect_regions_shared", "clear_detection_cache", "detection_cache_stats",
    "SharedDetectionEvidenceStore", "get_shared_detection_store",
    "SharedFrameBroker", "read_frame_shared", "frame_broker_stats",
    "DAGScheduler", "JobSpec", "JobResult", "get_shared_scheduler",
    "provenance_for_file", "normalize_class_label", "class_group", "SharedDAGOrchestrator", "get_shared_orchestrator",
    "Pass1FeatureCache", "get_pass1_feature_cache", "EvaluationLabStore", "get_evaluation_lab_store",
    "source_video_split", "summarize_detection_metrics", "evaluate_detector",
    "VisualEvidenceStore", "get_visual_evidence_store", "build_frame_evidence", "pipeline_status",
]

from .visual_evidence_store import VisualEvidenceStore, get_visual_evidence_store
from .pipeline import build_frame_evidence, pipeline_status

from .pass1_feature_cache import Pass1FeatureCache, get_pass1_feature_cache
from .drone_evaluation_lab import (
    EvaluationLabStore, get_evaluation_lab_store, source_video_split,
    summarize_detection_metrics, evaluate_detector,
)
