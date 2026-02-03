#!/usr/bin/env python
import asyncio
import websockets

async def test():
    print("Testing TTS WebSocket...")
    try:
        async with websockets.connect("ws://41.138.66.130:17120/tts/stream", open_timeout=5) as ws:
            print("TTS Connected!")
            # Your TTS sends ready message
            msg = await asyncio.wait_for(ws.recv(), timeout=3)
            print(f"TTS Response: {msg}")
    except Exception as e:
        print(f"TTS Error: {type(e).__name__}: {e}")

    print()
    print("Testing STT WebSocket...")
    try:
        async with websockets.connect("ws://41.138.66.130:17152/stream", open_timeout=5) as ws:
            print("STT Connected!")
    except Exception as e:
        print(f"STT Error: {type(e).__name__}: {e}")

if __name__ == "__main__":
    asyncio.run(test())
