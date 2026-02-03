"""
Whisper STT WebSocket Server for Dograh Integration
====================================================
This server wraps your Whisper model and exposes a WebSocket API
compatible with Dograh's CustomSTTService.

Requirements:
    pip install fastapi uvicorn websockets faster-whisper numpy

Usage:
    python whisper_stt_server.py

The server will run on port 9100 by default.
"""

import asyncio
import json
import os
import struct
import tempfile
import wave
from typing import Optional

import numpy as np
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from faster_whisper import WhisperModel

# ============================================================
# CONFIGURATION - MODIFY THESE VALUES
# ============================================================
HOST = os.getenv("STT_HOST", "0.0.0.0")
PORT = int(os.getenv("STT_PORT", "9100"))

# Whisper model configuration
# Options: "tiny", "base", "small", "medium", "large-v2", "large-v3"
WHISPER_MODEL_SIZE = os.getenv("WHISPER_MODEL_SIZE", "base")

# Device: "cuda" for GPU, "cpu" for CPU
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cuda")

# Compute type: "float16" for GPU, "int8" for CPU, "float32" for accuracy
WHISPER_COMPUTE_TYPE = os.getenv("WHISPER_COMPUTE_TYPE", "float16")

# VAD (Voice Activity Detection) settings
VAD_ENABLED = os.getenv("VAD_ENABLED", "true").lower() == "true"

# Silence detection for end-of-speech (in seconds)
SILENCE_THRESHOLD = float(os.getenv("SILENCE_THRESHOLD", "0.5"))

# Minimum audio length to process (in seconds)
MIN_AUDIO_LENGTH = float(os.getenv("MIN_AUDIO_LENGTH", "0.3"))

# ============================================================
# APPLICATION
# ============================================================
app = FastAPI(title="Whisper STT Server", version="1.0.0")

# Global model instance (loaded once at startup)
whisper_model: Optional[WhisperModel] = None


@app.on_event("startup")
async def load_model():
    """Load Whisper model at startup."""
    global whisper_model
    print(f"Loading Whisper model: {WHISPER_MODEL_SIZE} on {WHISPER_DEVICE}...")
    whisper_model = WhisperModel(
        WHISPER_MODEL_SIZE,
        device=WHISPER_DEVICE,
        compute_type=WHISPER_COMPUTE_TYPE,
    )
    print("Whisper model loaded successfully!")


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy", "model": WHISPER_MODEL_SIZE, "device": WHISPER_DEVICE}


async def _websocket_stt_handler(websocket: WebSocket):
    """
    Internal handler for STT WebSocket connections.
    
    Protocol:
    1. Client sends config: {"type": "config", "model": "...", "language": "en", "sample_rate": 16000}
    2. Client streams binary audio (PCM16 mono)
    3. Server sends transcriptions: {"type": "transcription", "text": "...", "is_final": true/false}
    4. Client sends: {"type": "end_of_stream"} when done
    """
    await websocket.accept()
    
    # Default configuration
    config = {
        "language": "en",
        "sample_rate": 16000,
        "interim_results": True,
        "vad_events": False,
    }
    
    audio_buffer = bytearray()
    last_transcript = ""
    is_speech_active = False
    silence_frames = 0
    
    try:
        while True:
            message = await websocket.receive()
            
            if message["type"] == "websocket.disconnect":
                break
            
            # Handle text messages (JSON)
            if "text" in message:
                try:
                    data = json.loads(message["text"])
                    msg_type = data.get("type", "")
                    
                    if msg_type == "config":
                        # Update configuration
                        config["language"] = data.get("language", config["language"])
                        config["sample_rate"] = data.get("sample_rate", config["sample_rate"])
                        config["interim_results"] = data.get("interim_results", True)
                        config["vad_events"] = data.get("vad_events", False)
                        
                        await websocket.send_json({"type": "ready"})
                        print(f"STT configured: {config}")
                        
                    elif msg_type == "end_of_stream":
                        # Process any remaining audio
                        if len(audio_buffer) > 0:
                            transcript = await transcribe_audio(
                                bytes(audio_buffer),
                                config["sample_rate"],
                                config["language"]
                            )
                            if transcript:
                                await websocket.send_json({
                                    "type": "transcription",
                                    "text": transcript,
                                    "is_final": True,
                                    "confidence": 0.95,
                                })
                        break
                        
                    elif msg_type == "keepalive":
                        pass  # Just acknowledge keepalive
                        
                except json.JSONDecodeError:
                    pass
            
            # Handle binary messages (audio)
            elif "bytes" in message:
                audio_data = message["bytes"]
                audio_buffer.extend(audio_data)
                
                # Calculate audio duration
                bytes_per_sample = 2  # PCM16
                samples = len(audio_buffer) // bytes_per_sample
                duration = samples / config["sample_rate"]
                
                # Process audio when we have enough data
                if duration >= MIN_AUDIO_LENGTH:
                    # Detect silence for VAD
                    audio_array = np.frombuffer(bytes(audio_buffer), dtype=np.int16)
                    rms = np.sqrt(np.mean(audio_array.astype(np.float32) ** 2))
                    
                    # Simple VAD based on RMS
                    if rms > 500:  # Speech detected
                        if not is_speech_active and config["vad_events"]:
                            await websocket.send_json({"type": "speech_started"})
                            is_speech_active = True
                        silence_frames = 0
                    else:
                        silence_frames += 1
                    
                    # Check for end of speech (silence)
                    silence_duration = (silence_frames * len(audio_data) / bytes_per_sample) / config["sample_rate"]
                    
                    # Transcribe when we have speech followed by silence, or enough audio
                    should_transcribe = (
                        (is_speech_active and silence_duration > SILENCE_THRESHOLD) or
                        duration > 3.0  # Max chunk duration
                    )
                    
                    if should_transcribe and len(audio_buffer) > 0:
                        transcript = await transcribe_audio(
                            bytes(audio_buffer),
                            config["sample_rate"],
                            config["language"]
                        )
                        
                        if transcript and transcript != last_transcript:
                            is_final = silence_duration > SILENCE_THRESHOLD
                            await websocket.send_json({
                                "type": "transcription",
                                "text": transcript,
                                "is_final": is_final,
                                "confidence": 0.95,
                                "language": config["language"],
                            })
                            
                            if is_final:
                                last_transcript = ""
                                audio_buffer.clear()
                                
                                if config["vad_events"] and is_speech_active:
                                    await websocket.send_json({"type": "speech_ended"})
                                    is_speech_active = False
                            else:
                                last_transcript = transcript
                                
    except WebSocketDisconnect:
        print("STT client disconnected")
    except Exception as e:
        print(f"STT WebSocket error: {e}")
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except:
            pass


@app.websocket("/stream")
async def websocket_stt(websocket: WebSocket):
    """Primary STT WebSocket endpoint at /stream"""
    await _websocket_stt_handler(websocket)


@app.websocket("/stt/stream")
async def websocket_stt_alt(websocket: WebSocket):
    """Alternative STT WebSocket endpoint at /stt/stream for compatibility."""
    await _websocket_stt_handler(websocket)


async def transcribe_audio(audio_bytes: bytes, sample_rate: int, language: str) -> str:
    """
    Transcribe audio using Whisper.
    
    Args:
        audio_bytes: Raw PCM16 audio bytes
        sample_rate: Sample rate of the audio
        language: Language code for transcription
    
    Returns:
        Transcribed text
    """
    if whisper_model is None:
        return ""
    
    # Convert bytes to numpy array
    audio_array = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    
    # Run transcription in thread pool to avoid blocking
    loop = asyncio.get_event_loop()
    
    def transcribe():
        segments, info = whisper_model.transcribe(
            audio_array,
            language=language if language != "multi" else None,
            beam_size=5,
            vad_filter=VAD_ENABLED,
            vad_parameters=dict(
                min_silence_duration_ms=500,
                speech_pad_ms=200,
            ),
        )
        return " ".join([segment.text.strip() for segment in segments])
    
    transcript = await loop.run_in_executor(None, transcribe)
    return transcript.strip()


if __name__ == "__main__":
    print(f"""
╔══════════════════════════════════════════════════════════════╗
║          Whisper STT Server for Dograh Integration           ║
╠══════════════════════════════════════════════════════════════╣
║  Model: {WHISPER_MODEL_SIZE:<15}  Device: {WHISPER_DEVICE:<20}  ║
║  Host:  {HOST:<15}  Port:   {PORT:<20}  ║
╚══════════════════════════════════════════════════════════════╝
    """)
    uvicorn.run(app, host=HOST, port=PORT)
