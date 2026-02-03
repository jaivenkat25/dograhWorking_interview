#
# Copyright (c) 2024–2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Custom TTS Service implementation using WebSocket or HTTP streaming.

This service connects to self-hosted TTS endpoints. Supports both WebSocket
and HTTP-based TTS servers.

Compatible with:
- Coqui TTS Server
- XTTS Server
- StyleTTS2 Server
- Piper TTS
- Any custom TTS with WebSocket support

Expected WebSocket Protocol:
1. Client connects to ws://host:port/path
2. Client sends JSON config: {"type": "config", "model": "...", "voice": "...", "sample_rate": 48000}
3. Client sends synthesis request: {"type": "synthesize", "text": "Hello world", "context_id": "..."}
4. Server sends audio chunks:
   - Audio: {"type": "audio", "audio": "<base64_encoded_pcm>", "context_id": "..."}
   - Alignment (optional): {"type": "alignment", "data": {"words": [{"word": "hello", "start": 0}]}}
   - Final: {"type": "final", "context_id": "..."}
   - Error: {"type": "error", "message": "..."}
"""

import asyncio
import base64
import json
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from loguru import logger
from pydantic import BaseModel

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    StartFrame,
    StartInterruptionFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.tts_service import AudioContextWordTTSService
from pipecat.transcriptions.language import Language
from pipecat.utils.tracing.service_decorators import traced_tts

try:
    import websockets
    from websockets.asyncio.client import connect as websocket_connect
    from websockets.protocol import State
except ModuleNotFoundError as e:
    logger.error(f"Exception: {e}")
    logger.error("In order to use Custom TTS, you need to `pip install websockets`.")
    raise Exception(f"Missing module: {e}")


def calculate_word_times(
    alignment_info: Dict[str, Any], cumulative_time: float
) -> List[Tuple[str, float]]:
    """Calculate word timestamps from alignment information.

    Args:
        alignment_info: Word alignment data from Custom API.
        cumulative_time: Base time offset for this chunk.

    Returns:
        List of (word, timestamp) tuples.
    """
    words_data = alignment_info.get("words", [])
    word_times = []

    for word_info in words_data:
        word = word_info.get("word", "")
        start_time_ms = word_info.get("start", 0)
        start_time_seconds = cumulative_time + (start_time_ms / 1000.0)
        word_times.append((word, start_time_seconds))

    return word_times


class CustomTTSService(AudioContextWordTTSService):
    """Custom self-hosted WebSocket-based TTS service with word timestamps.

    This service provides real-time text-to-speech using your self-hosted TTS API.
    Supports word-level timestamps and audio streaming.
    
    Your TTS server should:
    1. Accept WebSocket connections
    2. Receive text synthesis requests as JSON
    3. Return audio as base64-encoded PCM16 chunks
    
    Example server response format:
        {"type": "audio", "audio": "<base64_pcm>", "context_id": "123"}
        {"type": "final", "context_id": "123"}
    """

    class InputParams(BaseModel):
        """Input parameters for Custom TTS configuration.

        Parameters:
            language: Language to use for synthesis.
            speed: Speech speed control (0.5 to 2.0).
            pitch: Voice pitch control (-1.0 to 1.0).
            volume: Volume control (0.0 to 1.0).
        """

        language: Optional[Language] = None
        speed: Optional[float] = 1.0
        pitch: Optional[float] = 0.0
        volume: Optional[float] = 1.0

    def __init__(
        self,
        *,
        api_key: str = "",
        voice: str = "default",
        model: str = "default",
        base_url: str = "ws://localhost:9000",
        ws_path: str = "",
        sample_rate: Optional[int] = 48000,
        params: Optional[InputParams] = None,
        aggregate_sentences: Optional[bool] = True,
        send_config: bool = False,
        **kwargs,
    ):
        """Initialize Custom TTS service.

        Args:
            api_key: API key for authentication (optional, use "" if not required).
            voice: Voice identifier to use.
            model: TTS model to use.
            base_url: WebSocket base URL for your TTS service (e.g., "ws://gpu-host:9000").
            ws_path: WebSocket path for TTS streaming (e.g., "/stream", "/v1/tts", etc.).
            sample_rate: Output audio sample rate in Hz. Defaults to 48000.
            params: Additional input parameters for voice customization.
            aggregate_sentences: Whether to aggregate sentences before synthesis.
            send_config: Whether to send initial config message. Set to False for servers
                         that send "ready" immediately without expecting config.
            **kwargs: Additional arguments passed to the parent service.
        """
        super().__init__(
            aggregate_sentences=aggregate_sentences,
            push_text_frames=False,
            push_stop_frames=True,
            pause_frame_processing=False,
            sample_rate=sample_rate,
            **kwargs,
        )

        params = params or CustomTTSService.InputParams()

        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._send_config = send_config
        # Only append ws_path if it's explicitly provided (non-empty)
        # This allows base_url to contain the full path (e.g., ws://host:port/stream)
        if ws_path:
            self._ws_path = ws_path if ws_path.startswith("/") else f"/{ws_path}"
        else:
            # Check if base_url already contains a path (more than just ws://host:port)
            from urllib.parse import urlparse
            parsed = urlparse(self._base_url)
            if parsed.path and parsed.path != "/":
                # base_url already has a path, don't add anything
                self._ws_path = ""
            else:
                # No path in base_url, use default /stream endpoint
                self._ws_path = "/stream"
        self._voice = voice
        self._model = model
        self._settings = {
            "language": params.language.value if params.language else "en",
            "speed": params.speed,
            "pitch": params.pitch,
            "volume": params.volume,
        }

        self.set_model_name(model)
        super().set_voice(voice)

        # WebSocket connection
        self._websocket = None
        self._receive_task = None
        self._keepalive_task = None

        # State management
        self._started = False
        self._cumulative_time = 0
        self._accumulated_text = ""
        self._context_id = None
        self._start_metadata = None
        
        logger.info(f"Custom TTS service initialized with base_url={base_url}, model={model}, voice={voice}")

    def can_generate_metrics(self) -> bool:
        """Check if this service can generate processing metrics."""
        return True

    async def set_model(self, model: str):
        """Set the TTS model."""
        self._model = model
        self.set_model_name(model)

    async def set_voice(self, voice: str):
        """Set the voice for synthesis."""
        self._voice = voice
        super().set_voice(voice)

    async def set_language(self, language: Language):
        """Set the language for synthesis."""
        self._settings["language"] = language.value

    async def _connect_websocket(self):
        """Establish the websocket connection to Custom TTS service."""
        try:
            url = f"{self._base_url}{self._ws_path}"
            headers = {"Content-Type": "application/json"}
            
            # Add authorization header if API key is provided
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"

            logger.debug(f"Connecting to Custom TTS WebSocket at {url}")
            self._websocket = await websocket_connect(url, additional_headers=headers)

            # Only send config if the server expects it
            # Some simple TTS servers (like LuxTTS) send "ready" immediately without config
            if self._send_config:
                config_msg = {
                    "type": "config",
                    "model": self._model,
                    "voice": self._voice,
                    "sample_rate": self.sample_rate,
                    "settings": self._settings,
                }

                # Add workflow_run_id if available from StartFrame metadata
                if self._start_metadata and "workflow_run_id" in self._start_metadata:
                    config_msg["correlation_id"] = self._start_metadata["workflow_run_id"]

                await self._websocket.send(json.dumps(config_msg))
            
            logger.info(f"Connected to Custom TTS service")

        except Exception as e:
            logger.error(f"Failed to connect to Custom TTS service: {e}")
            raise

        except Exception as e:
            logger.error(f"Failed to connect to Custom TTS service: {e}")
            raise

    async def _disconnect_websocket(self):
        """Close the websocket connection to Custom TTS service."""
        try:
            if self._websocket:
                await self._websocket.close()
                self._websocket = None

            logger.info("Disconnected from Custom TTS service")
        except Exception as e:
            logger.error(f"Error disconnecting from Custom TTS service: {e}")

    async def _connect(self):
        """Connect to the Custom TTS service with full initialization."""
        await self._connect_websocket()

        if self._websocket and not self._receive_task:
            self._receive_task = self.create_task(self._receive_task_handler(self._report_error))

        if self._websocket and not self._keepalive_task:
            self._keepalive_task = self.create_task(self._keepalive_task_handler())

    async def _disconnect(self):
        """Disconnect from Custom TTS service and clean up tasks."""
        logger.debug(f"{self}: disconnecting")

        if self._receive_task:
            await self.cancel_task(self._receive_task)
            self._receive_task = None

        if self._keepalive_task:
            await self.cancel_task(self._keepalive_task)
            self._keepalive_task = None

        await self._disconnect_websocket()

    def _get_websocket(self):
        """Get the WebSocket connection."""
        if self._websocket:
            return self._websocket
        raise Exception("Websocket not connected")

    async def _report_error(self, frame: ErrorFrame):
        """Report an error to the pipeline."""
        await self.push_frame(frame, FrameDirection.UPSTREAM)

    async def _receive_messages(self):
        async for message in self._get_websocket():

            # 🔴 GPU sends RAW AUDIO BYTES
            if isinstance(message, (bytes, bytearray)):
                await self.stop_ttfb_metrics()
                frame = TTSAudioRawFrame(
                    message,
                    self.sample_rate,
                    1
                )
                if self._context_id:
                    await self.append_to_audio_context(self._context_id, frame)
                continue

            # JSON control messages
            msg = json.loads(message)
            msg_type = msg.get("type")

            if msg_type == "tts_started":
                await self.push_frame(TTSStartedFrame())

            elif msg_type == "tts_ended":
                await self.push_frame(TTSStoppedFrame())
                if self._context_id:
                    await self.remove_audio_context(self._context_id)
                    self._context_id = None


    async def _keepalive_task_handler(self):
        """Send periodic keepalive messages to maintain WebSocket connection."""
        KEEPALIVE_SLEEP = 10
        while True:
            await asyncio.sleep(KEEPALIVE_SLEEP)
            try:
                if self._websocket and self._websocket.state == State.OPEN:
                    keepalive_msg = {
                        "type": "keepalive",
                        "context_id": self._context_id,
                    }
                    await self._websocket.send(json.dumps(keepalive_msg))
                    logger.trace(f"Sent keepalive for context {self._context_id}")
            except websockets.ConnectionClosed as e:
                logger.warning(f"Custom TTS keepalive error: {e}")
                break
            except Exception as e:
                logger.error(f"Unexpected keepalive error: {e}")

    async def _send_text(self, text: str):
        await self._get_websocket().send(json.dumps({
            "type": "speak",
            "text": text,
            "userid": "dograh"
        }))

    @traced_tts
    async def run_tts(self, text: str) -> AsyncGenerator[Frame, None]:
        """Generate speech from text.

        Args:
            text: The text to synthesize.

        Yields:
            TTSAudioRawFrame: Audio frames containing synthesized speech.
        """
        logger.debug(f"Synthesizing text: {text[:50]}...")

        try:
            await self.start_ttfb_metrics()

            # Create a unique context ID for this synthesis
            self._context_id = str(uuid.uuid4())

            # Create audio context for this synthesis
            await self.create_audio_context(self._context_id)

            # Reset state for new synthesis
            self._cumulative_time = 0
            self.reset_word_timestamps()

            # Send the text for synthesis
            await self._send_text(text)

            # Wait for audio context to complete (audio comes via _receive_messages)
            await self.wait_for_audio_context(self._context_id)

        except Exception as e:
            logger.error(f"Error during TTS synthesis: {e}")
            await self.stop_all_metrics()
            self._context_id = None
            raise
        
        return
        yield  # Make this a generator

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        """Process a frame."""
        if isinstance(frame, StartFrame):
            self._start_metadata = frame.metadata
            await self._connect()

        elif isinstance(frame, StartInterruptionFrame):
            # Cancel current synthesis
            if self._context_id:
                await self.interrupt_audio_context(self._context_id)
                self._context_id = None

        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._disconnect()

        await super().process_frame(frame, direction)
