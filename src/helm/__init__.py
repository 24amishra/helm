"""HELM. Third-party telemetry is switched off as early as possible: before any
dependency (mem0, Hugging Face) can be imported anywhere in this process."""
import os as _os

_os.environ["MEM0_TELEMETRY"] = "False"
_os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
