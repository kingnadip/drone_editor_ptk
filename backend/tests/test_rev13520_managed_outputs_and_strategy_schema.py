from datetime import datetime, date, time, timezone, timedelta


def test_managed_output_roots_follow_downloader_style(tmp_path, monkeypatch):
    from app.core.config import paths
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path / 'dvp-data'))
    paths.refresh()
    paths.ensure()
    assert paths.download_results == paths.data / 'downloader' / 'downloads'
    assert paths.trimmer_results == paths.data / 'trimmer' / 'results'
    assert paths.compiler_results == paths.data / 'compiler' / 'results'
    assert paths.download_results.is_dir()
    assert paths.trimmer_results.is_dir()
    assert paths.trimmer_evidence.is_dir()
    assert paths.trimmer_manifests.is_dir()
    assert paths.trimmer_temp.is_dir() and paths.trimmer_history.is_dir()
    assert paths.compiler_projects.is_dir() and paths.compiler_assets.is_dir()
    assert paths.compiler_media.is_dir() and paths.compiler_temp.is_dir()
    from app.compiler import store
    assert store.dirs()['renders'] == paths.compiler_results
    assert store.dirs()['projects'].is_dir()
    assert store.dirs()['assets'].is_dir()
    from app.services.hourly_production import _root as hourly_root
    assert hourly_root('Pelabuhan Gilimanuk', '2026-04-07').is_relative_to(paths.compiler_results)


def test_supplied_strategy_schema_timezone_location_and_traffic_normalization():
    from app.services.strategy_postgres import normalize_video
    row = {
        'id': '0099beb1-8fa7-4276-9c20-e5636da71d53',
        'tanggal': datetime(2026, 4, 7), 'jam': time(6, 15),
        'waktu': datetime(2026, 4, 7, 5, 15, tzinfo=timezone(timedelta(hours=7))),
        'link_live': 'https://youtube.com/live/oI_vvooixFU?feature=share',
        'video_id': 'oI_vvooixFU', 'video_title': 'PEL. GILIMANUK - BALI | SELASA, 07-04-2026 | 06.15 WITA',
        'lokasi': 'Pel. Gilimanuk', 'nama_lokasi': 'Pel. Gilimanuk',
        'id_lokasi_livestreaming': 6, 'time_zone': 8,
        'kondisi_lalu_lintas': 'Lancar', 'kondisi_cuaca': 'Cerah, Tinggi Gelombang : 0.1 - 0.7 m',
        'rekayasa_lalu_lintas': None, 'deleted_at': None,
        'source_record': {'id': '0099beb1-8fa7-4276-9c20-e5636da71d53', 'time_zone': 8,
                          'kondisi_lalu_lintas': 'Lancar', 'person_in_charge': 'Restyono Ilham'},
        'location_record': {'id': 6, 'nama_lokasi': 'Pel. Gilimanuk', 'latitude': -8.1619244, 'longitude': 114.4370341},
    }
    item = normalize_video(row)
    assert item['event']['location'] == 'Pelabuhan Gilimanuk'
    assert item['event']['timezone'] == 'WITA'
    assert item['event']['traffic_raw'] == 'Lancar'
    assert item['event']['traffic_normalized'] == 'Normal Lancar'
    assert item['source_location'] == 'Pel. Gilimanuk'
    assert item['location_normalized'] == 'Pelabuhan Gilimanuk'
    assert item['time_zone_offset'] == 8
    assert item['source_record']['person_in_charge'] == 'Restyono Ilham'


def test_strategy_local_typed_record_schema_is_additive(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.database import db
    from app.services import strategy_postgres as strategy
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path / 'db'))
    paths.refresh(); db.close_thread_conn(); db.init_db()
    con = db.get_conn(); strategy._schema(con)
    columns = {r['name'] for r in con.execute('PRAGMA table_info(uaip_strategy_source_records)').fetchall()}
    assert {'source_id', 'video_id', 'event_date', 'event_time', 'timezone', 'location_normalized',
            'traffic_raw', 'traffic_normalized', 'source_record_json', 'location_record_json',
            'normalized_payload_json'} <= columns
    location_columns = {r['name'] for r in con.execute('PRAGMA table_info(uaip_strategy_location_records)').fetchall()}
    assert {'location_id', 'name_raw', 'name_normalized', 'category', 'latitude', 'longitude',
            'order_simpul', 'source_record_json'} <= location_columns
    assert con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='uaip_strategy_inbox'").fetchone()


def test_background_power_guard_is_safe_off_windows():
    from app.core.power_awake import SystemAwakeGuard
    guard = SystemAwakeGuard()
    result = guard.start()
    import os
    if os.name != 'nt':
        assert result['enabled'] is False
    assert guard.stop()['stopped'] is True


def test_task_installer_has_wake_and_diagnostic_support():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    script = (root / 'automation' / 'install_task.ps1').read_text(encoding='utf-8')
    diag = (root / 'automation' / 'diagnose_background.ps1').read_text(encoding='utf-8')
    # Legacy entry point delegates to the canonical hidden-supervisor installer.
    assert 'scripts\\ops\\install_24_7.ps1' in script and '-StartNow' in script
    assert '/waketimers' in diag and '/lastwake' in diag


def test_information_schema_mapping_matches_provided_postgres_ddl():
    from app.services import strategy_postgres as strategy
    class FakePG:
        __module__ = 'psycopg'
        def execute(self, sql):
            if sql != strategy.SCHEMA_SQL:
                raise AssertionError(sql)
            video = ('id','tanggal','jam','upt','link_live','lokasi','description','person_in_charge',
                     'created_by','created_at','updated_by','updated_at','deleted_by','deleted_at','category',
                     'file_upload','eselon_terkait','id_akun_livestreaming','video_id','video_title',
                     'video_description','video_channel_id','video_published_at','video_status_live',
                     'video_streaming_schedule','kondisi_cuaca','kondisi_lalu_lintas',
                     'id_lokasi_livestreaming','time_zone','waktu','is_download','rekayasa_lalu_lintas')
            location = ('id','nama_lokasi','kategori','created_at','created_by','updated_at','updated_by',
                        'latitude','longitude','order_simpul')
            return type('Result', (), {'fetchall': lambda self: (
                [{'table_name':'mst_live_streaming','column_name':c} for c in video] +
                [{'table_name':'mst_lokasi_livestreaming','column_name':c} for c in location]
            )})()
    schema = strategy._discover_schema(FakePG())
    assert schema['discovered'] is True
    assert schema['mapping']['kondisi_lalu_lintas'] == 'kondisi_lalu_lintas'
    assert schema['mapping']['id_lokasi_livestreaming'] == 'id_lokasi_livestreaming'
    assert schema['mapping']['time_zone'] == 'time_zone'
    assert schema['mapping']['person_in_charge'] == 'person_in_charge'
    assert schema['mapping']['master_order'] == 'order_simpul'
    assert schema['master_ready'] is True
    assert 's."kondisi_lalu_lintas"' in schema['video_sql']
    assert 's."time_zone"' in schema['video_sql']
    assert 'to_jsonb(s) AS source_record' in schema['video_sql']
    assert 'to_jsonb(l) AS source_record' in schema['master_sql']


def test_strategy_sync_persists_typed_record_and_raw_source_snapshot(tmp_path, monkeypatch):
    from app.core.config import paths
    from app.database import db
    from app.services import strategy_postgres as strategy
    from test_rev13341_strategy import Fake, config, row
    monkeypatch.setenv('ADT_DATA_DIR', str(tmp_path / 'strategy-data'))
    paths.refresh(); db.close_thread_conn(); db.init_db()
    monkeypatch.setattr(strategy, '_crypt', lambda value, protect: bytes(x ^ 0x42 for x in value))
    monkeypatch.setattr(strategy, '_connect', lambda *args: Fake([row(
        time_zone=8, kondisi_lalu_lintas='Lancar', person_in_charge='Restyono Ilham',
        category=2, eselon_terkait='ESELON1-LAUT', source_record={'person_in_charge':'Restyono Ilham','time_zone':8,'kondisi_lalu_lintas':'Lancar'}, location_record={'nama_lokasi':'Pel. Gilimanuk','id':6})]))
    strategy.save(config(rights_confirmed=False))
    result = strategy.sync_once()
    assert result['ok'] is True
    stored = dict(db.get_conn().execute("SELECT event_date,event_time,timezone,location_raw,location_normalized,traffic_raw,traffic_normalized,person_in_charge,category,eselon_terkait,source_record_json,location_record_json FROM uaip_strategy_source_records").fetchone())
    assert stored['event_date'] == '2026-04-07'
    assert stored['event_time'] == '06:15' and stored['timezone'] == 'WITA'
    assert stored['location_raw'] == 'Pel. Gilimanuk'
    assert stored['location_normalized'] == 'Pelabuhan Gilimanuk'
    assert stored['traffic_raw'] == 'Lancar' and stored['traffic_normalized'] == 'Normal Lancar'
    assert stored['person_in_charge'] == 'Restyono Ilham'
    assert 'person_in_charge' in stored['source_record_json']
    location_record = dict(db.get_conn().execute("SELECT * FROM uaip_strategy_location_records WHERE location_id='6'").fetchone())
    assert location_record['name_normalized'] == 'Pelabuhan Gilimanuk'


def test_primary_24x7_installer_registers_password_boot_task_and_interactive_dashboard():
    from pathlib import Path
    root=Path(__file__).resolve().parents[2]
    script=(root/'scripts'/'ops'/'install_24_7.ps1').read_text(encoding='utf-8')
    runner=(root/'scripts'/'ops'/'run_managed.ps1').read_text(encoding='utf-8')
    wake=(root/'scripts'/'ops'/'wake_recovery.ps1').read_text(encoding='utf-8')
    stop=(root/'scripts'/'ops'/'stop_24_7.ps1').read_text(encoding='utf-8')
    backend = (root/'scripts'/'ops'/'run_backend_managed.ps1').read_text(encoding='utf-8')
    dashboard = (root/'scripts'/'ops'/'dashboard_login.ps1').read_text(encoding='utf-8')
    assert '<LogonTrigger>' in script and '<LogonType>InteractiveToken</LogonType>' in script
    assert '<LogonTrigger>' in script and '<LogonType>InteractiveToken</LogonType>' in script
    assert '<Count>255</Count>' in script and '<Interval>PT1M</Interval>' in script
    assert '<WakeToRun>false</WakeToRun>' in script and 'RepetitionInterval' not in script
    assert 'DVP-UAIP-Wake-Recovery' in script and 'Remove-KnownStaleTask $wakeTaskName' in script
    assert 'stop.request' in backend and 'DVP_AUTO_FRONTEND_REPAIR' in backend
    assert "Start-ScheduledTask -TaskName 'DVP-UAIP-Backend-24x7'" in dashboard
    assert 'USER_STOP ' in stop and 'stop-verified.json' in stop
