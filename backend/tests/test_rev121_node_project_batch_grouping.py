from app.services import media_library_service as service


def test_auto_node_day_key_uses_report_date_and_canonical_node():
    location, event_date, key = service._auto_node_day_key({
        "location": "Pel. Gilimanuk", "report_date": "2026-04-02",
    })
    assert location == "Pelabuhan Gilimanuk"
    assert event_date == "2026-04-02"
    assert key == "pelabuhan-gilimanuk|2026-04-02"


def test_auto_batch_name_uses_date_only_inside_node_project():
    assert service._auto_batch_name("2026-04-02") == "Auto · 2026-04-02"
    assert service._auto_batch_name("2026-04-02", 2) == "Auto · 2026-04-02 · 02"


def test_node_day_batch_reuses_same_project_and_date(monkeypatch):
    class FakeDB:
        def __init__(self):
            self.rows = [{"id": 41, "name": "Auto · 2026-04-02"}]
        def get_settings(self):
            return {"default_final_duration": 30, "default_trip_mode": "round_trip", "default_concurrency": 2}
        def get(self, table, key):
            if table == "projects": return {"id": key, "template_code": "pelabuhan", "location_name": "Pelabuhan Gilimanuk"}
            return None
        def query(self, sql, params=()):
            if "FROM batch_jobs" in sql and params[0] == 7:
                return self.rows
            return []
    fake = FakeDB()
    monkeypatch.setattr(service, "db", fake)
    monkeypatch.setattr(service, "_batch_item_count", lambda batch_id: 3 if batch_id == 41 else 0)
    monkeypatch.setattr(service, "_move_idle_legacy_auto_batches", lambda *a, **k: 0)
    monkeypatch.setattr(service.batch_service, "get_batch", lambda batch_id: {"id": batch_id, "name": "Auto · 2026-04-02"})
    created = []
    monkeypatch.setattr(service.batch_service, "create_batch", lambda *a, **k: created.append((a, k)) or {"id": 99})

    result = service._find_or_create_node_day_batch(7, {
        "location": "Pelabuhan Gilimanuk", "report_date": "2026-04-02",
    })

    assert result["id"] == 41
    assert created == []


def test_node_day_batch_separates_different_dates_and_nodes(monkeypatch):
    assert service._auto_node_day_key({"location": "Pelabuhan Gilimanuk", "report_date": "2026-04-02"})[2] != \
           service._auto_node_day_key({"location": "Pelabuhan Gilimanuk", "report_date": "2026-04-03"})[2]
    assert service._auto_node_day_key({"location": "Pelabuhan Gilimanuk", "report_date": "2026-04-02"})[2] != \
           service._auto_node_day_key({"location": "Pelabuhan Ketapang", "report_date": "2026-04-02"})[2]
