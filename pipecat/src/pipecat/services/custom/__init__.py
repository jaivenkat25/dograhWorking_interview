#
# Copyright (c) 2024–2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Custom self-hosted AI services for Pipecat.

This module provides support for self-hosted LLM, STT, and TTS services
running on your own GPU infrastructure. Services are expected to be:
- LLM: OpenAI-compatible API (e.g., vLLM, text-generation-inference, llama.cpp)
- STT: WebSocket-based streaming STT (e.g., Whisper, faster-whisper)
- TTS: WebSocket or HTTP-based TTS (e.g., Coqui TTS, XTTS, StyleTTS2)
"""

from pipecat.services.custom.llm import CustomLLMService
from pipecat.services.custom.stt import CustomSTTService
from pipecat.services.custom.tts import CustomTTSService

__all__ = [
    "CustomLLMService",
    "CustomSTTService",
    "CustomTTSService",
]
