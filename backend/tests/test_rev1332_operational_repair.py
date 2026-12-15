from app.core.release_identity import RECOVERY_REVISION

def test_health_contract_single_source():
    from scripts.ops import startup
    from app.main import liveness
    from app.api.routes_core import health
    import asyncio
    l=asyncio.run(liveness());h=health()
    assert startup.RECOVERY_REVISION==RECOVERY_REVISION==l['recovery_revision']==h['recovery_revision']
    assert l['installation_id']==h['installation_id']
