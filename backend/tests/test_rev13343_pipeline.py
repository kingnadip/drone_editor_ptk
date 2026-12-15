from app.services import editorial_pipeline as e

def test_trimmer_auto_export_requests_score_based_duration_selection(monkeypatch):
    evidence={"freshness":{"state":"current"},"analysis":{"candidates":[{"candidate_id":1}],"provenance":{"trimmer_analysis_job_id":42}}}
    monkeypatch.setattr(e,"get_evidence",lambda _video_id:evidence)
    monkeypatch.setattr(e,"list_plans",lambda:[])
    captured={}
    plan={"id":"ed_test","clips":[{"clip_id":"ec_001"}],"auto_render_allowed":True}
    def create_plan(video_id,**kwargs):
        captured.update(kwargs);return plan
    monkeypatch.setattr(e,"create_plan",create_plan)
    monkeypatch.setattr(e,"schedule_auto_render",lambda _plan_id:True)
    monkeypatch.setattr(e,"get_plan",lambda _plan_id:plan)
    result=e.create_auto_plan(7)
    assert captured["output_duration"] is None
    assert captured["auto_generated"] is True
    assert result["id"]=="ed_test"


def test_site_identity_keeps_compound_project_ownership_without_geospatial_services():
    from app.services.site_identity import compound_group, key
    assert key("Pel. Gilimanuk") == "pelabuhan gilimanuk"
    assert set(compound_group("Pel. Merak")) == {"Pel. Merak", "Pel. Indah Kiat", "Cikuasa Atas"}
    assert compound_group("Pel. Wika Beton") == ("Pel. Wika Beton", "Pel. SMA")

def test_auto_editorial_status_exposes_manual_compiler_review(monkeypatch):
    plan={"id":"ed_42","auto_generated":True,"source":{"video_id":42},"status":"completed","auto_render_status":"completed",
          "auto_render_progress":1.0,"auto_render_output_path":"/tmp/result.mp4",
          "engines":{"rendering":{"project_id":"cmp_42"}},
          "settings":{"output_duration_target":30.0,"output_duration_recommended":28.5},"warnings":[]}
    monkeypatch.setattr(e,"list_plans",lambda:[plan])
    state=e.get_auto_status(42)
    assert state["compiler_project_id"]=="cmp_42"
    assert state["output_duration_target"]==30.0
    assert state["output_duration_recommended"]==28.5
