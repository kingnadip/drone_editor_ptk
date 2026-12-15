"""Read-only source contract inventory; no app startup, model load, or network."""
from pathlib import Path
import ast, json, re
ROOT=Path(__file__).resolve().parents[2]
OUT=ROOT/'docs/architecture'

def read_json(relative):
    return json.loads((ROOT/relative).read_text(encoding='utf-8'))

def literal(node, constants):
    if isinstance(node,ast.Constant) and isinstance(node.value,str): return node.value
    if isinstance(node,ast.Name): return constants.get(node.id)
    return None

def routes():
    app=ROOT/'backend/app'; found=[]
    for p in sorted([* (app/'api').glob('routes_*.py'),app/'main.py',app/'downloader/router.py',app/'compiler/router.py']):
        tree=ast.parse(p.read_text(encoding='utf-8'))
        constants={target.id:node.value.value for node in ast.walk(tree) if isinstance(node,ast.Assign) and isinstance(node.value,ast.Constant) and isinstance(node.value.value,str) for target in node.targets if isinstance(target,ast.Name)}
        prefixes={'app':''}
        for node in ast.walk(tree):
            if isinstance(node,ast.Assign) and isinstance(node.value,ast.Call) and isinstance(node.value.func,ast.Name) and node.value.func.id=='APIRouter':
                prefix=next((literal(k.value,constants) for k in node.value.keywords if k.arg=='prefix'),'')
                for target in node.targets:
                    if isinstance(target,ast.Name): prefixes[target.id]=prefix
        for node in ast.walk(tree):
            if not isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
            for d in node.decorator_list:
                if not isinstance(d,ast.Call) or not isinstance(d.func,ast.Attribute) or not isinstance(d.func.value,ast.Name) or d.func.attr not in ('get','post','put','patch','delete','websocket','head','options'):continue
                name=d.func.value.id
                if name not in prefixes or not d.args:continue
                path=literal(d.args[0],constants);prefix=prefixes[name]
                if path is None or prefix is None:continue
                found.append({'method':d.func.attr.upper(),'path':prefix+path,'file':p.relative_to(ROOT).as_posix(),'line':node.lineno,'handler':node.name})
    return sorted(found,key=lambda r:(r['path'],r['method'],r['file']))

def cell(x): return str(x if x is not None else '—').replace('|','\\|').replace('\n',' ')

def main():
    models=read_json('backend/app/core/uaip/model_catalog.json')['models']
    datasets=read_json('backend/app/core/uaip/dataset_catalog.json')
    provisioning=read_json('bootstrap/uaip_provision_manifest.json')['items']
    api=routes()
    payload={'schema':'uaip-traceability-v1','note':'Static source inventory; runtime availability and dynamic routes not proven.','routes':api,'models':models,'datasets':datasets,'provisioning':provisioning}
    (OUT/'TRACEABILITY.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    lines=['# Indeks traceability UAIP Rev133.10','', 'Dihasilkan dari AST Python dan manifest JSON. Tidak mengimpor backend, tidak mengunduh data. Status adalah katalog, bukan hasil self-test PC. Rute dinamis/mount yang tidak berbentuk dekorator literal tidak termasuk.', '', f'Jumlah: {len(api)} deklarasi route, {len(models)} model, {len(datasets)} dataset, {len(provisioning)} item provisioning.', '', '## Route → handler → file', '', '| Metode | Endpoint | Handler / baris | File |','|---|---|---|---|']
    for r in api:lines.append('| '+' | '.join(cell(x) for x in (r['method'],r['path'],f"{r['handler']}:{r['line']}",r['file']))+' |')
    lines+=['','## Model registry (seluruh entri)','', '| ID / model | Fungsi | Runtime | Status deklaratif | Auto install | Lisensi kode / bobot |','|---|---|---|---|---|---|']
    for m in models:lines.append('| '+' | '.join(cell(x) for x in (m['model_id']+' / '+m['name'],m['role'],m['runtime'],m['status'],m.get('auto_install'),str(m.get('code_license'))+' / '+str(m.get('checkpoint_license'))))+' |')
    lines+=['','## Dataset registry (seluruh entri)','', '| ID / nama | Versi | Status | Lisensi / batasan | Sumber |','|---|---|---|---|---|']
    for d in datasets:lines.append('| '+' | '.join(cell(x) for x in (d['dataset_id']+' / '+d['name'],d.get('version'),d.get('status'),d.get('license'),d.get('source_url')))+' |')
    lines+=['','## Provisioning manifest','', '| Item | Jenis | Otomatis | Minimum RAM (GiB, jika ditentukan) | Runtime / paket |','|---|---|---|---|---|']
    for p in provisioning:
        e=p.get('environment') or {}; lines.append('| '+' | '.join(cell(x) for x in (p['item_id']+' / '+p['title'],p.get('kind'),p.get('automatic'),p.get('min_ram_gb'),', '.join(e.get('packages') or []) or e.get('runtime_id')))+' |')
    lines+=['','Regenerasi: `python scripts/architecture/generate_traceability.py`. File JSON menyimpan metadata lengkap, termasuk URL sumber, lisensi, hash jika ada dan dependensi manifest.','']
    (OUT/'TRACEABILITY.md').write_text('\n'.join(lines),encoding='utf-8')
    print(f'{len(api)} routes; {len(models)} models; {len(datasets)} datasets; {len(provisioning)} provisioning items')
if __name__=='__main__':main()
