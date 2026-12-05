"""Model locator: where the (separately downloaded) embedding model is, and how a user points at it."""
import json
import os

import pytest

import pipeline.model_locator as ml
from config.settings import EMBEDDING_DIM, EMBEDDING_MODEL, load_env_file


def fake_model(folder, model_type="qwen3", hidden=EMBEDDING_DIM, tokenizer=True, modules=True, shards=2,
               missing_shard=False):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.json").write_text(json.dumps({"model_type": model_type, "hidden_size": hidden}))
    if tokenizer:
        (folder / "tokenizer.json").write_text("{}")
    if modules:
        (folder / "modules.json").write_text("[]")
    names = [f"model-0000{i}-of-0000{shards}.safetensors" for i in range(1, shards + 1)]
    (folder / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {f"w{i}": n for i, n in enumerate(names)}}))
    for n in names[:-1] if missing_shard else names:
        (folder / n).write_bytes(b"x")
    return folder


def fake_hf_cache(hub, repo=EMBEDDING_MODEL, **kw):
    base = hub / f"models--{repo.replace('/', '--')}"
    snap = fake_model(base / "snapshots" / "abc123", **kw)
    (base / "refs").mkdir(parents=True)
    (base / "refs" / "main").write_text("abc123")
    return base, snap


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(ml, "EMBEDDING_MODEL_PATH", None)
    return tmp_path


def test_a_good_folder_has_no_problems(tmp_path):
    assert ml.check_model_dir(fake_model(tmp_path / "m")) == []


@pytest.mark.parametrize("kw, expect", [
    ({"tokenizer": False}, "tokenizer.json"),
    ({"modules": False}, "modules.json"),
    ({"missing_shard": True}, "model-00002-of-00002.safetensors"),
    ({"model_type": "xlm-roberta"}, "model_type"),
    ({"hidden": 1024}, "hidden_size is 1024"),
])
def test_problems_name_what_is_wrong(tmp_path, kw, expect):
    problems = ml.check_model_dir(fake_model(tmp_path / "m", **kw))
    assert problems and any(expect in p for p in problems)


def test_parent_folder_is_explained(tmp_path):
    fake_model(tmp_path / "parent" / "model")
    assert "not its parent" in ml.check_model_dir(tmp_path / "parent")[0]


def test_resolution_order_path_then_cache_then_missing(env, monkeypatch):
    assert ml.resolve().origin == "missing"
    assert ml.model_source() == EMBEDDING_MODEL  # falls back to the repo id (downloads on first use)

    _, snap = fake_hf_cache(env / "hub")
    r = ml.resolve()
    assert (r.origin, r.path, r.ok) == ("hf-cache", snap, True)
    assert ml.model_source() == str(snap)

    own = fake_model(env / "elsewhere" / "qwen")
    monkeypatch.setattr(ml, "EMBEDDING_MODEL_PATH", own)
    r = ml.resolve()
    assert (r.origin, r.path, r.ok) == ("EMBEDDING_MODEL_PATH", own.resolve(), True)


def test_a_broken_model_path_fails_loudly(env, monkeypatch):
    monkeypatch.setattr(ml, "EMBEDDING_MODEL_PATH", fake_model(env / "bad", tokenizer=False))
    with pytest.raises(RuntimeError, match="tokenizer.json"):
        ml.model_source()


def test_hf_repo_folder_is_accepted_as_a_path(env):
    base, snap = fake_hf_cache(env / "hub")
    assert ml.normalise_folder(base) == snap.resolve()


def test_use_saves_the_path_and_keeps_other_settings(env, monkeypatch):
    env_file = env / ".env"
    env_file.write_text("# my settings\nNUM_WORKERS=3\nEMBEDDING_MODEL_PATH=/old/place\n")
    monkeypatch.setattr(ml, "ENV_FILE", env_file)
    monkeypatch.delenv("EMBEDDING_MODEL_PATH", raising=False)
    model = fake_model(env / "qwen")
    assert ml.cmd_use(str(model)) == 0
    text = env_file.read_text()
    assert "# my settings" in text and "NUM_WORKERS=3" in text
    assert f"EMBEDDING_MODEL_PATH={model.resolve()}" in text and "/old/place" not in text


def test_use_refuses_a_wrong_folder_and_writes_nothing(env, monkeypatch):
    env_file = env / ".env"
    monkeypatch.setattr(ml, "ENV_FILE", env_file)
    monkeypatch.setattr(ml, "save_setting", lambda *a, **k: pytest.fail("must not save"))
    assert ml.cmd_use(str(fake_model(env / "small", hidden=1024))) == 2
    assert not env_file.exists()


def test_env_file_loads_and_real_environment_wins(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('# comment\n\nexport A_TEST_KEY="quoted value"\nB_TEST_KEY=from-file\nnot a setting\n')
    monkeypatch.delenv("A_TEST_KEY", raising=False)
    monkeypatch.setenv("B_TEST_KEY", "from-env")
    loaded = load_env_file(f)
    assert os.environ["A_TEST_KEY"] == "quoted value" and os.environ["B_TEST_KEY"] == "from-env"
    assert loaded == {"A_TEST_KEY": "quoted value"}
    monkeypatch.delenv("A_TEST_KEY")


def test_locate_lists_cache_and_folder_copies(env, monkeypatch):
    _, snap = fake_hf_cache(env / "hub")
    downloads = env / "Downloads"
    fake_model(downloads / "Qwen3-Embedding-8B")
    fake_model(downloads / "half-done", missing_shard=True)
    monkeypatch.setattr(ml, "_search_roots", lambda: [downloads])
    found = {f["path"]: f for f in ml.locate()}
    assert str(snap) in found and found[str(snap)]["where"] == "hf-cache"
    assert not found[str(downloads / "Qwen3-Embedding-8B")]["problems"]
    assert found[str(downloads / "half-done")]["problems"]


def test_token_counter_reads_a_local_tokenizer(env, monkeypatch):
    from tokenizers import Tokenizer, models, pre_tokenizers

    import pipeline.chunker as chunker

    model = fake_model(env / "qwen")
    tok = Tokenizer(models.WordLevel({"[UNK]": 0, "revenue": 1, "grew": 2}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.save(str(model / "tokenizer.json"))
    monkeypatch.setattr(ml, "EMBEDDING_MODEL_PATH", model)
    chunker.token_counter.cache_clear()  # built once per process; other tests may have built it already
    try:
        count = chunker.token_counter()
        assert count("revenue grew fast") == 3
    finally:
        chunker.token_counter.cache_clear()
