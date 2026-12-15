from app.services.metadata_normalization import (
    normalize_traffic_condition, normalize_weather_condition,
    normalize_traffic_management, enrich_monitoring_metadata,
)


def test_strategy_traffic_values_are_canonical():
    assert normalize_traffic_condition("Lancar") == "Normal Lancar"
    assert normalize_traffic_condition("Mengalir") == "Normal Lancar"
    assert normalize_traffic_condition("Ramai Lancar") == "Ramai Lancar"
    assert normalize_traffic_condition("menuju arah Jakarta normal") == "Normal"
    assert normalize_traffic_condition("Sepertinya normal") == "Normal"
    assert normalize_traffic_condition("Macet total") == "Macet"
    assert normalize_traffic_condition("kondisi tidak diketahui") == "Tidak Teridentifikasi"


def test_weather_and_traffic_management_are_separate_canonical_fields():
    assert normalize_weather_condition("Cerah, Tinggi Gelombang: 0.1 - 0.7 m") == "Cerah"
    assert normalize_weather_condition("Hujan Lebat disertai angin") == "Hujan Lebat"
    assert normalize_traffic_management("Penerapan contraflow") == "Contraflow"
    assert normalize_traffic_management(None) == "Tidak Ada Informasi"


def test_enrichment_preserves_raw_values_and_adds_normalized_fields():
    result = enrich_monitoring_metadata({
        "location": "Pel. Gilimanuk",
        "event_date": "2026-04-07",
        "event_time": "06:15:00",
        "traffic_condition": "Lancar",
        "weather": "Cerah, Tinggi Gelombang : 0.1 - 0.7 m",
        "traffic_engineering": "",
    }, lookup_database=False)
    assert result["traffic_condition"] == "Normal Lancar"
    assert result["weather_condition"] == "Cerah"
    assert result["weather_raw"].startswith("Cerah,")
    assert result["traffic_management"] == "Tidak Ada Informasi"
    assert result["location_name"] == "Pelabuhan Gilimanuk"
    assert result["event_time"] == "06:15"
