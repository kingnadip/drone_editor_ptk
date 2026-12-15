"""Canonical transport ontology shared by every visual AI consumer.

Road traffic classes and non-road transport are intentionally separate groups:
train, airplane, boat and ship remain first-class detectable objects and are never
suppressed by this taxonomy. They are excluded only from road-traffic metrics.
"""
from __future__ import annotations

ALIASES = {
    "motorbike": "motorcycle", "motor-cycle": "motorcycle", "motor": "motorcycle",
    "bike": "bicycle", "cycle": "bicycle", "pedestrian": "person", "people": "person",
    "human": "person", "lorry": "truck", "semi": "truck", "pickup-truck": "pickup",
    "pick-up": "pickup", "awning-tricycle": "tricycle", "motor-tricycle": "tricycle",
    "auto-rickshaw": "motorized-three-wheeler",
    "rickshaw": "nonmotorized-three-wheeler", "cycle-rickshaw": "nonmotorized-three-wheeler",
    "aeroplane": "airplane", "plane": "airplane", "air-craft": "airplane",
    "railway-train": "train", "freight-train": "train", "ship": "ship",
    "ferry": "ship", "vessel": "boat", "watercraft": "boat",
}

ROAD_MOTOR_VEHICLES = frozenset({
    "motorcycle", "car", "van", "pickup", "bus", "truck", "trailer",
    "motorized-three-wheeler", "tricycle", "other-vehicle",
})
ROAD_NON_MOTOR_VEHICLES = frozenset({"bicycle", "nonmotorized-three-wheeler"})
PEDESTRIAN_CLASSES = frozenset({"person"})
ROAD_USER_CLASSES = frozenset(ROAD_MOTOR_VEHICLES | ROAD_NON_MOTOR_VEHICLES | PEDESTRIAN_CLASSES)
NON_ROAD_TRANSPORT = frozenset({"train", "airplane", "boat", "ship"})
OTHER_TRANSPORT = frozenset({"other-transport"})
TRANSPORT_CLASSES = frozenset(ROAD_MOTOR_VEHICLES | ROAD_NON_MOTOR_VEHICLES | NON_ROAD_TRANSPORT | OTHER_TRANSPORT)

CLASS_GROUPS = {
    **{name: "road_motor_vehicle" for name in ROAD_MOTOR_VEHICLES},
    **{name: "road_non_motor_vehicle" for name in ROAD_NON_MOTOR_VEHICLES},
    **{name: "pedestrian" for name in PEDESTRIAN_CLASSES},
    **{name: "non_road_transport" for name in NON_ROAD_TRANSPORT},
    **{name: "other_transport" for name in OTHER_TRANSPORT},
}

# COCO class names use zero-based detector class indices (person=0, bicycle=1).
COCO_ZERO_BASED_CLASSES = {
    0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 4: "airplane",
    5: "bus", 6: "train", 7: "truck", 8: "boat",
}

ONTOLOGY = [
    {"id": 0, "name": "motorcycle", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 1, "name": "bicycle", "group": "road_non_motor_vehicle", "traffic_countable": True},
    {"id": 2, "name": "car", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 3, "name": "van", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 4, "name": "pickup", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 5, "name": "bus", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 6, "name": "truck", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 7, "name": "trailer", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 8, "name": "motorized-three-wheeler", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 9, "name": "nonmotorized-three-wheeler", "group": "road_non_motor_vehicle", "traffic_countable": True},
    {"id": 10, "name": "person", "group": "pedestrian", "traffic_countable": True},
    {"id": 11, "name": "unknown-road-user", "group": "road_user_uncertain", "traffic_countable": False},
    {"id": 12, "name": "other-vehicle", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 13, "name": "tricycle", "group": "road_motor_vehicle", "traffic_countable": True},
    {"id": 100, "name": "train", "group": "non_road_transport", "traffic_countable": False},
    {"id": 101, "name": "airplane", "group": "non_road_transport", "traffic_countable": False},
    {"id": 102, "name": "boat", "group": "non_road_transport", "traffic_countable": False},
    {"id": 103, "name": "ship", "group": "non_road_transport", "traffic_countable": False},
    {"id": 104, "name": "other-transport", "group": "other_transport", "traffic_countable": False},
]


def normalize_class_label(label: object) -> str:
    raw = str(label or "").casefold().strip().replace("_", "-").replace(" ", "-")
    return ALIASES.get(raw, raw)


def label_from_class_id(class_id: object) -> str | None:
    try: return COCO_ZERO_BASED_CLASSES.get(int(class_id))
    except (TypeError, ValueError): return None


def class_group(label: object) -> str:
    return CLASS_GROUPS.get(normalize_class_label(label), "other_or_unknown")


def is_road_motor_vehicle(label: object) -> bool:
    return normalize_class_label(label) in ROAD_MOTOR_VEHICLES


def is_road_user_vehicle(label: object) -> bool:
    return normalize_class_label(label) in ROAD_MOTOR_VEHICLES or normalize_class_label(label) in ROAD_NON_MOTOR_VEHICLES


def is_road_user(label: object) -> bool:
    return normalize_class_label(label) in ROAD_USER_CLASSES


def is_non_road_transport(label: object) -> bool:
    return normalize_class_label(label) in NON_ROAD_TRANSPORT


def is_transport_object(label: object) -> bool:
    return normalize_class_label(label) in TRANSPORT_CLASSES


def ontology_payload() -> dict:
    return {"version": "uaip.transport-ontology.v1", "classes": ONTOLOGY,
            "policy": {"non_road_transport_is_supported": True,
                       "non_road_transport_is_filtered_from_road_metrics_only": True,
                       "unknown_labels_are_preserved": True},
            "coco_zero_based_mapping": {str(k): v for k, v in COCO_ZERO_BASED_CLASSES.items()}}
