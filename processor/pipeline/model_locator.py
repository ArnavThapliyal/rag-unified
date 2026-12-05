"""
Where the embedding model comes from. It is not in the repository (Qwen3-Embedding-8B is ~16 GB), so it is either
in the Hugging Face cache or in a folder the user points at.

    python -m pipeline.model_locator status            # where the model is (or what to do)   == ./rag model status
    python -m pipeline.model_locator locate            # search this machine for usable copies == ./rag model locate
    python -m pipeline.model_locator use <folder>      # check it and save EMBEDDING_MODEL_PATH in processor/.env
    python -m pipeline.model_locator download [--to <folder>]   # fetch it (resumable)

Order: EMBEDDING_MODEL_PATH (env or processor/.env) -> the Hugging Face cache -> missing. Importing this module
loads nothing heavy (no torch, no huggingface_hub).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional

from config.settings import EMBEDDING_DIM, EMBEDDING_MODEL, EMBEDDING_MODEL_PATH, ENV_FILE, LANCEDB_PATH

EXPECTED_MODEL_TYPE = "qwen3"
_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", "Library", ".Trash"}


def hf_hub_dir() -> Path:
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"]).expanduser()
    home = Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface").expanduser()
    return home / "hub"


@dataclass
class Resolution:
    source: Optional[str]          # what to pass to SentenceTransformer / the tokenizer: a folder, or None if missing
    origin: str                    # "EMBEDDING_MODEL_PATH" | "hf-cache" | "missing"
    path: Optional[Path] = None
    problems: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.source is not None and not self.problems


def check_model_dir(path: Path, expected_dim: int = EMBEDDING_DIM) -> List[str]:
    """What is wrong with `path` as a copy of the embedding model ([] = usable)."""
    path = Path(path).expanduser()
    if not path.is_dir():
        return [f"{path} is not a folder"]
    problems: List[str] = []
    cfg_file = path / "config.json"
    if not cfg_file.is_file():
        return [f"no config.json in {path} (is this the model folder itself, not its parent?)"]
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"config.json is unreadable: {exc}"]
    if cfg.get("model_type") != EXPECTED_MODEL_TYPE:
        problems.append(f"model_type is {cfg.get('model_type')!r}, expected {EXPECTED_MODEL_TYPE!r} (Qwen3-Embedding)")
    if cfg.get("hidden_size") != expected_dim:
        problems.append(f"hidden_size is {cfg.get('hidden_size')}, expected {expected_dim} "
                        f"(Qwen3-Embedding-8B; the 0.6B/4B models are smaller)")
    if not (path / "tokenizer.json").is_file():
        problems.append("tokenizer.json is missing")
    if not (path / "modules.json").is_file():
        problems.append("modules.json is missing (the sentence-transformers files of the model repo are needed too)")
    problems += _weight_problems(path)
    return problems


def _weight_problems(path: Path) -> List[str]:
    index = path / "model.safetensors.index.json"
    if index.exists():
        try:
            shards = sorted(set(json.loads(index.read_text(encoding="utf-8"))["weight_map"].values()))
        except (OSError, ValueError, KeyError) as exc:
            return [f"model.safetensors.index.json is unreadable: {exc}"]
        missing = [s for s in shards if not (path / s).is_file()]  # is_file() follows HF cache symlinks
        return [f"weight file(s) missing or incomplete: {', '.join(missing)}"] if missing else []
    if any(p.is_file() for p in path.glob("*.safetensors")) or any(p.is_file() for p in path.glob("pytorch_model*.bin")):
        return []
    return ["no weight files (*.safetensors) found"]


def hf_cache_snapshot(repo: str = EMBEDDING_MODEL) -> Optional[Path]:
    """The cached snapshot folder for `repo` (refs/main first), or None."""
    base = hf_hub_dir() / f"models--{repo.replace('/', '--')}"
    ref = base / "refs" / "main"
    if ref.is_file():
        snap = base / "snapshots" / ref.read_text(encoding="utf-8").strip()
        if snap.is_dir():
            return snap
    snaps = sorted((base / "snapshots").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if (base / "snapshots").is_dir() else []
    return snaps[0] if snaps else None


def resolve() -> Resolution:
    if EMBEDDING_MODEL_PATH is not None:
        path = normalise_folder(EMBEDDING_MODEL_PATH)
        return Resolution(str(path), "EMBEDDING_MODEL_PATH", path, check_model_dir(path))
    snap = hf_cache_snapshot()
    if snap is not None:
        return Resolution(str(snap), "hf-cache", snap, check_model_dir(snap))
    return Resolution(None, "missing")


def model_source() -> str:
    """What the embedder and the tokenizer load: the local folder when there is one, else the repo id (which
    downloads into the Hugging Face cache on first use, as before)."""
    r = resolve()
    if r.origin == "EMBEDDING_MODEL_PATH":
        if r.problems:
            raise RuntimeError(f"EMBEDDING_MODEL_PATH={r.path} is not a usable {EMBEDDING_MODEL}: "
                               + "; ".join(r.problems) + ". Fix the path with `./rag model use <folder>`.")
        return r.source  # type: ignore[return-value]
    if r.origin == "hf-cache" and not r.problems:
        return r.source  # type: ignore[return-value]
    return EMBEDDING_MODEL


def normalise_folder(path: Path) -> Path:
    """Accept the model folder, or an HF cache repo folder (models--Org--Name) whose snapshot is the model."""
    path = Path(path).expanduser().resolve()
    if path.name.startswith("models--") and (path / "snapshots").is_dir():
        ref = path / "refs" / "main"
        if ref.is_file() and (path / "snapshots" / ref.read_text().strip()).is_dir():
            return path / "snapshots" / ref.read_text().strip()
        snaps = sorted((path / "snapshots").glob("*"))
        if snaps:
            return snaps[-1]
    return path


def fix_hint() -> str:
    return ("Get the model one of these ways:\n"
            "  ./rag model download                    # into the Hugging Face cache (~16 GB, resumable)\n"
            "  ./rag model download --to <folder>      # into a folder of your choice\n"
            "  ./rag model use <folder>                # a copy you already have (finds it: ./rag model locate)\n"
            f"  or set EMBEDDING_MODEL_PATH=<folder> in {ENV_FILE}")


# ---- locate ----------------------------------------------------------------------------------------------------

def _search_roots() -> List[Path]:
    home = Path.home()
    roots = [Path(__file__).resolve().parent.parent / "models", home / "models", home / "Models", home / "Downloads",
             home / ".cache"]
    return [r for r in roots if r.is_dir()]


def _walk_config_dirs(root: Path, depth: int) -> Iterator[Path]:
    if depth < 0:
        return
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    if any(e.name == "config.json" for e in entries):
        yield root
    for e in entries:
        if e.is_dir(follow_symlinks=False) and e.name not in _SKIP_DIRS and not e.name.startswith("models--"):
            yield from _walk_config_dirs(Path(e.path), depth - 1)


def locate() -> List[dict]:
    """Every copy of the model on this machine: the HF cache, then common folders. Each with its problems."""
    found, seen = [], set()
    hub = hf_hub_dir()
    if hub.is_dir():
        for repo_dir in sorted(hub.glob("models--*")):
            for snap in sorted((repo_dir / "snapshots").glob("*")) if (repo_dir / "snapshots").is_dir() else []:
                cfg = snap / "config.json"
                if cfg.exists() and _is_qwen3(cfg):
                    seen.add(snap.resolve())
                    found.append({"path": str(snap), "where": "hf-cache", "problems": check_model_dir(snap)})
    for root in _search_roots():
        for d in _walk_config_dirs(root, 4):
            if d.resolve() in seen or not _is_qwen3(d / "config.json"):
                continue
            seen.add(d.resolve())
            found.append({"path": str(d), "where": "folder", "problems": check_model_dir(d)})
    return found


def _is_qwen3(cfg: Path) -> bool:
    try:
        return json.loads(cfg.read_text(encoding="utf-8")).get("model_type") == EXPECTED_MODEL_TYPE
    except (OSError, ValueError):
        return False


def gguf_files() -> List[str]:
    lm = Path.home() / ".lmstudio" / "models"
    return [str(p) for p in lm.rglob("*.gguf") if "embedding" in p.name.lower()][:5] if lm.is_dir() else []


# ---- .env ------------------------------------------------------------------------------------------------------

def save_setting(key: str, value: str, env_file: Optional[Path] = None) -> None:
    """Set key=value in the local settings file (processor/.env), keeping every other line."""
    env_file = env_file or ENV_FILE
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    out, done = [], False
    for line in lines:
        if line.split("=", 1)[0].strip().removeprefix("export ").strip() == key:
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    env_file.write_text("\n".join(out) + "\n", encoding="utf-8")


# ---- commands --------------------------------------------------------------------------------------------------

def cmd_status() -> int:
    r = resolve()
    print(f"embedding model : {EMBEDDING_MODEL} ({EMBEDDING_DIM} dims)")
    print(f"vector table    : {LANCEDB_PATH}")
    if r.origin == "missing":
        print("model files     : MISSING (not in the Hugging Face cache, EMBEDDING_MODEL_PATH not set)\n")
        print(fix_hint())
        return 2
    print(f"model files     : {r.path}  [{r.origin}]")
    if r.problems:
        print("problems        : " + "\n                  ".join(r.problems) + "\n")
        print(fix_hint())
        return 2
    print("status          : ok")
    return 0


def cmd_locate() -> int:
    found = locate()
    if not found:
        print(f"No copy of {EMBEDDING_MODEL} found (searched the Hugging Face cache, "
              + ", ".join(str(r) for r in _search_roots()) + ").\n")
        print(fix_hint())
    for f in found:
        state = "usable" if not f["problems"] else "NOT usable: " + "; ".join(f["problems"])
        print(f"{f['path']}\n    {f['where']}, {state}")
    usable = [f for f in found if not f["problems"]]
    if usable:
        print(f"\nTo use one: ./rag model use {usable[0]['path']}")
    gg = gguf_files()
    if gg:
        print("\nLM Studio GGUF embedding files were found, but this pipeline loads the original (safetensors) "
              "model, not GGUF:\n  " + "\n  ".join(gg))
    return 0 if usable else 2


def cmd_use(folder: str) -> int:
    path = normalise_folder(Path(folder))
    problems = check_model_dir(path)
    if problems:
        print(f"{path} is not a usable {EMBEDDING_MODEL}:\n  " + "\n  ".join(problems))
        return 2
    save_setting("EMBEDDING_MODEL_PATH", str(path))
    os.environ["EMBEDDING_MODEL_PATH"] = str(path)
    print(f"ok: EMBEDDING_MODEL_PATH={path} saved in {ENV_FILE}")
    return 0


def cmd_download(to: Optional[str]) -> int:
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")  # the Xet transfer stalled repeatedly; plain HTTPS resumes fine
    from huggingface_hub import snapshot_download

    print(f"Downloading {EMBEDDING_MODEL} (~16 GB, resumable: run the same command again if it stops).\n"
          "Live progress bar in Claude Code: /download-progress", flush=True)
    if to:
        target = Path(to).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        snapshot_download(EMBEDDING_MODEL, local_dir=str(target), max_workers=4)
        return cmd_use(str(target))
    path = snapshot_download(EMBEDDING_MODEL, max_workers=4)
    print(f"ok: {path}")
    return 0 if not check_model_dir(Path(path)) else 2


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="./rag model", description="Find, set or download the embedding model.")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status", help="where the model is, or how to get it")
    sub.add_parser("locate", help="search this machine for copies of the model")
    use = sub.add_parser("use", help="use a model folder you already have (saved in processor/.env)")
    use.add_argument("folder")
    dl = sub.add_parser("download", help="download the model (resumable)")
    dl.add_argument("--to", help="folder to download into (default: the Hugging Face cache)")
    a = ap.parse_args(argv)
    if a.cmd == "locate":
        return cmd_locate()
    if a.cmd == "use":
        return cmd_use(a.folder)
    if a.cmd == "download":
        return cmd_download(a.to)
    return cmd_status()


if __name__ == "__main__":
    sys.exit(main())
