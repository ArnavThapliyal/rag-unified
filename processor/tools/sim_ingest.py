"""
Dummy ingest under a smaller Mac's limits: a stratified sample of the reference batch is ingested for real into a
temporary table with that Mac's profile, its memory is watched against that Mac's budget, and the measured parse
and embedding time is scaled to that Mac and to the full batch.

    cd processor && uv run python -m tools.sim_ingest --as m2-16gb             # 1/5 of the batch, q4, 1 worker
    uv run python -m tools.sim_ingest --as m2-16gb --quant 8bit --fraction 0.1

What is real and what is estimated:
  real       the sample is parsed, OCRed, chunked, embedded and written exactly as in an ingest, with the profile's
             settings: EMBED_BACKEND=mlx, EMBED_QUANT, NUM_WORKERS, PDF_WINDOW_PAGES=20, WORKER_RECYCLE_MB, and
             MLX capped at that Mac's GPU limit (2/3 of its RAM). The whole process tree's memory is sampled every
             0.5 s against that Mac's budget (RAM minus what macOS and a browser need); the run is stopped if it
             would not fit in that Mac's RAM at all.
  estimated  speed. This Mac's cores are faster, so parse time is scaled by the CPU single-core ratio and
             embedding time by the GPU throughput ratio (tools/machine_check.py CHIPS, public approximations).
             A fanless MacBook Air also slows down when hot over a long run, which no ratio captures.
Nothing outside the temporary folder is written except the triage CSV and audit_runs/perf/sim_ingest_*.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List

from tools import machine_check as mc

PROCESSOR = mc.PROCESSOR
REFERENCE_TRIAGE = PROCESSOR / "data" / "triage" / "ff7ebd04983e.csv"  # the reference run's triage of the batch
FIN = re.compile(r"Finished converting document (\S+) in ([\d.]+) sec")


def sample(fraction: float, seed: int) -> List[Dict[str, str]]:
    """The same share of every size class (at least one file each), offer documents and unreadable files left out."""
    rows = [r for r in csv.DictReader(REFERENCE_TRIAGE.open())
            if r["offer_document"] != "True" and not r["error"] and Path(r["path"]).exists()]
    by_class: Dict[str, List[Dict[str, str]]] = {}
    for r in rows:
        by_class.setdefault(r["size_class"], []).append(r)
    rng = random.Random(seed)
    picked = []
    for cls in sorted(by_class):
        group = sorted(by_class[cls], key=lambda r: r["path"])
        picked += rng.sample(group, max(1, round(len(group) * fraction)))
    return picked


def tree_footprint_mb(pid: int) -> int:
    import psutil

    from pipeline import memwatch

    try:
        procs = [psutil.Process(pid)] + psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return 0
    return sum(memwatch.footprint_mb(p.pid) or 0 for p in procs)


def child(root: str, out: str) -> None:
    from config.logsetup import setup_logging
    from pipeline.indexer import Indexer
    from pipeline.pipeline import PipelineRunner

    run_id = "sim" + os.urandom(4).hex()
    setup_logging(run_id)
    summary = PipelineRunner(indexer=Indexer(run_id=run_id)).run(Path(root))
    Path(out).write_text(json.dumps(summary, default=str))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--as", dest="as_machine", default="m2-16gb", choices=sorted(mc.MACHINES))
    ap.add_argument("--fraction", type=float, default=0.2)
    ap.add_argument("--quant", default=None, help="8bit or 4bit (default: the largest that fits, from machine_check)")
    ap.add_argument("--workers", type=int, default=None, help="default: what the memory budget allows")
    ap.add_argument("--seed", type=int, default=5)
    ap.add_argument("--child", nargs=2, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.child:
        return child(*args.child)

    me = mc.machine()
    chip, ram, gpu_cores, _ = mc.MACHINES[args.as_machine]
    cpu_scale = mc.CHIPS[mc.chip_key(me["chip"])][0] / mc.CHIPS[chip][0]
    gpu_scale = mc.gpu_tflops(me["chip"], me["gpu_cores"]) / mc.gpu_tflops(chip, gpu_cores)
    variant = {"8bit": "q8", "4bit": "q4", "none": "fp16"}.get(args.quant or "", None) or \
        next((v for v in mc.QUALITY_ORDER if mc.fits(v, ram)), None)
    if not variant:
        sys.exit(f"no embedding variant fits {ram} GB")
    need = mc.VARIANTS[variant]["weights_gb"] + mc.VARIANTS[variant]["extra_gb"]
    workers = args.workers or max(1, min(4, int((mc.budget_gb(ram) - need) // mc.WORKER_PEAK_GB[20])))
    budget_mb = int(mc.budget_gb(ram) * 1024)
    hard_mb = int((ram - 2) * 1024)  # past this the target Mac would be deep in swap: stop the run

    files = sample(args.fraction, args.seed)
    work = Path(tempfile.mkdtemp(prefix="sim_ingest_", dir=PROCESSOR / "data" / "scratch"))
    root = work / "files"
    root.mkdir()
    for r in files:
        shutil.copy2(r["path"], root / Path(r["path"]).name)  # copies: file discovery skips symlinks
    pages = sum(int(r["pages"] or 0) for r in files if r["kind"] == "pdf")
    ocr = sum(int(r["low_text_pages"] or 0) for r in files if r["kind"] == "pdf")
    print(f"emulating {args.as_machine}: {chip}, {ram} GB, {gpu_cores} GPU cores "
          f"(CPU work x{cpu_scale:.2f}, GPU work x{gpu_scale:.2f}); on {me['chip']} {me['ram_gb']} GB")
    print(f"sample: {len(files)} of the batch's files ({args.fraction:.0%} of each size class), {pages} PDF pages, "
          f"{ocr} low-text pages")
    print(f"profile: EMBED_BACKEND=mlx EMBED_QUANT={mc.VARIANTS[variant]['quant']} NUM_WORKERS={workers} "
          f"PDF_WINDOW_PAGES=20 WORKER_RECYCLE_MB=3500, MLX capped at {int(ram * mc.GPU_LIMIT_FRACTION * 1024)} MB; "
          f"memory budget {budget_mb} MB, stop above {hard_mb} MB", flush=True)

    env = {**os.environ, "EMBED_BACKEND": "mlx", "EMBED_QUANT": mc.VARIANTS[variant]["quant"],
           "EMBED_MLX_MEMORY_LIMIT_MB": str(int(ram * mc.GPU_LIMIT_FRACTION * 1024)),
           "NUM_WORKERS": str(workers), "PDF_WINDOW_PAGES": "20", "WORKER_RECYCLE_MB": "3500",
           "MEMORY_PAUSE_FREE_PCT": "0",  # this Mac's free memory is not the target's; the watcher below is
           "LANCEDB_PATH": str(work / "lancedb"), "LOG_DIR": str(work / "logs"), "SCRATCH_DIR": str(work / "scratch")}
    out = work / "summary.json"
    started = time.time()
    proc = subprocess.Popen([sys.executable, "-m", "tools.sim_ingest", "--child", str(root), str(out)],
                            cwd=PROCESSOR, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    timeline: List[tuple] = []
    over = {"seconds": 0.0, "stopped": False}

    def watch() -> None:
        while proc.poll() is None:
            mb = tree_footprint_mb(proc.pid)
            timeline.append((round(time.time() - started, 1), mb))
            if mb > budget_mb:
                over["seconds"] += 0.5
            if mb > hard_mb:
                over["stopped"] = True
                proc.kill()
            time.sleep(0.5)

    threading.Thread(target=watch, daemon=True).start()
    last_print = 0.0
    while proc.poll() is None:
        time.sleep(5)
        if time.time() - last_print >= 60 and timeline:
            last_print = time.time()
            print(f"  {timeline[-1][0] / 60:5.1f} min: pipeline memory {timeline[-1][1]} MB "
                  f"(peak {max(m for _, m in timeline)} MB)", flush=True)
    wall = time.time() - started
    err = proc.stderr.read() if proc.stderr else ""
    if over["stopped"]:
        sys.exit(f"stopped: the pipeline needed more than {hard_mb} MB, so it does not fit a {ram} GB Mac")
    if proc.returncode != 0 or not out.exists():
        sys.exit(f"the ingest failed: {err.strip().splitlines()[-3:]}")
    summary = json.loads(out.read_text())
    emb = summary["memory"]["leak_checks"]["embedder"]
    encode_s = float(emb.get("encode_seconds") or 0)
    log = (work / "logs" / "pipeline.log").read_text(errors="replace")
    docling_s = sum(float(m.group(2)) for m in FIN.finditer(log))
    peak = max((mb for _, mb in timeline), default=0)

    # Tokens embedded, for scaling to the full batch.
    from tokenizers import Tokenizer

    import lancedb
    from pipeline.model_locator import resolve

    texts = lancedb.connect(str(work / "lancedb")).open_table("documents").to_arrow().column("text").to_pylist()
    tokenizer = Tokenizer.from_file(str(resolve().source) + "/tokenizer.json")
    tokens = sum(len(e.ids) for e in tokenizer.encode_batch(texts))

    # This run's own overlap of parsing and embedding, then the same run on the target Mac, then the full batch.
    core_here = max(docling_s / workers, encode_s)
    overlap = wall / core_here if core_here else 1.0
    ocr_weight = 5.0  # an OCR page costs about 5 text pages (tools/machine_check.py: 2.4-2.5 s vs 0.47-0.48 s)
    sample_units = (pages - ocr) + ocr_weight * ocr
    ref_units = (mc.REFERENCE["pdf_pages"] - mc.REFERENCE["ocr_pages"]) + ocr_weight * mc.REFERENCE["ocr_pages"]
    parse_full = docling_s * cpu_scale * ref_units / max(1, sample_units)
    embed_full = encode_s * gpu_scale * mc.REFERENCE["tokens"] / max(1, tokens)
    target_sample = max(docling_s * cpu_scale / workers, encode_s * gpu_scale) * overlap
    target_full = max(parse_full / workers, embed_full) * overlap
    result = {
        "run_at": datetime.now().isoformat(timespec="seconds"), "machine": me, "as": args.as_machine,
        "cpu_scale": round(cpu_scale, 2), "gpu_scale": round(gpu_scale, 2), "variant": variant, "workers": workers,
        "files": len(files), "pdf_pages": pages, "ocr_pages": ocr, "chunks": summary["chunks_written"],
        "tokens": tokens, "files_indexed": summary["files_indexed"], "files_failed": summary["files_failed"],
        "wall_s_here": round(wall), "parse_docling_s": round(docling_s), "embed_s": round(encode_s),
        "overlap": round(overlap, 2), "peak_mb": peak, "budget_mb": budget_mb,
        "seconds_over_budget": over["seconds"], "embedder": emb, "worker_peak_mb": summary["memory"]["worker_peak_mb"],
        "recycles": len(summary["memory"]["leak_checks"].get("recycles", [])),
        "estimate_sample_minutes": round(target_sample / 60, 1), "estimate_full_minutes": round(target_full / 60, 1),
        "estimate_full_parse_minutes": round(parse_full / workers / 60, 1),
        "estimate_full_embed_minutes": round(embed_full / 60, 1),
    }
    mc.OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = mc.OUT_DIR / f"sim_ingest_{args.as_machine}_{date.today():%Y%m%d}.json"
    path.write_text(json.dumps(result, indent=1))
    with (mc.OUT_DIR / f"sim_ingest_{args.as_machine}_{date.today():%Y%m%d}_memory.csv").open("w") as f:
        f.write("seconds,pipeline_mb\n" + "".join(f"{s},{mb}\n" for s, mb in timeline))
    print(f"\nindexed {summary['files_indexed']} files ({summary['files_failed']} failed), "
          f"{summary['chunks_written']} chunks, {tokens:,} tokens, in {wall / 60:.1f} min on this Mac")
    print(f"  parse (docling) {docling_s / 60:.1f} CPU-min, embedding {encode_s / 60:.1f} min, overlap {overlap:.2f}")
    print(f"  memory: peak {peak} MB of a {budget_mb} MB budget ({over['seconds']:.0f} s over), "
          f"worker peak {summary['memory']['worker_peak_mb']} MB, embedder peak {emb.get('peak_mb')} MB")
    print(f"estimate on {args.as_machine}: this sample {target_sample / 60:.0f} min; the full batch "
          f"{target_full / 60:.0f} min (parse {parse_full / workers / 60:.0f} min, embedding {embed_full / 60:.0f} min)")
    print(f"saved {path.relative_to(mc.REPO)}")
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
