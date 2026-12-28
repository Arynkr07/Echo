"""Quick connectivity check for the extension WebSocket server on port 3001."""
import asyncio
import json
import time
import websockets


async def test():
    meeting_id = f"test-ws-{int(time.time())}"
    uri = "ws://localhost:3001"

    async with websockets.connect(uri) as ws:
        print(f"Connected to {uri}")

        await ws.send(json.dumps({
            "type": "meeting_start",
            "meetingId": meeting_id,
            "tabUrl": "https://meet.google.com/abc-defg-hij",
            "userId": "anonymous",
        }))
        print("Server:", await ws.recv())

        await ws.send(json.dumps({
            "type": "meeting_end",
            "meetingId": meeting_id,
        }))
        print("Server:", await ws.recv())


if __name__ == "__main__":
    asyncio.run(test())
