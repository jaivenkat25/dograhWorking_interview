#
# Copyright (c) 2024–2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#hehe

"""Custom STT Service implementation using WebSocket streaming.

This service connects to self-hosted STT endpoints that use WebSocket for real-time
audio streaming and transcription.

Compatible with:
- faster-whisper with WebSocket server
- Whisper streaming servers
- Custom STT APIs with WebSocket support
- Vosk Server
- Any WebSocket-based STT service

Expected WebSocket Protocol:
1. Client connects to ws://host:port/path
2. Client sends JSON config: {"type": "config", "model": "...", "language": "...", "sample_rate": 16000}
3. Client streams audio as binary PCM16 frames
4. Server sends JSON responses:
   - Transcription: {"type": "transcription", "text": "...", "is_final": true/false, "confidence": 0.95}
   - VAD events: {"type": "speech_started"}, {"type": "speech_ended"}
   - Errors: {"type": "error", "message": "..."}
5. Client sends {"type": "end_of_stream"} when done
"""

import asyncio
import json
import time
from typing import AsyncGenerator, Awaitable, Callable, Dict, Optional

from loguru import logger

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InterimTranscriptionFrame,
    MetricsFrame,
    StartFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import STTUsageMetricsData
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_service import STTService
from pipecat.services.websocket_service import WebsocketService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601
from pipecat.utils.tracing.service_decorators import traced_stt

try:
    import websockets
    from websockets.asyncio.client import connect as websocket_connect
    from websockets.protocol import State
except ModuleNotFoundError as e:
    logger.error(f"Exception: {e}")
    logger.error("In order to use Custom STT, you need to `pip install websockets`.")
    raise Exception(f"Missing module: {e}")


class CustomSTTService(STTService, WebsocketService):
    """Custom self-hosted speech-to-text service using WebSocket streaming.

    This service provides real-time speech recognition using your self-hosted STT API.
    Supports streaming transcription, interim results, and VAD events.
    
    Your STT server should:
    1. Accept WebSocket connections
    2. Receive binary audio frames (PCM16, mono)
    3. Return JSON transcription messages
    
    Example server response format:
        {"type": "transcription", "text": "hello world", "is_final": true, "confidence": 0.95}
    """

    def __init__(
        self,
        *,
        api_key: str = "",
        base_url: str = "ws://localhost:9100",
        ws_path: str = "",
        model: str = "default",
        language: Language = Language.EN,
        sample_rate: Optional[int] = None,
        interim_results: bool = True,
        vad_events: bool = False,
        send_config: bool = False,
        **kwargs,
    ):
        """Initialize Custom STT service.

        Args:
            api_key: API key for authentication (optional, use "" if not required).
            base_url: WebSocket base URL for your STT service (e.g., "ws://gpu-host:9100").
            ws_path: WebSocket path for STT streaming (e.g., "/stream", "/v1/stt", etc.).
            model: STT model to use (passed to your server in config).
            language: Language for speech recognition. Defaults to English.
            sample_rate: Audio sample rate in Hz. Defaults to None (uses pipeline default).
            interim_results: Whether to receive interim transcription results.
            vad_events: Whether to receive voice activity detection events.
            send_config: Whether to send initial config message. Set to False for servers
                         that only accept binary audio (like LuxTTS/Whisper simple servers).
            **kwargs: Additional arguments passed to the parent services.
        """
        STTService.__init__(self, sample_rate=sample_rate, **kwargs)
        WebsocketService.__init__(self, reconnect_on_error=True, **kwargs)

        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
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
        self._model = model
        self._language = language
        self._interim_results = interim_results
        self._vad_events = vad_events
        self._send_config = send_config

        self.set_model_name(model)

        self._receive_task = None
        self._keepalive_task = None

        # Session tracking for metrics
        self._session_start_time: Optional[float] = None
        self._start_metadata = None

        # Register event handlers if VAD is enabled
        if self._vad_events:
            self._register_event_handler("on_speech_started")
            self._register_event_handler("on_speech_ended")
            
        logger.info(f"Custom STT service initialized with base_url={base_url}, model={model}")

    @property
    def vad_enabled(self):
        """Check if VAD events are enabled."""
        return self._vad_events

    async def set_model(self, model: str):
        """Set the speech recognition model."""
        self._model = model
        self.set_model_name(model)

    async def set_language(self, language: Language):
        """Set the language for speech recognition."""
        self._language = language

    async def _connect_websocket(self):
        """Connect to the WebSocket endpoint."""
        try:
            url = f"{self._base_url}{self._ws_path}"
            headers = {"Content-Type": "application/json"}
            
            # Add authorization header if API key is provided
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"

            logger.debug(f"Connecting to Custom STT WebSocket at {url}")
            self._websocket = await websocket_connect(url, additional_headers=headers)

            # Only send config if the server expects it
            # Some simple STT servers (like direct Whisper) only accept binary audio
            if self._send_config:
                config_msg = {
                    "type": "config",
                    "model": self._model,
                    "language": self._language.value if hasattr(self._language, "value") else str(self._language),
                    "sample_rate": self.sample_rate,
                    "interim_results": self._interim_results,
                    "vad_events": self._vad_events,
                }

                # Add workflow_run_id if available from StartFrame metadata
                if self._start_metadata and "workflow_run_id" in self._start_metadata:
                    config_msg["correlation_id"] = self._start_metadata["workflow_run_id"]

                await self._websocket.send(json.dumps(config_msg))
            
            logger.info("Connected to Custom STT service")

        except Exception as e:
            logger.error(f"Failed to connect to Custom STT service: {e}")
            raise

    async def _disconnect_websocket(self):
        """Disconnect from the WebSocket endpoint."""
        try:
            if self._websocket:
                # Send end of stream signal
                # end_msg = {"type": "end_of_stream"}
                # try:
                    # await self._websocket.send(json.dumps(end_msg))
                # except Exception:
                    # pass  # Ignore errors when sending end signal

                await self._websocket.close()
                self._websocket = None

            logger.info("Disconnected from Custom STT service")

        except Exception as e:
            logger.error(f"Error disconnecting from Custom STT service: {e}")

    async def _reconnect_websocket(self, retry_count: int) -> bool:
        """Reconnect to the WebSocket."""
        logger.debug(f"Reconnecting to Custom STT (attempt {retry_count})")
        await self._disconnect_websocket()
        try:
            await self._connect_websocket()
            return True
        except Exception as e:
            logger.error(f"Reconnection failed: {e}")
            return False

    async def _connect(self):
        """Connect to the service."""
        await self._connect_websocket()

        # Start receive task handler from WebsocketService base class
        # if self._websocket and not self._receive_task:
        #     self._receive_task = self.create_task(self._receive_task_handler(self._report_error))
        if self._websocket and not self._receive_task:
            self._receive_task = self.create_task(self._receive_messages())

        # Start keepalive task
        # if self._websocket and not self._keepalive_task:
            # self._keepalive_task = self.create_task(self._keepalive_task_handler())

    async def _disconnect(self):
        """Disconnect from the service."""
        logger.debug(f"{self}: disconnecting")

        if self._receive_task:
            await self.cancel_task(self._receive_task)
            self._receive_task = None

        if self._keepalive_task:
            await self.cancel_task(self._keepalive_task)
            self._keepalive_task = None

        await self._disconnect_websocket()

    async def _report_error(self, frame: ErrorFrame):
        """Report an error to the pipeline."""
        await self.push_frame(frame, FrameDirection.UPSTREAM)

    async def _receive_messages(self):
        """Handle incoming WebSocket messages from Custom STT."""
        if not self._websocket:
            return

        async for message in self._websocket:
            try:
                if isinstance(message, bytes):
                    continue
                msg = json.loads(message)
                msg_type = msg.get("type")

                if msg_type == "transcription":
                    await self._handle_transcription(msg)

                elif msg_type == "speech_started":
                    await self._handle_speech_started(msg)

                elif msg_type == "speech_ended":
                    await self._handle_speech_ended(msg)

                elif msg_type == "error":
                    error_msg = msg.get("message", "Unknown error")
                    logger.error(f"Custom STT error: {error_msg}")
                    raise Exception(f"Custom STT error: {error_msg}")

                elif msg_type == "ready":
                    logger.debug("Custom STT service is ready")

            except json.JSONDecodeError as e:
                logger.error(f"Failed to decode message from Custom STT: {e}")
                raise
            except Exception as e:
                logger.error(f"Error processing Custom STT message: {e}")
                raise

    # async def _keepalive_task_handler(self):
    #     """Send periodic keepalive messages to maintain WebSocket connection."""
    #     KEEPALIVE_SLEEP = 5
    #     while True:
    #         await asyncio.sleep(KEEPALIVE_SLEEP)
    #         try:
    #             if self._websocket and self._websocket.state == State.OPEN:
    #                 keepalive_msg = {"type": "keepalive"}
    #                 await self._websocket.send(json.dumps(keepalive_msg))
    #                 logger.trace("Sent STT keepalive")
    #         except websockets.ConnectionClosed:
    #             logger.debug("Custom STT keepalive connection closed")
    #             break
    #         except Exception as e:
    #             logger.error(f"Unexpected STT keepalive error: {e}")

    @traced_stt
    async def _handle_transcription_traced(
        self,
        transcript: str,
        is_final: bool,
        language: Optional[Language] = None,
    ):
        return


    async def _handle_transcription(self, msg: Dict):
        if is_final:
            await self.stop_processing_metrics()
        """Process transcription message from Custom STT."""
        transcript = msg.get("text", "")
        is_final = msg.get("is_final", False)
        confidence = msg.get("confidence", 0.0)
        language_code = msg.get("language")

        # Parse language if provided
        language = None
        if language_code:
            try:
                language = Language(language_code)
            except ValueError:
                language = self._language

        if transcript:
            await self.stop_ttfb_metrics()

            if is_final:
                logger.debug(f"Final transcription: {transcript}")
                await self.push_frame(
                    TranscriptionFrame(
                        text=transcript,
                        user_id=self._user_id,
                        timestamp=time_now_iso8601(),
                        language=language,
                    )
                )
                # Record tracing
                await self._handle_transcription_traced(transcript, True, language)
            else:
                logger.trace(f"Interim transcription: {transcript}")
                await self.push_frame(
                    InterimTranscriptionFrame(
                        text=transcript,
                        user_id=self._user_id,
                        timestamp=time_now_iso8601(),
                        language=language,
                    )
                )

    async def _handle_speech_started(self, msg: Dict):
        """Handle speech started VAD event."""
        logger.debug("Speech started detected")
        await self.push_frame(UserStartedSpeakingFrame())
        await self._call_event_handler("on_speech_started")

    async def _handle_speech_ended(self, msg: Dict):
        """Handle speech ended VAD event."""
        logger.debug("Speech ended detected")
        await self.push_frame(UserStoppedSpeakingFrame())
        await self._call_event_handler("on_speech_ended")

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        """Process incoming frames."""
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            self._start_metadata = frame.metadata
            self._session_start_time = time.time()
            await self._connect()
        elif isinstance(frame, (EndFrame, CancelFrame)):
            # Emit metrics before disconnecting
            if self._session_start_time:
                session_duration = time.time() - self._session_start_time
                await self.push_frame(
                    MetricsFrame(
                        data=[
                            STTUsageMetricsData(
                                model=self._model,
                                audio_duration_seconds=session_duration,
                            )
                        ]
                    )
                )
            await self._disconnect()

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        """Process audio and yield transcription frames.
        
        This method is called by the base STTService to process audio data.
        For WebSocket-based STT, we send audio to the WebSocket and receive
        transcriptions via _receive_messages.
        """
        if self._websocket and self._websocket.state == State.OPEN:
            try:
                # Send raw audio bytes to the STT service
                # await self._websocket.send(audio)
                # await self.start_ttfb_metrics()
                await self.start_ttfb_metrics()
                await self._websocket.send(audio)

            except websockets.ConnectionClosed:
                logger.warning("Custom STT WebSocket closed during audio send")
            except Exception as e:
                logger.error(f"Error sending audio to Custom STT: {e}")
        
        # No frames to yield here - transcriptions come via _receive_messages
        return
        yield  # Make this a generator
