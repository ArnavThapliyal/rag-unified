"""
Does the embedder still need fixed-shape padding on Apple MPS? Run it again after a torch upgrade.

    cd processor && HF_HUB_OFFLINE=1 uv run python tools/mps_shape_probe.py [--calls 30]

The embedding model is loaded once. Three scenarios of N encode() calls each, 8 texts per call at a random token
length (32-1024), so nearly every call is a new input shape:
    A  no padding                      (every call a new shape)
    B  padding to powers of two         (today's default; at most ~10 shapes)
    C  padding to 64-token steps        (at most ~32 shapes)
After each call: the process footprint (includes MPS memory), torch.mps.driver_allocated_memory(), and the time.

Decision (printed at the end, and saved to audit_runs/perf/mps_shapes_<date>.csv):
    A grows < 1.5 GB from call 10 to call N  -> EMBED_FIXED_SHAPES=off   (padding not needed)
    else C grows < 3 GB                      -> EMBED_FIXED_SHAPES=on, EMBED_TOKEN_BUCKET_STEP=64
    else                                     -> keep powers of two
"""
from __future__ import annotations

import argparse
import csv
import gc
import os
import random
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pipeline.embedder as emb  # noqa: E402
from pipeline import memwatch  # noqa: E402

WORDS = ("revenue profit delisting offer shares board directors company exchange audit committee capital "
         "dividend subsidiary promoter registrar quarter year crore margin statement report notice").split()
GROWTH_OFF_MB = 1500
GROWTH_STEP64_MB = 3000
MAX_GROWTH_MB = 12000      # safety stop: growth since the scenario's first call; never push the Mac into swap
MIN_FREE_PCT = 15


def texts_of_length(tokenizer, tokens: int, rng: random.Random, rows: int = 8):
    out = []
    for _ in range(rows):
        words = [rng.choice(WORDS) for _ in range(tokens)]
        ids = tokenizer(" ".join(words), add_special_tokens=False)["input_ids"][:tokens]
        out.append(tokenizer.decode(ids))
    return out


def run(e, scenario: str, calls: int, seed: int) -> list:
    import torch

    rng = random.Random(seed)
    tok = e._model.tokenizer
    rows = []
    first = None
    for i in range(1, calls + 1):
        batch = texts_of_length(tok, rng.randint(32, 1024), rng)
        torch.mps.synchronize()
        s = time.perf_counter()
        e.encode(batch)
        torch.mps.synchronize()
        rows.append({"scenario": scenario, "call": i, "seconds": round(time.perf_counter() - s, 3),
                     "footprint_mb": memwatch.footprint_mb(os.getpid()) or 0,
                     "driver_mb": int(torch.mps.driver_allocated_memory() / 2**20),
                     "shapes": len(e.shapes_used)})
        print(f"{scenario} {i:3d}  {rows[-1]['seconds']:6.2f}s  footprint {rows[-1]['footprint_mb']:6d} MB  "
              f"driver {rows[-1]['driver_mb']:6d} MB  shapes {rows[-1]['shapes']}", flush=True)
        free = memwatch.system_memory().get("free_pct", 100)
        first = first or rows[-1]["footprint_mb"]
        if rows[-1]["footprint_mb"] - first > MAX_GROWTH_MB or free < MIN_FREE_PCT:
            print(f"{scenario}: stopped early (footprint {rows[-1]['footprint_mb']} MB, {free}% free): "
                  "memory grows with every new shape", flush=True)
            rows[-1]["stopped_early"] = 1
            break
    return rows


def growth(rows: list, start: int = 10) -> int:
    """Footprint growth from call `start` to the end; a scenario stopped by the safety limit counts as unbounded."""
    if rows[-1].get("stopped_early"):
        return 10**6
    return rows[-1]["footprint_mb"] - rows[min(start, len(rows)) - 1]["footprint_mb"]


SCENARIOS = {"A_no_padding": (False, 0), "B_powers_of_two": (True, 0), "C_step_64": (True, 64)}


def run_one(name: str, calls: int) -> list:
    """One scenario in this (fresh) process: the model loaded once, then `calls` encode calls."""
    import torch

    fixed, step = SCENARIOS[name]
    emb.EMBED_TOKEN_BUCKET_STEP = step
    e = emb.Embedder(device="mps", fixed_shapes=fixed)
    e.encode(["warm up"])
    e.shapes_used.clear()
    gc.collect()
    torch.mps.empty_cache()
    return run(e, name, calls, seed=7)  # the same lengths in every scenario


def main() -> int:
    import json
    import subprocess

    import torch

    ap = argparse.ArgumentParser()
    ap.add_argument("--calls", type=int, default=30)
    ap.add_argument("--scenario", choices=list(SCENARIOS), help="run one scenario in this process (internal)")
    a = ap.parse_args()
    if not torch.backends.mps.is_available():
        print("MPS is not available here; fixed shapes only matter on MPS.")
        return 0
    if a.scenario:
        print("ROWS " + json.dumps(run_one(a.scenario, a.calls)), flush=True)
        return 0

    all_rows = []
    for name in SCENARIOS:  # each in a fresh process, so no scenario inherits another's memory
        r = subprocess.run([sys.executable, __file__, "--scenario", name, "--calls", str(a.calls)],
                           capture_output=True, text=True)
        for line in r.stdout.splitlines():
            if line.startswith("ROWS "):
                all_rows += json.loads(line[5:])
            else:
                print(line, flush=True)
        if r.returncode:
            print(r.stderr[-2000:])
            return r.returncode

    out = Path(__file__).resolve().parents[2] / "audit_runs" / "perf" / f"mps_shapes_{date.today():%Y%m%d}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["scenario", "call", "seconds", "footprint_mb", "driver_mb", "shapes",
                                          "stopped_early"], restval=0)
        w.writeheader()
        w.writerows(all_rows)

    print(f"\n{'scenario':<18}{'@1 MB':>8}{'@10 MB':>9}{'@end MB':>9}{'calls':>7}{'growth':>9}{'s/call':>8}{'shapes':>8}")
    by = {}
    for name in SCENARIOS:
        r = [x for x in all_rows if x["scenario"] == name]
        by[name] = r
        g = growth(r)
        print(f"{name:<18}{r[0]['footprint_mb']:>8}{r[min(9, len(r) - 1)]['footprint_mb']:>9}{r[-1]['footprint_mb']:>9}"
              f"{len(r):>7}{'unbounded' if g >= 10**6 else g:>9}{sum(x['seconds'] for x in r) / len(r):>8.2f}"
              f"{r[-1]['shapes']:>8}")
    ga, gc_ = growth(by["A_no_padding"]), growth(by["C_step_64"])
    if ga < GROWTH_OFF_MB:
        verdict = f"padding not needed: A grew {ga} MB (< {GROWTH_OFF_MB}) -> EMBED_FIXED_SHAPES=off"
    elif gc_ < GROWTH_STEP64_MB:
        verdict = (f"keep padding, 64-token steps: C grew {gc_} MB after call 10 (< {GROWTH_STEP64_MB}) -> "
                   "EMBED_TOKEN_BUCKET_STEP=64")
    else:
        verdict = "keep powers of two (C kept growing)"
    print(f"\nVERDICT: {verdict}\nsaved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
