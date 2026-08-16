import asyncio, httpx
async def main():
    async with httpx.AsyncClient(follow_redirects=True) as client:
        url = 'https://flow-content.google/image/48961ed1-59e5-4c31-9290-ff5eb37d4771?Expires=1786309188&KeyName=labs-flow-prod-cdn-key&Signature=fUjLvcPwmfZfcx25v-YV_nvGM00'
        resp = await client.get(url)
        print('status:', resp.status_code)
asyncio.run(main())
