"""mem0 backend for HELM's memory (open source, on this Mac).

* Storage: ~/helm/data/memory/ (vector store, history, model cache). Deleted by
  Stop & delete everything, like all activity-derived data.
* Embeddings: fastembed + BAAI/bge-small-en-v1.5 (~67 MB, ONNX, runs locally).
* Fact extraction / merging: Claude via the Anthropic API (the text HELM passes to
  `add` is already abstract: decisions, outcomes, preferences).
* mem0 telemetry is switched off before mem0 is imported.
* mem0's Anthropic adapter sends temperature/top_p, which current Claude models
  reject; `HelmAnthropicLLM` drops them.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

# Must happen before anything imports mem0: its telemetry flag is read at import time.
os.environ["MEM0_TELEMETRY"] = "False"
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIMS = 384
USER_ID = "helm-user"
_PATHY = re.compile(r"(/Users/|~/|[\w.+-]+@[\w-]+\.[\w.]+|https?://)")


def _prepare_env(mem_dir: Path) -> None:
    os.environ.setdefault("MEM0_DIR", str(mem_dir / "mem0"))     # keep mem0's own files inside data/
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(mem_dir / "models"))
    mem_dir.mkdir(parents=True, exist_ok=True)


def _register_llm() -> None:
    """Route mem0's built-in "anthropic" provider to HELM's subclass (in this process only)."""
    from mem0.configs.llms.anthropic import AnthropicConfig
    from mem0.utils.factory import LlmFactory
    LlmFactory.provider_to_class["anthropic"] = ("helm.memory_mem0.HelmAnthropicLLM", AnthropicConfig)


try:  # defined only when mem0 is installed
    from mem0.llms.anthropic import AnthropicLLM as _AnthropicLLM

    class HelmAnthropicLLM(_AnthropicLLM):
        def _get_common_params(self, **kwargs):
            params = {"max_tokens": self.config.max_tokens}   # no temperature/top_p/top_k
            params.update(kwargs)
            for k in ("temperature", "top_p", "top_k"):
                params.pop(k, None)
            return params

        def _get_supported_params(self, **kwargs):
            return self._get_common_params(**kwargs)
except Exception:  # pragma: no cover
    HelmAnthropicLLM = None  # type: ignore


def telemetry_off() -> bool:
    import mem0.memory.telemetry as t
    t.MEM0_TELEMETRY = False  # belt and braces: the client checks this flag when it's created
    return t.MEM0_TELEMETRY is False


class Mem0Backend:
    def __init__(self, cfg, hosted: bool = False):
        from .consultant import _load_dotenv
        _load_dotenv(cfg.home / ".env")
        if hosted:
            from mem0 import MemoryClient
            self.m = MemoryClient(api_key=os.environ["MEM0_API_KEY"])
            self.hosted = True
            return
        self.mem_dir = cfg.data_dir / "memory"
        _prepare_env(self.mem_dir)
        from mem0 import Memory
        if not telemetry_off():
            raise RuntimeError("mem0 telemetry could not be disabled; refusing to start memory")
        _register_llm()
        self.hosted = False
        self.m = Memory.from_config({
            # no api_key here: the Anthropic client reads ANTHROPIC_API_KEY from the environment,
            # so the key can never be echoed in a config/validation error or a log line
            "llm": {"provider": "anthropic", "config": {"model": cfg.memory_model, "max_tokens": 4000}},
            "embedder": {"provider": "fastembed", "config": {"model": EMBED_MODEL, "embedding_dims": EMBED_DIMS}},
            "vector_store": {"provider": "qdrant", "config": {
                "collection_name": "helm", "path": str(self.mem_dir / "qdrant"), "on_disk": True,
                "embedding_model_dims": EMBED_DIMS}},
            "history_db_path": str(self.mem_dir / "history.db"),
        })

    @staticmethod
    def _rows(res) -> list:
        return res.get("results", res) if isinstance(res, dict) else (res or [])

    def search(self, query: str, limit: int) -> list[str]:
        res = self.m.search(query, top_k=limit, filters={"user_id": USER_ID})
        return [r["memory"] for r in self._rows(res) if r.get("memory")]

    def add(self, text: str, metadata: dict) -> None:
        if _PATHY.search(text):
            raise ValueError("refusing to store paths, emails or URLs in memory")
        self.m.add([{"role": "user", "content": text}], user_id=USER_ID, metadata=metadata)

    def all(self) -> list[str]:
        return [r["memory"] for r in self._rows(self.m.get_all(filters={"user_id": USER_ID})) if r.get("memory")]

    def wipe(self) -> None:
        self.m.delete_all(user_id=USER_ID)
        if not self.hosted:
            shutil.rmtree(self.mem_dir / "qdrant", ignore_errors=True)
