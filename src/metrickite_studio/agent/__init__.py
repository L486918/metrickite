"""MetricKite Studio Vertical Data Agent core."""

from metrickite_studio.agent.guardrails import (
    NumberBinding,
    StudioAnswer,
    TableAttachment,
    resolve_answer,
    verify_frame,
)
from metrickite_studio.agent.history import build_history
from metrickite_studio.agent.llm import ConfigurationError, configured_model
from metrickite_studio.agent.observability import (
    configure_studio_observability,
    shutdown_studio_observability,
)
from metrickite_studio.agent.runner import StudioDeps, analyze, studio_agent
from metrickite_studio.agent.tracing import TraceCapability

__all__ = [
    "ConfigurationError",
    "NumberBinding",
    "StudioAnswer",
    "StudioDeps",
    "TableAttachment",
    "TraceCapability",
    "analyze",
    "build_history",
    "configure_studio_observability",
    "configured_model",
    "resolve_answer",
    "shutdown_studio_observability",
    "studio_agent",
    "verify_frame",
]
