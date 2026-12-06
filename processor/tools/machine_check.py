"""
Standard machine check: how fast this Mac parses and embeds, which embedding model variants fit in its memory, and
how long a full ingest of the reference batch would take. The same fixed pages and texts every time, so results
are comparable across machines and over time.

    cd processor && uv run python -m tools.machine_check                 # measure this machine
    uv run python -m tools.machine_check --as m2-16gb                    # estimate another Mac from this one
    uv run python -m tools.machine_check --variants q8,q4 --quick        # fewer variants, fewer pages

What it runs, each in a fresh process (so one model at a time, and memory is measured per step):
  parse   3 text pages + 3 scanned pages (tools/bench_docs.py) through the real Parser: seconds per text page and
          per OCR page, OCR word recall, the parse process's peak memory.
  embed   for each variant (mlx fp16 / q8 / q4, and torch fp16 on machines with 32 GB or more): load time,
          tokens per second on 30 standard texts with the corpus's chunk-length spread, peak memory. A variant whose weights cannot fit in
          this machine's memory budget is skipped without loading.
Then a prediction for the reference batch (REFERENCE below: the 2026-12-05 ingest of 329 files) with the
largest variant that fits and the number of parse workers memory allows.

--as <machine> estimates a different Mac from these measurements: its RAM decides what fits (and caps MLX memory
like that Mac's GPU limit), and times are scaled by approximate CPU single-core and GPU throughput ratios
(CHIPS below). Those ratios are public approximations, so --as is an estimate; run the check on the real
machine for a measurement. Results: audit_runs/perf/machine_check_<chip>_<date>.json.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

PROCESSOR = Path(__file__).resolve().parents[1]
REPO = PROCESSOR.parent
OUT_DIR = REPO / "audit_runs" / "perf"

# The reference workload: the 2026-12-05 re-ingest of collector batch 20261124-182029 (plan 04), measured with
# the triage CSV and the Qwen3 tokenizer over the finished lancedb_v3 table.
REFERENCE = {"name": "batch 20261124-182029 (2026-12-05)", "files": 329, "pdf_pages": 2114, "ocr_pages": 264,
             "chunks": 6654, "tokens": 1_908_996,
             # what that run took on the M4 Pro (4 workers, torch fp16 batch 8): used to calibrate the overlap
             "actual_seconds": 6915, "actual_workers": 4}

# Weights in memory (GB) for Qwen3-Embedding-8B (7.57 B parameters) and the extra the process needs on top
# (activations, tokenizer, Python, MLX's capped cache): fp16 2 bytes/param; MLX q8 / q4 with group size 64 add
# scales and biases. Measured 2026-12-06 with the cache capped at 1 GB: q8 9.3-10.6 GB, q4 5.7-7.2 GB.
MODEL_PARAMS_B = 7.57
VARIANTS = {
    "torch-fp16": {"backend": "torch", "quant": "none", "weights_gb": MODEL_PARAMS_B * 2.0, "extra_gb": 8.0},
    "fp16": {"backend": "mlx", "quant": "none", "weights_gb": MODEL_PARAMS_B * 2.0, "extra_gb": 2.5},
    "q8": {"backend": "mlx", "quant": "8bit", "weights_gb": MODEL_PARAMS_B * 1.0625, "extra_gb": 2.5},
    "q4": {"backend": "mlx", "quant": "4bit", "weights_gb": MODEL_PARAMS_B * 0.5625, "extra_gb": 2.5},
}
QUALITY_ORDER = ["fp16", "q8", "q4"]  # preferred first; torch-fp16 is measured only for comparison

# Approximate public figures: Geekbench 6 single-core, GPU clock (GHz; Apple GPU cores do 128 FP32 FMA/clock),
# memory bandwidth (GB/s). Used only by --as; the check itself measures.
CHIPS = {
    "M1": (2350, 1.278, 68), "M1 Pro": (2400, 1.296, 200), "M1 Max": (2400, 1.296, 400),
    "M2": (2650, 1.398, 100), "M2 Pro": (2700, 1.398, 200), "M2 Max": (2750, 1.398, 400),
    "M3": (3050, 1.38, 100), "M3 Pro": (3100, 1.38, 150), "M3 Max": (3150, 1.38, 400),
    "M4": (3750, 1.47, 120), "M4 Pro": (3900, 1.578, 273), "M4 Max": (3950, 1.578, 546),
}
MACHINES = {  # --as presets: chip, RAM GB, GPU cores, performance cores
    "m2-16gb": ("M2", 16, 8, 4), "m2-24gb": ("M2", 24, 10, 4), "m1-16gb": ("M1", 16, 8, 4),
    "m3-16gb": ("M3", 16, 10, 4), "m4-16gb": ("M4", 16, 10, 4), "m4-pro-24gb": ("M4 Pro", 24, 16, 8),
}
# Memory macOS, the desktop and a browser need on top of the pipeline, and what one parse worker can reach on a
# large PDF: 6.2 GB in the 2026-12-05 run (40-page windows), 6.0 GB in the 1/5 dummy run with 20-page windows
# (tools/sim_ingest.py, 2026-12-06). Smaller windows lower the typical worker, not its peak on the heaviest PDFs.
OS_RESERVE_GB = {16: 5.0, 24: 6.0}
WORKER_PEAK_GB = {40: 6.2, 20: 6.0}
MAIN_GB = 0.5
GPU_LIMIT_FRACTION = 0.67  # macOS lets the GPU wire about 2/3 of RAM on 16-24 GB Macs


# ---- this machine ------------------------------------------------------------------------------------------------

def _sysctl(name: str) -> str:
    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def machine() -> Dict[str, Any]:
    chip = _sysctl("machdep.cpu.brand_string").replace("Apple ", "") or platform.processor()
    gpu_cores = None
    try:
        out = subprocess.run(["system_profiler", "SPDisplaysDataType", "-json"], capture_output=True, text=True,
                             timeout=30).stdout
        gpu_cores = int(json.loads(out)["SPDisplaysDataType"][0].get("sppci_cores", 0)) or None
    except Exception:
        pass
    return {"chip": chip, "ram_gb": round(int(_sysctl("hw.memsize") or 0) / 2**30),
            "gpu_cores": gpu_cores, "p_cores": int(_sysctl("hw.perflevel0.physicalcpu") or 0) or None,
            "e_cores": int(_sysctl("hw.perflevel1.physicalcpu") or 0) or None, "macos": platform.mac_ver()[0]}


def chip_key(chip: str) -> Optional[str]:
    m = re.search(r"M\d( Pro| Max| Ultra)?", chip or "")
    return m.group(0).replace(" Ultra", " Max") if m else None


def gpu_tflops(chip: str, cores: Optional[int]) -> Optional[float]:
    key = chip_key(chip)
    if not key or key not in CHIPS or not cores:
        return None
    return cores * 128 * 2 * CHIPS[key][1] / 1000


# ---- child processes: one measurement each -----------------------------------------------------------------------

def _footprint_peak(proc: subprocess.Popen, peak: Dict[str, int]) -> None:
    from pipeline import memwatch

    while proc.poll() is None:
        mb = memwatch.footprint_mb(proc.pid) or 0
        peak["mb"] = max(peak.get("mb", 0), mb)
        time.sleep(0.25)


def run_child(args: List[str], env: Dict[str, str], timeout: int = 3600) -> Dict[str, Any]:
    out = Path(tempfile.mkstemp(suffix=".json")[1])
    proc = subprocess.Popen([sys.executable, "-m", "tools.machine_check", "--child", *args, str(out)],
                            cwd=PROCESSOR, env={**os.environ, **env}, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True)
    peak: Dict[str, int] = {}
    watcher = threading.Thread(target=_footprint_peak, args=(proc, peak), daemon=True)
    watcher.start()
    try:
        _, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return {"error": "timed out"}
    watcher.join(1)
    try:
        result = json.loads(out.read_text() or "{}")
    except Exception:
        result = {}
    finally:
        out.unlink(missing_ok=True)
    if proc.returncode != 0 or not result:
        tail = (err or "").strip().splitlines()[-3:]
        return {"error": " | ".join(tail) or f"exit {proc.returncode}"}
    result["peak_mb"] = peak.get("mb")
    return result


def child_parse(n_pages: int, out: str) -> None:
    from tools.bench_docs import bench_pages, page_spec, scanned_pdf, text_pdf
    from pipeline.chunker import chunk_document, token_counter
    from pipeline.cleaner import clean_blocks
    from pipeline.parser import Parser

    work = Path(tempfile.mkdtemp(prefix="machine_check_"))
    parser, size_fn = Parser(), token_counter()
    rows: Dict[str, List[Dict[str, float]]] = {"text": [], "scanned": []}
    for i in range(n_pages + 1):  # page 0 warms the models up and is not counted
        spec = page_spec(i)
        text = text_pdf(spec, work / f"t{i}.pdf")
        scan = scanned_pdf(text, work / f"s{i}.pdf")
        for kind, path in (("text", text), ("scanned", scan)):
            start = time.perf_counter()
            result = parser.parse(path)
            blocks, _ = clean_blocks(result.blocks, result.page_count)
            chunk_document(blocks, size_fn=size_fn)
            seconds = time.perf_counter() - start
            words = " ".join(b.content for b in blocks)
            if i:
                rows[kind].append({"seconds": seconds, "ocr_pages": result.ocr_pages,
                                   "word_recall": bench_pages.word_recall(spec, words)})
    med = lambda xs: sorted(xs)[len(xs) // 2]  # noqa: E731
    Path(out).write_text(json.dumps({
        "text_page_s": round(med([r["seconds"] for r in rows["text"]]), 3),
        "ocr_page_s": round(med([r["seconds"] for r in rows["scanned"]]), 3),
        "ocr_word_recall": round(min(r["word_recall"] for r in rows["scanned"]), 3),
        "pages": n_pages}))


# Token lengths of the standard embedding texts: the 30 quantiles of the reference corpus's chunk lengths
# (lancedb_v3, 6,654 chunks, mean 287 tokens). Real chunks vary this much, and the torch path pads each batch up
# to a power of two, so uniform test texts would flatter it.
BENCH_TOKEN_LENGTHS = [12, 29, 43, 57, 70, 84, 97, 113, 129, 147, 165, 185, 207, 231, 256, 284, 309, 338, 366, 388,
                       410, 426, 441, 453, 463, 471, 479, 487, 494, 506]


def bench_texts() -> List[str]:
    """30 deterministic texts cut from the standard pages to BENCH_TOKEN_LENGTHS tokens, in a fixed mixed order."""
    import random

    from tokenizers import Tokenizer

    from pipeline.model_locator import resolve
    from tools.bench_docs import page_spec

    words = []
    for i in range(1, 11):
        spec = page_spec(i)
        words += f"{spec.title} " .split() + [w for head, paras in spec.sections for w in (head + " " + " ".join(paras)).split()]
    tokenizer = Tokenizer.from_file(str(resolve().source) + "/tokenizer.json")
    texts, pos = [], 0
    for length in BENCH_TOKEN_LENGTHS:
        piece = words[pos:pos + length]  # more words than tokens are needed less often than not; trim below
        while len(tokenizer.encode(" ".join(piece)).ids) > length and len(piece) > 1:
            piece = piece[:-1]
        texts.append(" ".join(piece))
        pos = (pos + length) % max(1, len(words) - 600)
    random.Random(7).shuffle(texts)
    return texts


def child_embed(variant: str, out: str) -> None:
    v = VARIANTS[variant]
    os.environ["EMBED_BACKEND"], os.environ["EMBED_QUANT"] = v["backend"], v["quant"]
    from pipeline.embedder import Embedder

    start = time.perf_counter()
    embedder = Embedder()  # the configured setup: torch = MPS batch 8 with fixed shapes, as the reference run
    load = time.perf_counter() - start
    from pipeline import memwatch

    loaded_mb = memwatch.footprint_mb(os.getpid())  # after loading: what stays resident during an ingest
    texts = bench_texts()
    embedder.encode(texts[:2])  # warm-up
    from pipeline.chunker import token_counter

    tokens = sum(token_counter()(t) for t in texts)
    start = time.perf_counter()
    embedder.encode(texts)
    seconds = time.perf_counter() - start
    Path(out).write_text(json.dumps({"variant": variant, "load_s": round(load, 1), "loaded_mb": loaded_mb,
                                     "after_mb": memwatch.footprint_mb(os.getpid()), "texts": len(texts),
                                     "tokens": tokens, "seconds": round(seconds, 2),
                                     "tokens_per_s": round(tokens / seconds, 1),
                                     "s_per_chunk": round(seconds / len(texts), 3)}))


# ---- the check --------------------------------------------------------------------------------------------------

def budget_gb(ram_gb: int) -> float:
    reserve = OS_RESERVE_GB.get(ram_gb, max(6.0, ram_gb * 0.2))
    return ram_gb - reserve - MAIN_GB


def fits(variant: str, ram_gb: int) -> bool:
    v = VARIANTS[variant]
    need = v["weights_gb"] + v["extra_gb"]
    return need <= budget_gb(ram_gb) - 1.0 and (v["backend"] != "mlx" or need <= ram_gb * GPU_LIMIT_FRACTION)


def predict(parse: Dict[str, Any], embed: Dict[str, Any], variant: str, ram_gb: int,
            cpu_scale: float = 1.0, gpu_scale: float = 1.0, window: int = 20) -> Dict[str, Any]:
    v = VARIANTS[variant]
    spare = budget_gb(ram_gb) - (v["weights_gb"] + v["extra_gb"])
    workers = max(1, min(4, int(spare // WORKER_PEAK_GB[window])))
    text_pages = REFERENCE["pdf_pages"] - REFERENCE["ocr_pages"]
    parse_s = (text_pages * parse["text_page_s"] + REFERENCE["ocr_pages"] * parse["ocr_page_s"]) * cpu_scale
    embed_s = REFERENCE["tokens"] / embed["tokens_per_s"] * gpu_scale
    wall = max(parse_s / workers, embed_s) * OVERLAP + embed["load_s"] * gpu_scale
    return {"variant": variant, "workers": workers, "pdf_window_pages": window,
            "parse_cpu_minutes": round(parse_s / 60, 1), "embed_minutes": round(embed_s / 60, 1),
            "bottleneck": "embedding" if embed_s >= parse_s / workers else "parsing",
            "predicted_minutes": round(wall / 60, 1),
            "memory_gb": round(v["weights_gb"] + v["extra_gb"] + workers * WORKER_PEAK_GB[window] + MAIN_GB, 1),
            "budget_gb": round(budget_gb(ram_gb), 1)}


# Real ingests do not overlap parsing and embedding perfectly (queue waits, file boundaries, writes, OCR passes).
# Calibrated once against the reference run on the M4 Pro: see the docstring of calibrate().
OVERLAP = 1.08  # 2026-12-06, M4 Pro: torch fp16 batch 8 predicted 106.3 min, the run took 115.3 min


def calibrate(parse: Dict[str, Any], torch_embed: Dict[str, Any]) -> float:
    """OVERLAP that makes the prediction for the reference run's own setup (4 workers, torch fp16) equal its
    measured time. Printed so the constant can be updated; measured on the machine that did that run."""
    text_pages = REFERENCE["pdf_pages"] - REFERENCE["ocr_pages"]
    parse_s = text_pages * parse["text_page_s"] + REFERENCE["ocr_pages"] * parse["ocr_page_s"]
    embed_s = REFERENCE["tokens"] / torch_embed["tokens_per_s"]
    return (REFERENCE["actual_seconds"] - torch_embed["load_s"]) / max(parse_s / REFERENCE["actual_workers"], embed_s)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--as", dest="as_machine", choices=sorted(MACHINES), help="estimate this Mac instead")
    ap.add_argument("--variants", default="fp16,q8,q4", help="comma list of: " + ", ".join(VARIANTS))
    ap.add_argument("--quick", action="store_true", help="2 pages per parse type instead of 3")
    ap.add_argument("--child", nargs="+", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.child:
        kind, *rest = args.child
        return child_parse(int(rest[0]), rest[1]) if kind == "parse" else child_embed(rest[0], rest[1])

    me = machine()
    target = dict(me)
    cpu_scale = gpu_scale = 1.0
    if args.as_machine:
        chip, ram, gpu_cores, p_cores = MACHINES[args.as_machine]
        target = {"chip": chip, "ram_gb": ram, "gpu_cores": gpu_cores, "p_cores": p_cores, "preset": args.as_machine}
        mine, theirs = CHIPS.get(chip_key(me["chip"]) or ""), CHIPS[chip]
        if not mine or not gpu_tflops(me["chip"], me["gpu_cores"]):
            sys.exit(f"--as needs this chip in CHIPS and its GPU core count; got {me['chip']}, {me['gpu_cores']}")
        cpu_scale = mine[0] / theirs[0]
        gpu_scale = gpu_tflops(me["chip"], me["gpu_cores"]) / gpu_tflops(chip, gpu_cores)
    ram = target["ram_gb"]
    print(f"machine: {me['chip']}, {me['ram_gb']} GB, {me['gpu_cores']} GPU cores, "
          f"{me['p_cores']}P+{me['e_cores']}E CPU, macOS {me['macos']}")
    if args.as_machine:
        print(f"estimating: {target['chip']} {ram} GB, {target['gpu_cores']} GPU cores "
              f"(CPU work x{cpu_scale:.2f}, GPU work x{gpu_scale:.2f}; approximate public ratios)")

    print("parse: standard text and scanned pages ...", flush=True)
    parse = run_child(["parse", "2" if args.quick else "3"], {})
    if "error" in parse:
        sys.exit(f"parse step failed: {parse['error']}")
    print(f"  text page {parse['text_page_s']} s, OCR page {parse['ocr_page_s']} s "
          f"(OCR word recall {parse['ocr_word_recall']:.0%}), peak {parse['peak_mb']} MB")

    embeds: Dict[str, Dict[str, Any]] = {}
    wanted = [v.strip() for v in args.variants.split(",") if v.strip()]
    if me["ram_gb"] >= 32 and "torch-fp16" not in wanted:
        wanted.append("torch-fp16")  # comparison with the reference run's own setup
    for name in wanted:
        if name not in VARIANTS:
            sys.exit(f"unknown variant {name!r}")
        if not fits(name, me["ram_gb"]):
            embeds[name] = {"skipped": f"needs ~{VARIANTS[name]['weights_gb'] + VARIANTS[name]['extra_gb']:.0f} GB, "
                                       f"over this machine's budget"}
            print(f"embed {name}: skipped ({embeds[name]['skipped']})")
            continue
        env = {}
        if args.as_machine and VARIANTS[name]["backend"] == "mlx":
            env["EMBED_MLX_MEMORY_LIMIT_MB"] = str(int(ram * GPU_LIMIT_FRACTION * 1024))
        print(f"embed {name}: loading and timing 30 standard texts ...", flush=True)
        embeds[name] = run_child(["embed", name], env)
        e = embeds[name]
        print(f"  {e}" if "error" in e else
              f"  load {e['load_s']} s, {e['tokens_per_s']} tokens/s ({e['s_per_chunk']} s per chunk), "
              f"peak {e['peak_mb']} MB (after loading {e['loaded_mb']} MB, after encoding {e['after_mb']} MB)")

    overlap_note = None
    if "torch-fp16" in embeds and "error" not in embeds["torch-fp16"] and "skipped" not in embeds["torch-fp16"]:
        overlap_note = round(calibrate(parse, embeds["torch-fp16"]), 2)
        print(f"calibration: the reference run's own setup predicts with OVERLAP = {overlap_note} "
              f"(constant in use: {OVERLAP})")

    print(f"\nreference batch: {REFERENCE['files']} files, {REFERENCE['pdf_pages']} PDF pages "
          f"({REFERENCE['ocr_pages']} OCR), {REFERENCE['chunks']} chunks, {REFERENCE['tokens']:,} tokens")
    rows = []
    for name in QUALITY_ORDER + ["torch-fp16"]:
        e = embeds.get(name)
        if not e or "error" in e or "skipped" in e:
            continue
        fit = fits(name, ram)
        row = predict(parse, e, name, ram, cpu_scale, gpu_scale)
        row["fits"] = fit
        rows.append(row)
        print(f"  {name:10} {'fits' if fit else 'TOO BIG':8} {row['workers']} worker(s), ~{row['memory_gb']} GB of "
              f"{row['budget_gb']} GB budget, predicted {row['predicted_minutes']} min "
              f"(embed {row['embed_minutes']} min, parse {row['parse_cpu_minutes']} CPU-min; "
              f"{row['bottleneck']} is the bottleneck)")
    best = next((r for r in rows if r["fits"] and r["variant"] in QUALITY_ORDER), None)
    if best:
        print(f"\nrecommended for {target['chip']} {ram} GB: EMBED_BACKEND=mlx EMBED_QUANT="
              f"{VARIANTS[best['variant']]['quant']} NUM_WORKERS={best['workers']} PDF_WINDOW_PAGES=20 "
              f"-> about {best['predicted_minutes']} min for the reference batch")
    else:
        print(f"\nno measured variant fits {ram} GB")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tag = (args.as_machine or (chip_key(me["chip"]) or "mac").replace(" ", "")).lower()
    path = OUT_DIR / f"machine_check_{tag}_{date.today():%Y%m%d}.json"
    path.write_text(json.dumps({"run_at": datetime.now().isoformat(timespec="seconds"), "machine": me,
                                "target": target, "cpu_scale": cpu_scale, "gpu_scale": gpu_scale,
                                "parse": parse, "embed": embeds, "calibrated_overlap": overlap_note,
                                "overlap": OVERLAP, "reference": REFERENCE, "predictions": rows,
                                "recommended": best}, indent=1))
    print(f"saved {path.relative_to(REPO)}")


if __name__ == "__main__":
    main()
