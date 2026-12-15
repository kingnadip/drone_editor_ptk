#!/usr/bin/env python3
"""Opt-in ONNX Runtime provider microbenchmark.

This benchmark uses synthetic zero tensors inferred from the ONNX input contract.
It measures provider startup and inference latency only; it does NOT validate
preprocessing, detector accuracy, class mapping, or operational video throughput.
It never installs packages, downloads model weights, or changes DVP runtime defaults.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path


def _shape_for(value, input_size: int):
    dims = list(value.shape or [])
    if not dims:
        raise ValueError(f"Input {value.name!r} tidak mempunyai shape yang dapat ditafsirkan.")
    result=[]
    for index, dim in enumerate(dims):
        if isinstance(dim, int) and dim > 0:
            result.append(dim)
        elif index == 0:
            result.append(1)
        elif index == 1 and len(dims) >= 4:
            result.append(3)
        elif index >= len(dims)-2:
            result.append(input_size)
        else:
            result.append(1)
    return result


def _numpy_dtype(type_name: str):
    import numpy as np
    mapping={"tensor(float)":np.float32,"tensor(float16)":np.float16,"tensor(double)":np.float64,
             "tensor(int64)":np.int64,"tensor(int32)":np.int32,"tensor(uint8)":np.uint8,
             "tensor(int8)":np.int8,"tensor(bool)":np.bool_}
    if type_name not in mapping:
        raise ValueError(f"Tipe input ONNX tidak didukung benchmark sintetis: {type_name}")
    return mapping[type_name]


def _feeds(session, input_size: int):
    import numpy as np
    feeds={}
    for item in session.get_inputs():
        shape=_shape_for(item,input_size)
        feeds[item.name]=np.zeros(shape,dtype=_numpy_dtype(item.type))
    return feeds


def benchmark(model: Path, providers: list[str], warmup: int, runs: int, threads: int, input_size: int):
    import onnxruntime as ort
    report={"schema":"dvp.onnx-runtime-benchmark.v1","model":str(model.resolve()),
            "model_size_bytes":model.stat().st_size,"onnxruntime_version":str(ort.__version__),
            "available_providers":list(ort.get_available_providers()),"warmup_runs":warmup,
            "measured_runs":runs,"cpu_threads":threads,"input_size_fallback":input_size,
            "measurement_scope":"synthetic_zero_tensor_latency_only_not_accuracy_or_video_throughput",
            "results":[]}
    available=set(report["available_providers"])
    for provider in providers:
        row={"provider":provider,"available":provider in available,"status":"skipped"}
        if provider not in available:
            row["reason"]="provider_not_installed"
            report["results"].append(row);continue
        try:
            options=ort.SessionOptions()
            options.intra_op_num_threads=max(1,min(32,int(threads)))
            options.inter_op_num_threads=1
            options.execution_mode=ort.ExecutionMode.ORT_SEQUENTIAL
            options.graph_optimization_level=ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            options.add_session_config_entry("session.intra_op.allow_spinning","0")
            started=time.perf_counter()
            session=ort.InferenceSession(str(model),sess_options=options,providers=[provider])
            startup=time.perf_counter()-started
            actual=list(session.get_providers())
            if provider not in actual:
                raise RuntimeError(f"Provider {provider} tidak aktif; session providers={actual}")
            feeds=_feeds(session,input_size)
            for _ in range(max(0,warmup)):
                session.run(None,feeds)
            samples=[]
            for _ in range(max(1,runs)):
                tick=time.perf_counter(); outputs=session.run(None,feeds); samples.append(time.perf_counter()-tick)
            ordered=sorted(samples)
            p95=ordered[min(len(ordered)-1,max(0,int((len(ordered)-1)*.95+0.999)))]
            row.update({"status":"passed","active_providers":actual,"startup_seconds":round(startup,4),
                        "latency_mean_ms":round(statistics.mean(samples)*1000,3),
                        "latency_median_ms":round(statistics.median(samples)*1000,3),
                        "latency_p95_ms":round(p95*1000,3),"latency_min_ms":round(min(samples)*1000,3),
                        "inferences_per_second":round(1/max(1e-9,statistics.mean(samples)),3),
                        "inputs":[{"name":x.name,"shape":list(feeds[x.name].shape),"dtype":str(feeds[x.name].dtype)} for x in session.get_inputs()],
                        "output_count":len(outputs),"output_shapes":[list(x.shape) for x in outputs]})
        except Exception as exc:
            row.update({"status":"failed","error_type":type(exc).__name__,"error":str(exc)[:500]})
        report["results"].append(row)
    return report


def main(argv=None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model",required=True,type=Path,help="Path to an already-approved local .onnx model")
    parser.add_argument("--providers",default="CPUExecutionProvider,CUDAExecutionProvider,DmlExecutionProvider,OpenVINOExecutionProvider",
                        help="Comma-separated ONNX Runtime provider names")
    parser.add_argument("--warmup",type=int,default=2)
    parser.add_argument("--runs",type=int,default=10)
    parser.add_argument("--threads",type=int,default=2)
    parser.add_argument("--input-size",type=int,default=640)
    parser.add_argument("--output",type=Path,default=None)
    args=parser.parse_args(argv)
    model=args.model.expanduser().resolve()
    if not model.is_file():
        print(json.dumps({"status":"error","error":"model_not_found","path":str(model)},indent=2));return 2
    if model.suffix.lower()!=".onnx":
        print(json.dumps({"status":"error","error":"onnx_file_required","path":str(model)},indent=2));return 2
    try:
        result=benchmark(model,[x.strip() for x in args.providers.split(",") if x.strip()],
                         max(0,args.warmup),max(1,args.runs),max(1,args.threads),max(32,args.input_size))
    except Exception as exc:
        print(json.dumps({"status":"error","error_type":type(exc).__name__,"error":str(exc)[:500]},indent=2));return 3
    text=json.dumps(result,indent=2,ensure_ascii=False)
    if args.output:
        args.output.expanduser().resolve().write_text(text+"\n",encoding="utf-8")
    print(text)
    return 0 if any(x.get("status")=="passed" for x in result["results"]) else 4

if __name__=="__main__":
    raise SystemExit(main())
