"""
Embedder: texts -> L2-normalised EMBEDDING_MODEL vectors (Qwen3-Embedding-8B by default).

    embedder = Embedder()              # loads the model; do this in ONE process only
    matrix = embedder.encode(texts)    # documents: float32, shape (len(texts), EMBEDDING_DIM)
    q = embedder.encode_query([query]) # queries: same, with the model's query prompt (EMBED_QUERY_PROMPT)

Importing this module loads nothing: torch and the model are imported inside
Embedder.__init__, so parse/chunk workers and the main process can import it
freely. The device is chosen as cuda -> mps -> cpu unless EMBED_DEVICE forces one.

Vectors are normalised so cosine distance is well defined and equals the dot
product. There is no deduplication here: every chunk it is given is embedded.
"""

from __future__ import annotations

import logging
import time
from typing import Any, List, Optional, Sequence

import numpy as np

from config.settings import (
    EMBED_BACKEND, EMBED_BATCH_SIZE, EMBED_DEVICE, EMBED_FIXED_SHAPES, EMBED_FP16, EMBED_MLX_BATCH_SIZE,
    EMBED_MLX_CACHE_LIMIT_MB, EMBED_MLX_MEMORY_LIMIT_MB, EMBED_QUANT, EMBED_TOKEN_BUCKET_STEP, EMBED_MAX_SEQ_LENGTH, EMBED_QUERY_PROMPT,
    EMBEDDING_DIM, EMBEDDING_MODEL, MPS_EMPTY_CACHE_EVERY, MPS_MAX_BATCH_SIZE,
)

logger = logging.getLogger(__name__)

_NORM_TOLERANCE = 1e-3
_QUANT_BITS = {"none": None, "": None, "fp16": None, "8bit": 8, "q8": 8, "8": 8, "4bit": 4, "q4": 4, "4": 4}


def quant_bits(quant: str = EMBED_QUANT) -> Optional[int]:
    if quant not in _QUANT_BITS:
        raise ValueError(f"EMBED_QUANT must be none, 8bit or 4bit, not {quant!r}")
    return _QUANT_BITS[quant]


def embedding_model_id(backend: str = EMBED_BACKEND, quant: str = EMBED_QUANT) -> str:
    """The name stored in every row. Quantised weights give different vectors, so they get their own name."""
    bits = quant_bits(quant) if backend == "mlx" else None
    return f"{EMBEDDING_MODEL}@mlx-q{bits}" if bits else EMBEDDING_MODEL


def resolve_device(preferred: Optional[str] = EMBED_DEVICE) -> str:
    """EMBED_DEVICE if set, otherwise the best available of cuda -> mps -> cpu."""
    if preferred:
        return preferred
    import torch

    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _is_out_of_memory(exc: BaseException) -> bool:
    return isinstance(exc, MemoryError) or "out of memory" in str(exc).lower()


# Fixed-shape mode (MPS). The MPS backend keeps compiled state for every distinct
# (rows, tokens) input shape and never releases it; with naturally varying batches
# its memory grew to 60 GB within a few dozen calls and every later call failed.
# So on MPS each batch is padded to one of a small, fixed set of shapes.
_ROW_BUCKETS = (4, 16)   # plus the configured batch size
_MIN_TOKEN_BUCKET = 64   # token lengths are padded to 64, 128, 256, ... up to the model maximum


def _row_bucket(rows: int, batch_size: int) -> int:
    return next((b for b in _ROW_BUCKETS if rows <= b < batch_size), batch_size)


def _token_bucket(tokens: int, maximum: int, step: int = 0) -> int:
    """Padded length for `tokens`: the next power of two from 64 (step 0) or the next multiple of `step`."""
    if step > 0:
        bucket = max(step, -(-tokens // step) * step)
    else:
        bucket = _MIN_TOKEN_BUCKET
        while bucket < tokens:
            bucket *= 2
    return max(tokens, min(bucket, maximum))


def _fixed_shapes_default(device: str) -> bool:
    if EMBED_FIXED_SHAPES in ("on", "true", "1", "yes"):
        return True
    if EMBED_FIXED_SHAPES in ("off", "false", "0", "no"):
        return False
    return device == "mps"


class Embedder:
    def __init__(self, model: Any = None, device: Optional[str] = None, batch_size: int = EMBED_BATCH_SIZE,
                 fixed_shapes: Optional[bool] = None, backend: Optional[str] = None):
        """
        `model` is injectable for tests; anything with a sentence-transformers style encode().
        `fixed_shapes` defaults to on for MPS and off elsewhere (see _ROW_BUCKETS above).
        `backend` is torch or mlx (default EMBED_BACKEND); mlx runs on Apple silicon only (pipeline/mlx_embed.py).
        """
        self.batch_size = max(1, batch_size)
        self._calls = 0
        self.busy_seconds = 0.0  # time spent inside encode(): lets an ingest tell embedding time from parse time
        self.texts_encoded = 0
        self.shapes_used: set = set()  # (rows, tokens) shapes sent to the model in fixed-shape mode
        self.backend = (backend or EMBED_BACKEND).lower()
        if model is not None:
            self.device = device or "cpu"
            self._model = model
            self._fixed_shapes = bool(fixed_shapes)
            return
        if self.backend == "mlx":
            self._load_mlx()
            return
        if self.backend != "torch":
            raise ValueError(f"EMBED_BACKEND must be torch or mlx, not {self.backend!r}")

        import torch
        from sentence_transformers import SentenceTransformer

        from pipeline.model_locator import model_source

        self.device = device or resolve_device()
        half = EMBED_FP16 and self.device in ("cuda", "mps")
        source = model_source()  # a local folder (EMBEDDING_MODEL_PATH or the HF cache), else the repo id
        logger.info(f"loading {EMBEDDING_MODEL} from {source} on {self.device}{' in fp16' if half else ''}")
        # Left padding: last-token pooling (Qwen3-Embedding) reads the final position, which must be a real token.
        self._model = SentenceTransformer(
            source, device=self.device,
            model_kwargs={"torch_dtype": torch.float16} if half else {},
            processor_kwargs={"padding_side": "left"},
        )
        self._model.max_seq_length = EMBED_MAX_SEQ_LENGTH
        dimension = getattr(self._model, "get_embedding_dimension", None) or self._model.get_sentence_embedding_dimension
        reported = dimension()
        if reported != EMBEDDING_DIM:
            raise ValueError(f"{EMBEDDING_MODEL} produces {reported}-dim vectors; the schema expects {EMBEDDING_DIM}")
        self._fixed_shapes = _fixed_shapes_default(self.device) if fixed_shapes is None else fixed_shapes
        if self.device == "mps":
            self.batch_size = min(self.batch_size, max(1, MPS_MAX_BATCH_SIZE))

    def _load_mlx(self) -> None:
        from pipeline import mlx_embed
        from pipeline.model_locator import resolve

        if not mlx_embed.available():
            raise RuntimeError("EMBED_BACKEND=mlx needs the mlx and mlx-lm packages (Apple silicon only)")
        found = resolve()
        if not found.ok:
            raise RuntimeError("EMBED_BACKEND=mlx needs the model on disk: "
                               f"{'; '.join(found.problems) or 'not found'} (see ./rag model status)")
        bits = quant_bits()
        logger.info(f"loading {EMBEDDING_MODEL} from {found.source} with MLX"
                    f"{f' quantised to {bits} bits' if bits else ' in fp16'}"
                    f"{f', memory limit {EMBED_MLX_MEMORY_LIMIT_MB} MB' if EMBED_MLX_MEMORY_LIMIT_MB else ''}")
        self._model = mlx_embed.MlxQwen3Embedding(str(found.source), bits=bits, max_seq_length=EMBED_MAX_SEQ_LENGTH,
                                                  memory_limit_mb=EMBED_MLX_MEMORY_LIMIT_MB,
                                                  cache_limit_mb=EMBED_MLX_CACHE_LIMIT_MB)
        if self._model.get_embedding_dimension() != EMBEDDING_DIM:
            raise ValueError(f"{EMBEDDING_MODEL} produces {self._model.get_embedding_dimension()}-dim vectors; "
                             f"the schema expects {EMBEDDING_DIM}")
        self.device = "mlx"
        self._fixed_shapes = False
        self.batch_size = max(1, EMBED_MLX_BATCH_SIZE)

    def encode_query(self, texts: Sequence[str]) -> np.ndarray:
        """Embed search queries: like encode(), with the model's query prompt prepended (EMBED_QUERY_PROMPT)."""
        prompt = self._query_prompt()
        return self.encode([prompt + t for t in texts] if prompt else texts)

    def _query_prompt(self) -> str:
        if not EMBED_QUERY_PROMPT:
            return ""
        prompts = getattr(self._model, "prompts", None) or {}
        return prompts.get(EMBED_QUERY_PROMPT, "")

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        """Embed texts in length-sorted batches; rows come back in the input order."""
        if not texts:
            return np.zeros((0, EMBEDDING_DIM), dtype=np.float32)
        started = time.perf_counter()
        try:
            return self._encode_sorted(texts)
        finally:
            self.busy_seconds += time.perf_counter() - started
            self.texts_encoded += len(texts)

    def _encode_sorted(self, texts: Sequence[str]) -> np.ndarray:
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]), reverse=True)  # similar lengths -> less padding
        out = np.empty((len(texts), EMBEDDING_DIM), dtype=np.float32)
        batch_size = self.batch_size
        start = 0
        while start < len(order):
            indices = order[start:start + batch_size]
            try:
                vectors = self._encode_batch([texts[i] for i in indices], batch_size)
            except Exception as exc:
                if not _is_out_of_memory(exc):
                    raise
                if batch_size == 1:
                    if not self._fall_back_to_cpu():
                        raise
                    continue
                batch_size = max(1, batch_size // 2)
                logger.warning(f"out of memory on {self.device}; retrying with batch size {batch_size}")
                self._empty_cache()
                continue
            out[indices] = vectors
            start += len(indices)

        if batch_size < self.batch_size:
            self.batch_size = batch_size  # stay at the size that fits for the rest of the run
        return out

    def _encode_batch(self, batch: List[str], batch_size: Optional[int] = None) -> np.ndarray:
        if self._fixed_shapes:
            vectors = self._forward_fixed(batch, batch_size)
        else:
            vectors = np.asarray(
                self._model.encode(batch, batch_size=len(batch), normalize_embeddings=True,
                                   convert_to_numpy=True, show_progress_bar=False),
                dtype=np.float32,
            )
        if vectors.shape != (len(batch), EMBEDDING_DIM):
            raise ValueError(f"model returned shape {vectors.shape}, expected {(len(batch), EMBEDDING_DIM)}")
        if not np.isfinite(vectors).all():
            raise ValueError("model returned non-finite values")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if (norms < 1e-12).any():
            raise ValueError("model returned a zero vector")
        if np.abs(norms - 1.0).max() > _NORM_TOLERANCE:  # e.g. fp16 rounding, or a model ignoring the flag
            vectors = vectors / norms
        self._calls += 1
        if self.device == "mps" and MPS_EMPTY_CACHE_EVERY and self._calls % MPS_EMPTY_CACHE_EVERY == 0:
            self._empty_cache()
        return vectors

    def _forward_fixed(self, batch: List[str], batch_size: Optional[int] = None) -> np.ndarray:
        """Run the model on `batch` padded to a bucketed (rows, tokens) shape; padding does not change the vectors.

        batch_size is the size in use right now: after an out-of-memory retry it is smaller than self.batch_size,
        and the padding must not go back up to the shape that just failed."""
        import torch

        model = self._model
        cap = batch_size or self.batch_size
        rows = _row_bucket(len(batch), max(cap, len(batch)))
        padded = list(batch) + [batch[-1]] * (rows - len(batch))  # filler rows are dropped below
        features = (getattr(model, "preprocess", None) or model.tokenize)(padded)
        tokens = features["input_ids"].shape[1]
        target = _token_bucket(tokens, int(getattr(model, "max_seq_length", tokens) or tokens), EMBED_TOKEN_BUCKET_STEP)
        if target > tokens:
            tokenizer = getattr(model, "tokenizer", None)
            pad_id = getattr(tokenizer, "pad_token_id", None) or 0
            # Pad on the tokenizer's side: a left-padding model (last-token pooling) must keep its real tokens last.
            extra = (target - tokens, 0) if getattr(tokenizer, "padding_side", "right") == "left" else (0, target - tokens)
            features["input_ids"] = torch.nn.functional.pad(features["input_ids"], extra, value=pad_id)
            features["attention_mask"] = torch.nn.functional.pad(features["attention_mask"], extra, value=0)
        self.shapes_used.add((rows, target))
        features = {k: (v.to(self.device) if isinstance(v, torch.Tensor) else v) for k, v in features.items()}
        with torch.no_grad():
            output = model.forward(features)["sentence_embedding"]
        output = torch.nn.functional.normalize(output.float(), dim=1)
        return output[:len(batch)].cpu().numpy().astype(np.float32)

    def _fall_back_to_cpu(self) -> bool:
        """Last resort when the device is out of memory even for one text. Slow, but the run completes."""
        if self.device == "cpu" or not hasattr(self._model, "to"):
            return False
        logger.error(f"{self.device} is out of memory even at batch size 1; continuing on cpu (much slower)")
        self._empty_cache()
        self._model.to("cpu")
        self.device = "cpu"
        self._fixed_shapes = False
        return True

    def _empty_cache(self) -> None:
        try:
            if self.device == "mlx":
                self._model.empty_cache()
                return
            import torch

            if self.device == "mps":
                torch.mps.empty_cache()
            elif self.device == "cuda":
                torch.cuda.empty_cache()
        except Exception:  # cache release is best-effort
            pass
