"""Isolated RT-DETRv4-S fine-tuning worker using the public LibreYOLO trainer.

The candidate is never promoted automatically. It must pass the platform's
independent source-video held-out evaluation and production ONNX contract first.
"""
from __future__ import annotations
import argparse, json, os, shutil, subprocess, sys, time, zipfile
from pathlib import Path


def write_status(path: Path, **values):
    current = {}
    try: current = json.loads(path.read_text(encoding='utf-8'))
    except Exception: pass
    current.update(values, updated_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)


def run(command, log: Path, *, cwd=None):
    with log.open('a', encoding='utf-8', errors='replace') as out:
        proc = subprocess.run([str(x) for x in command], cwd=str(cwd) if cwd else None,
                              stdout=out, stderr=subprocess.STDOUT, check=False)
    if proc.returncode:
        raise RuntimeError(f'Command gagal ({proc.returncode}): {command[0]}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dataset-zip', type=Path)
    ap.add_argument('--dataset-dir', type=Path)
    ap.add_argument('--job-dir', type=Path, required=True)
    ap.add_argument('--runtime-dir', type=Path, required=True)
    ap.add_argument('--epochs', type=int, default=58)
    ap.add_argument('--batch-size', type=int, default=2)
    ap.add_argument('--workers', type=int, default=2)
    args = ap.parse_args()
    job = args.job_dir.resolve(); job.mkdir(parents=True, exist_ok=True)
    runtime = args.runtime_dir.resolve(); runtime.mkdir(parents=True, exist_ok=True)
    status = job / 'status.json'; log = job / 'training.log'
    try:
        write_status(status, status='preparing', progress=2, stage='Validasi dataset dan split independen')
        if bool(args.dataset_zip) == bool(args.dataset_dir):
            raise RuntimeError('Pilih tepat satu sumber dataset: --dataset-zip atau --dataset-dir.')
        if args.dataset_dir:
            dataset = args.dataset_dir.resolve(strict=True)
            if not dataset.is_dir(): raise RuntimeError('Folder dataset tidak ditemukan.')
        else:
            if not args.dataset_zip.is_file(): raise RuntimeError('Arsip dataset tidak ditemukan.')
            dataset = job / 'dataset'; dataset.mkdir(exist_ok=True)
            with zipfile.ZipFile(args.dataset_zip) as archive:
                for item in archive.infolist():
                    normalized = item.filename.replace('\\', '/')
                    target = (dataset / normalized).resolve()
                    if not target.is_relative_to(dataset.resolve()): raise RuntimeError('Path traversal pada arsip dataset.')
                    mode = (item.external_attr >> 16) & 0o170000
                    if mode == 0o120000: raise RuntimeError('Symlink pada arsip dataset tidak diizinkan.')
                archive.extractall(dataset)
        manifest = json.loads((dataset / 'manifest.json').read_text(encoding='utf-8'))
        if not manifest.get('training_ready'):
            raise RuntimeError(manifest.get('training_block_reason') or 'Dataset belum lolos split independen.')
        external_yolo = manifest.get('dataset_kind') == 'external_yolo'
        if external_yolo:
            if manifest.get('split_protocol') != 'operator_attested_source_grouped_train_val_test' or not manifest.get('source_grouping_confirmed'):
                raise RuntimeError('Dataset eksternal harus memiliki split sumber-video yang dikonfirmasi operator.')
            if int(manifest.get('source_video_groups') or 0) < 3:
                raise RuntimeError('Dataset eksternal memerlukan minimal tiga grup sumber independen yang dikonfirmasi operator.')
        elif int(manifest.get('source_video_groups') or 0) < 3:
            raise RuntimeError('RT-DETRv4 training memerlukan minimal tiga video sumber independen.')
        classes = list(manifest.get('class_names') or [])
        if not classes: raise RuntimeError('Dataset tidak memiliki kelas anotasi.')
        source_yaml = dataset / 'data.yaml'
        if not source_yaml.is_file(): raise RuntimeError('data.yaml tidak ditemukan pada dataset.')
        # Never modify the uploaded source dataset. The trainer receives a job-local
        # YAML with an absolute root path, preserving the original archive/extraction.
        yaml_text = source_yaml.read_text(encoding='utf-8')
        import re
        data_root = Path(str(manifest.get('training_data_root') or dataset)).expanduser().resolve()
        if re.search(r'^\s*path\s*:', yaml_text, flags=re.MULTILINE):
            yaml_text = re.sub(r'^\s*path\s*:.*$', f'path: "{data_root.as_posix()}"', yaml_text, count=1, flags=re.MULTILINE)
        else:
            yaml_text = f'path: "{data_root.as_posix()}"\n' + yaml_text
        data_yaml = job / 'data.yaml'
        data_yaml.write_text(yaml_text, encoding='utf-8')
        py = runtime / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        if not py.is_file():
            base_python = [sys.executable]
            if sys.version_info[:2] not in {(3, 11), (3, 12)}:
                base_python = []
                if os.name == 'nt':
                    for minor in ('3.12', '3.11'):
                        candidate = ['py', f'-{minor}']
                        probe = subprocess.run(candidate + ['-c', 'import sys; print(sys.executable)'],
                                               capture_output=True, text=True, timeout=12)
                        if probe.returncode == 0 and probe.stdout.strip():
                            base_python = candidate
                            break
                else:
                    for executable in ('python3.12', 'python3.11'):
                        found = shutil.which(executable)
                        if found:
                            base_python = [found]
                            break
                if not base_python:
                    raise RuntimeError('Fine-tuning RT-DETRv4-S memerlukan Python 3.11 atau 3.12 untuk wheel PyTorch CUDA yang kompatibel. Backend Python tidak disentuh; pasang Python 3.12 x64 lalu ulangi.')
            write_status(status, status='installing', progress=5, stage='Membuat runtime Python 3.11/3.12 terisolasi')
            run(base_python + ['-m', 'venv', runtime], log)
        write_status(status, status='installing', progress=10, stage='Memasang PyTorch CUDA dan LibreYOLO publik')
        run([py, '-m', 'pip', 'install', '--upgrade', 'pip', 'setuptools', 'wheel'], log)
        run([py, '-m', 'pip', 'install', 'torch==2.5.1+cu121', 'torchvision==0.20.1+cu121',
             '--index-url', 'https://download.pytorch.org/whl/cu121'], log)
        probe = subprocess.run([str(py), '-c', 'import torch; assert torch.cuda.is_available(); print(torch.cuda.get_device_name(0))'],
                               capture_output=True, text=True, timeout=30)
        if probe.returncode:
            raise RuntimeError('Training RT-DETRv4 memerlukan GPU NVIDIA CUDA pada runtime training. ' + (probe.stderr or probe.stdout)[-500:])
        run([py, '-m', 'pip', 'install', 'libreyolo==1.6.0', 'onnx', 'onnxruntime'], log)
        write_status(status, status='validating', progress=24, stage='Self-test framework, checkpoint RT-DETRv4-S dan dataset',
                     gpu=probe.stdout.strip()[:200], framework='LibreYOLO', model='LibreRTDETRv4s.pt')
        code = r'''import json, sys, traceback
from pathlib import Path
from libreyolo import LibreYOLO
job=Path(sys.argv[1]); data=Path(sys.argv[2]); epochs=int(sys.argv[3]); batch=int(sys.argv[4]); workers=int(sys.argv[5])
status=job/'status.json'
def update(**kw):
 d={}
 try:d=json.loads(status.read_text(encoding='utf-8'))
 except Exception:pass
 d.update(kw); tmp=status.with_suffix('.tmp'); tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8'); tmp.replace(status)
try:
 model=LibreYOLO('LibreRTDETRv4s.pt')
 update(status='training',progress=32,stage='Fine-tuning RT-DETRv4-S · train/validation dipisah per video sumber')
 train_result=model.train(data=str(data),epochs=epochs,batch=batch,workers=workers,imgsz=640,device=0,amp=True,project=str(job/'runs'),name='rtdetrv4s',exist_ok=True)
 candidates=sorted((job/'runs').rglob('best.pt'),key=lambda p:p.stat().st_mtime,reverse=True)
 if not candidates: raise RuntimeError('Trainer selesai tetapi best.pt tidak ditemukan.')
 best=candidates[0]
 model=LibreYOLO(str(best))
 update(status='evaluating',progress=88,stage='Evaluasi final pada test split yang tidak digunakan saat training',checkpoint=str(best),train_result=str(train_result)[:1000])
 test_result=model.val(data=str(data),split='test',imgsz=640,batch=1,workers=0,device=0)
 metrics={}
 if isinstance(test_result,dict): metrics=test_result
 elif hasattr(test_result,'results_dict'): metrics=dict(test_result.results_dict)
 else: metrics={'summary':str(test_result)[:2000]}
 onnx_export={'status':'not_attempted'}
 try:
  exported=model.export(format='onnx',imgsz=640,dynamic=False)
  candidates_onnx=sorted((job/'runs').rglob('*.onnx'),key=lambda p:p.stat().st_mtime,reverse=True)
  if isinstance(exported,(str,Path)) and Path(exported).is_file(): candidates_onnx=[Path(exported)]+candidates_onnx
  if not candidates_onnx: raise RuntimeError('Trainer tidak menghasilkan file ONNX.')
  onnx_path=candidates_onnx[0]
  import onnxruntime as ort
  session=ort.InferenceSession(str(onnx_path),providers=['CPUExecutionProvider'])
  output_names=[x.name for x in session.get_outputs()]
  contract_ok={'pred_logits','pred_boxes'}.issubset(set(output_names))
  onnx_export={'status':'validated' if contract_ok else 'exported_contract_mismatch','path':str(onnx_path),
               'sha256':__import__('hashlib').sha256(onnx_path.read_bytes()).hexdigest(),
               'outputs':output_names,'production_decoder_compatible':contract_ok}
 except Exception as export_exc:
  onnx_export={'status':'failed','error':type(export_exc).__name__+': '+str(export_exc)[:600]}
 update(status='completed',progress=100,stage='Kandidat RT-DETRv4-S selesai; menunggu quality gate independen',checkpoint=str(best),
        metrics=metrics,onnx_export=onnx_export,production_promotion='held_for_independent_drone_evaluation',
        note='Checkpoint tidak diaktifkan otomatis. Kandidat harus lolos evaluasi drone independen, regression gate, dan decoder ONNX production sebelum promosi.')
except Exception as exc:
 update(status='failed',progress=100,stage='Training RT-DETRv4-S gagal',error=type(exc).__name__+': '+str(exc)[:1200])
 raise
'''
        runner = job / 'run_training.py'; runner.write_text(code, encoding='utf-8')
        write_status(status, status='training', progress=28, stage='Memulai trainer RT-DETRv4-S', gpu=probe.stdout.strip()[:200],
                     framework='LibreYOLO', dataset_version=manifest.get('version_id'))
        run([py, runner, job, data_yaml, max(5, min(300, args.epochs)), max(1, min(8, args.batch_size)), max(0, min(8, args.workers))], log)
    except Exception as exc:
        write_status(status, status='failed', progress=100, stage='Persiapan/training RT-DETRv4-S gagal', error=f'{type(exc).__name__}: {str(exc)[:1200]}')
        raise

if __name__ == '__main__': main()
