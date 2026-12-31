"""Optional chat projections and stream readers. No client, transport or model is created here."""

from .agui import AGUIError, abridge_agui, bridge_agui
from .messages import anthropic_messages, gemini_contents, openai_messages
from .providers import (
    astream_anthropic,
    astream_gemini,
    astream_openai,
    stream_anthropic,
    stream_gemini,
    stream_openai,
)
from .sse import SSEEvent, aiter_sse, iter_sse

__all__ = [
    "AGUIError",
    "SSEEvent",
    "abridge_agui",
    "aiter_sse",
    "anthropic_messages",
    "astream_anthropic",
    "astream_gemini",
    "astream_openai",
    "bridge_agui",
    "gemini_contents",
    "iter_sse",
    "openai_messages",
    "stream_anthropic",
    "stream_gemini",
    "stream_openai",
]
