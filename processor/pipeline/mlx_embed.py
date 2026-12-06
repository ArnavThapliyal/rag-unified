"""
Qwen3-Embedding on Apple's MLX: the same downloaded weights as the PyTorch path, run natively on Apple silicon.

    model = MlxQwen3Embedding(folder, bits=None)      # bits 8 or 4 quantises the weights in memory (no new download)
    vectors = model.encode(texts)                     # float32, L2-normalised, last-token pooling

At full precision (bits=None, fp16) the vectors match the PyTorch/sentence-transformers ones (cosine 1.0000 on 64
corpus chunks, 2026-12-06), so a table built with either backend can be searched with the other. Quantised
weights give close but different vectors, so a table is built and searched with one variant only (the stored
embedding_model names it, see embedder.embedding_model_id()).

Imported lazily by embedder.py; mlx is only installed on Apple silicon.
"""
from __future__ import annotations

import glob
import json
import logging
import os
from typing import Dict, List, Optional, Sequence

import numpy as np

logger = logging.getLogger(__name__)


def available() -> bool:
    try:
        import mlx.core  # noqa: F401
        from mlx_lm.models import qwen3  # noqa: F401
        return True
    except Exception:
        return False


class MlxQwen3Embedding:
    def __init__(self, folder: str, bits: Optional[int] = None, max_seq_length: int = 8192,
                 memory_limit_mb: int = 0, cache_limit_mb: int = 1024):
        import mlx.core as mx
        import mlx.nn as nn
        from mlx_lm.models import qwen3
        from tokenizers import Tokenizer

        self._mx = mx
        if memory_limit_mb:
            # Emulates a smaller Mac's GPU working-set limit: MLX frees cache, then raises, past this size.
            mx.set_memory_limit(int(memory_limit_mb) * 1024 * 1024)
        if cache_limit_mb >= 0:
            mx.set_cache_limit(int(cache_limit_mb) * 1024 * 1024)  # freed buffers MLX keeps for reuse
        folder = folder.rstrip("/") + "/"
        cfg = json.load(open(folder + "config.json"))
        if cfg.get("model_type") != "qwen3":
            raise ValueError(f"the MLX backend runs Qwen3 models only; {folder} is {cfg.get('model_type')!r}")
        fields = qwen3.ModelArgs.__dataclass_fields__
        args = qwen3.ModelArgs(**{k: v for k, v in cfg.items() if k in fields and k != "model_type"},
                               model_type="qwen3")
        model = qwen3.Qwen3Model(args)
        weights: Dict[str, object] = {}
        for shard in sorted(glob.glob(folder + "model*.safetensors")):
            weights.update(mx.load(shard))
        model.load_weights([(k.removeprefix("model."), v.astype(mx.float16)) for k, v in weights.items()])
        del weights
        model.set_dtype(mx.float16)
        if bits:
            nn.quantize(model, group_size=64, bits=int(bits))
        mx.eval(model.parameters())
        mx.clear_cache()
        self.model = model
        self.bits = bits
        self.max_seq_length = max_seq_length
        self.tokenizer = Tokenizer.from_file(folder + "tokenizer.json")
        self.pad_id = int(cfg.get("eos_token_id") or 151643)  # Qwen3's <|endoftext|>, also its pad token
        self.dimension = int(cfg["hidden_size"])
        st_cfg = folder + "config_sentence_transformers.json"
        self.prompts: Dict[str, str] = json.load(open(st_cfg)).get("prompts", {}) if os.path.exists(st_cfg) else {}
        self.tokens_seen = 0

    def get_embedding_dimension(self) -> int:
        return self.dimension

    def _ids(self, text: str) -> List[int]:
        ids = self.tokenizer.encode(text).ids  # ends with <|endoftext|> (the tokenizer's post-processor adds it)
        if len(ids) > self.max_seq_length:     # keep the final token: last-token pooling reads it
            ids = ids[:self.max_seq_length - 1] + ids[-1:]
        return ids

    def encode(self, sentences: Sequence[str], batch_size: int = 1, **_: object) -> np.ndarray:
        mx = self._mx
        out = []
        for start in range(0, len(sentences), max(1, batch_size)):
            encoded = [self._ids(t) for t in sentences[start:start + batch_size]]
            longest = max(map(len, encoded))
            ids = mx.array([e + [self.pad_id] * (longest - len(e)) for e in encoded])
            hidden = self.model(ids)  # causal attention: right padding never reaches the real tokens
            last = hidden[mx.arange(len(encoded)), mx.array([len(e) - 1 for e in encoded])].astype(mx.float32)
            last = last / mx.linalg.norm(last, axis=1, keepdims=True)
            out.append(np.array(last))
            self.tokens_seen += sum(map(len, encoded))
        return np.concatenate(out).astype(np.float32)

    def empty_cache(self) -> None:
        self._mx.clear_cache()

    def peak_memory_mb(self) -> int:
        return int(self._mx.get_peak_memory() / 2**20)
