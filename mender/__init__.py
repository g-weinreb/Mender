"""Mender: a pluggable self-fix agent for apps. See README.md."""
from .adapter import (COSMETIC, DEFAULT_LEVEL, FIXES, FULL_REBUILD, LEVELS, SETTINGS, Action, Adapter, DataTool, Finding,
                      HealthCheck, MenderConfigError, Param, Registry, parse_level)
from .engine import Mender, MenderError
from .llm import AnthropicModel, CallableModel, FakeModel, Model, ModelError
from .runner import PlainRunner

__all__ = ["Action", "Adapter", "DataTool", "Param", "Mender", "MenderError", "AnthropicModel", "CallableModel",
           "FakeModel", "Model", "ModelError", "PlainRunner", "mender_router"]


def mender_router(*args, **kwargs):
    from .api import mender_router as build  # FastAPI only needed when mounted
    return build(*args, **kwargs)
