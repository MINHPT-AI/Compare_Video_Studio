import asyncio, httpx
async def main():
    async with httpx.AsyncClient(follow_redirects=True) as client:
        resp = await client.get('http://127.0.0.1:8100/api/scenes?video_id=0bfc5747-b3dc-4127-af87-d1d4da0e8469', timeout=10.0)
        for i, s in enumerate(resp.json()):
            print(f'Scene {i}: {s.get("prompt")}')
asyncio.run(main())
