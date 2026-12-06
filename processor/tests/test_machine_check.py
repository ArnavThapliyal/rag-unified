import csv
import os

import numpy as np
import pytest

from pipeline import embedder as emb
from tools import machine_check as mc
from tools import sim_ingest


# ---- embedder backend / variant naming -------------------------------------------------------------------------

def test_quant_bits_and_model_id():
    assert emb.quant_bits("none") is None and emb.quant_bits("8bit") == 8 and emb.quant_bits("4bit") == 4
    with pytest.raises(ValueError):
        emb.quant_bits("3bit")
    assert emb.embedding_model_id("torch", "8bit") == emb.EMBEDDING_MODEL  # torch never quantises
    assert emb.embedding_model_id("mlx", "none") == emb.EMBEDDING_MODEL    # fp16 mlx == torch vectors
    assert emb.embedding_model_id("mlx", "4bit") == f"{emb.EMBEDDING_MODEL}@mlx-q4"


def test_unknown_backend_is_refused():
    with pytest.raises(ValueError, match="EMBED_BACKEND"):
        emb.Embedder(backend="onnx")


def test_encode_time_is_counted():
    class Fake:
        def encode(self, texts, **_):
            v = np.ones((len(texts), emb.EMBEDDING_DIM), dtype=np.float32)
            return v / np.linalg.norm(v, axis=1, keepdims=True)

    e = emb.Embedder(model=Fake())
    e.encode(["a", "b", "c"])
    assert e.texts_encoded == 3 and e.busy_seconds > 0


# ---- machine check ----------------------------------------------------------------------------------------------

def test_chip_names_and_gpu_throughput():
    assert mc.chip_key("M4 Pro") == "M4 Pro" and mc.chip_key("Apple M2") == "M2" and mc.chip_key("Intel") is None
    assert mc.gpu_tflops("M2", 10) == pytest.approx(10 * 128 * 2 * 1.398 / 1000)
    assert mc.gpu_tflops("M2", None) is None


def test_what_fits_a_16gb_mac():
    assert not mc.fits("fp16", 16) and not mc.fits("q8", 16) and mc.fits("q4", 16)
    assert mc.fits("q8", 24) and mc.fits("fp16", 48)


def test_prediction_picks_the_bottleneck_and_workers():
    parse = {"text_page_s": 0.5, "ocr_page_s": 2.5}
    slow_embed = {"tokens_per_s": 100.0, "load_s": 0.0}
    p = mc.predict(parse, slow_embed, "q4", 16)
    assert p["workers"] == 1 and p["bottleneck"] == "embedding"
    assert p["predicted_minutes"] == pytest.approx(mc.REFERENCE["tokens"] / 100 * mc.OVERLAP / 60, rel=0.01)
    fast_embed = {"tokens_per_s": 1e9, "load_s": 0.0}
    assert mc.predict(parse, fast_embed, "q4", 48)["bottleneck"] == "parsing"
    assert mc.predict(parse, fast_embed, "q4", 48)["workers"] == 4


def test_bench_texts_are_fixed(monkeypatch):
    pytest.importorskip("tokenizers")
    from pipeline.model_locator import resolve

    if not resolve().ok:
        pytest.skip("embedding model not on disk")
    a, b = mc.bench_texts(), mc.bench_texts()
    assert a == b and len(a) == len(mc.BENCH_TOKEN_LENGTHS)


# ---- dummy ingest sample ---------------------------------------------------------------------------------------

def test_sample_takes_each_size_class(tmp_path, monkeypatch):
    rows = []
    for cls, n in (("pdf_1-10p", 50), ("pdf_151p+", 2), ("html_small", 10)):
        for i in range(n):
            f = tmp_path / f"{cls}_{i}.pdf"
            f.write_text("x")
            rows.append({"path": str(f), "kind": "pdf", "pages": "3", "low_text_pages": "0", "size_class": cls,
                         "offer_document": "False", "error": ""})
    rows.append({**rows[0], "path": str(tmp_path / "offer.pdf"), "offer_document": "True"})
    triage = tmp_path / "triage.csv"
    with triage.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    monkeypatch.setattr(sim_ingest, "REFERENCE_TRIAGE", triage)
    picked = sim_ingest.sample(0.2, seed=1)
    classes = [r["size_class"] for r in picked]
    assert classes.count("pdf_1-10p") == 10 and classes.count("html_small") == 2 and classes.count("pdf_151p+") == 1
    assert not any("offer" in r["path"] for r in picked)
    assert picked == sim_ingest.sample(0.2, seed=1)  # repeatable


@pytest.mark.skipif(not os.environ.get("RUN_SLOW"), reason="set RUN_SLOW=1 to run model-backed tests")
def test_mlx_fp16_matches_torch():
    from pipeline import mlx_embed

    if not mlx_embed.available():
        pytest.skip("mlx not installed")
    texts = ["Revenue rose to 4,512 crore.", "The company was delisted from NSE in 2019 after a voluntary offer."]
    m = emb.Embedder(backend="mlx").encode(texts)
    import gc

    gc.collect()
    t = emb.Embedder(backend="torch").encode(texts)
    assert ((m * t).sum(1) > 0.999).all()
