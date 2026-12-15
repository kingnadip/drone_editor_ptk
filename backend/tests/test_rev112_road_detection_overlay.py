from app.services.ai_service import _road_overlay_detections
from app.services.traffic_intelligence import _canonical_road_vehicle, _vehicle_class_ids


def _row(label, class_id, confidence=0.8, box=(0.1, 0.1, 0.3, 0.4)):
    return {"label": label, "class_id": class_id, "confidence": confidence, "box": list(box)}


def test_overlay_keeps_road_users_and_rare_nonroad_transport_context():
    rows = [
        _row("motorcycle", 3, 0.38),
        _row("bicycle", 1, 0.38),
        _row("train", 6, 0.99),
        _row("airplane", 4, 0.99),
        _row("boat", 8, 0.40),
        _row("ship", 8, 0.39),
    ]
    result = _road_overlay_detections(rows)
    labels = {row["label"] for row in result}
    assert {"motorcycle", "bike", "train", "airplane", "boat", "ship"}.issubset(labels)
    context = [row for row in result if row.get("context_transport")]
    assert {row["label"] for row in context} == {"train", "airplane", "boat", "ship"}
    assert all(row["traffic_countable"] is False for row in context)


def test_overlay_rejects_low_confidence_and_invalid_boxes():
    rows = [
        _row("car", 2, 0.39),
        _row("car", 2, 0.90, (0.8, 0.8, 0.2, 0.2)),
        _row("truck", 7, 0.80),
    ]
    result = _road_overlay_detections(rows)
    assert [row["label"] for row in result] == ["truck"]


def test_transport_metrics_remain_motor_vehicle_only_while_overlay_supports_bike():
    assert _vehicle_class_ids(None) == {2, 3, 5, 7}
    assert _canonical_road_vehicle(_row("bicycle", 1, 0.70))[0] is None
    assert _canonical_road_vehicle(_row("motorcycle", 3, 0.70))[0] == "motorcycle"
    assert _canonical_road_vehicle(_row("train", 6, 0.99))[0] is None
    assert _canonical_road_vehicle(_row("airplane", 4, 0.99))[0] is None
