#
# Copyright (c) 2024–2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Custom LLM Service implementation using OpenAI-compatible interface.

This service connects to self-hosted LLM endpoints that expose an OpenAI-compatible API.
Compatible with:
- vLLM (https://github.com/vllm-project/vllm)
- text-generation-inference (https://github.com/huggingface/text-generation-inference)
- llama.cpp with OpenAI-compatible server
- Ollama with OpenAI-compatible mode
- LocalAI
- Any other OpenAI-compatible API endpoint
"""

from typing import Any, Dict, Optional

from loguru import logger

from pipecat.frames.frames import ErrorFrame, Frame, StartFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.openai.base_llm import OpenAILLMInvocationParams
from pipecat.services.openai.llm import OpenAILLMService


class CustomLLMService(OpenAILLMService):
    """A custom LLM service for self-hosted models using OpenAI-compatible interface.

    This service extends OpenAILLMService to connect to your self-hosted LLM endpoint.
    It expects the endpoint to be OpenAI-compatible (accepting /v1/chat/completions).
    
    Common self-hosted LLM servers that work:
    - vLLM: `python -m vllm.entrypoints.openai.api_server --model your-model`
    - TGI: `text-generation-launcher --model your-model --port 8000`
    - llama.cpp: `./server -m model.gguf --port 8000`
    - Ollama: Automatically compatible at port 11434
    
    Example usage:
        service = CustomLLMService(
            base_url="http://your-gpu-host:8000/v1",
            api_key="your-api-key",  # or "not-needed" if no auth
            model="your-model-name"
        )
    """

    def __init__(
        self,
        *,
        api_key: str = "not-needed",
        base_url: str = "http://localhost:8000/v1",
        model: str = "default",
        **kwargs,
    ):
        """Initialize Custom LLM service.

        Args:
            api_key: API key for authentication (use "not-needed" if no auth required).
            base_url: The base URL for your LLM API. Should include /v1 if needed.
                     Examples:
                     - vLLM: "http://gpu-host:8000/v1"
                     - Ollama: "http://localhost:11434/v1"
                     - TGI: "http://gpu-host:8080/v1"
            model: The model name/identifier to use.
            **kwargs: Additional keyword arguments passed to OpenAILLMService.
        """
        # Ensure base_url ends properly for OpenAI-compatible API
        if not base_url.endswith("/v1") and "/v1" not in base_url:
            base_url = f"{base_url.rstrip('/')}/v1"
        
        super().__init__(api_key=api_key, base_url=base_url, model=model, **kwargs)
        self._start_metadata = None
        
        logger.info(f"Custom LLM service initialized with base_url={base_url}, model={model}")

    def create_client(self, api_key=None, base_url=None, **kwargs):
        """Create OpenAI-compatible client for Custom LLM API endpoint.

        Args:
            api_key: API key for authentication. If None, uses instance api_key.
            base_url: Base URL for the API. If None, uses instance base_url.
            **kwargs: Additional arguments passed to the client constructor.

        Returns:
            An OpenAI-compatible client configured for your custom API.
        """
        logger.debug(f"Creating Custom LLM client with base URL: {base_url or self._base_url}")
        return super().create_client(api_key, base_url, **kwargs)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        """Process a frame from the LLM user message."""
        if isinstance(frame, StartFrame):
            self._start_metadata = frame.metadata

        await super().process_frame(frame, direction)

    def build_chat_completion_params(self, params_from_context: OpenAILLMInvocationParams) -> Dict:
        """Build parameters for chat completion request with workflow_run_id.

        Overrides the base method to include workflow_run_id from StartFrame metadata
        for tracking usage per correlation ID.

        Args:
            params_from_context: Parameters from the LLM context

        Returns:
            Dictionary of parameters for the chat completion request
        """
        # Get base parameters from parent class
        params = super().build_chat_completion_params(params_from_context)

        # Add workflow_run_id to metadata if available from StartFrame metadata
        if self._start_metadata and "workflow_run_id" in self._start_metadata:
            if "metadata" not in params:
                params["metadata"] = {}
            params["metadata"]["correlation_id"] = str(self._start_metadata["workflow_run_id"])

        return params

    async def get_chat_completions(self, params: Dict) -> Optional[Any]:
        """Override to handle custom service errors gracefully.

        Args:
            params: Parameters for the chat completion request

        Returns:
            The chat completion response

        Raises:
            Pushes a fatal ErrorFrame for critical errors
        """
        try:
            return await super().get_chat_completions(params)
        except Exception as e:
            error_str = str(e)
            logger.error(f"Custom LLM service error: {error_str}")
            
            # Check for connection errors
            if "Connection" in error_str or "timeout" in error_str.lower():
                error_msg = f"Custom LLM service connection error: {error_str}"
                await self.push_frame(
                    ErrorFrame(error=error_msg, fatal=True), direction=FrameDirection.UPSTREAM
                )
                return
            
            # Re-raise the exception for normal error handling
            raise
