import asyncio
import websockets

async def test():
    # Test TTS - port 17120 -> 9000, endpoint /tts/stream
    try:
        print('Testing TTS at ws://41.138.66.130:17120/tts/stream...')
        async with websockets.connect('ws://41.138.66.130:17120/tts/stream', open_timeout=5) as ws:
            print('TTS Connected OK!')
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=3)
                print(f'TTS Response: {msg}')
            except asyncio.TimeoutError:
                print('TTS: No immediate response (OK for some servers)')
    except Exception as e:
        print(f'TTS Error: {type(e).__name__}: {e}')
    
    # Test STT - port 17152 -> 9100, endpoint /stream
    try:
        print('Testing STT at ws://41.138.66.130:17152/stream...')
        async with websockets.connect('ws://41.138.66.130:17152/stream', open_timeout=5) as ws:
            print('STT Connected OK!')
    except Exception as e:
        print(f'STT Error: {type(e).__name__}: {e}')

asyncio.run(test())
