import asyncio, httpx
async def main():
    async with httpx.AsyncClient(follow_redirects=True) as client:
        resp = await client.get('http://127.0.0.1:8100/api/scenes?video_id=0bfc5747-b3dc-4127-af87-d1d4da0e8469', timeout=10.0)
        scenes = resp.json()
        print(f'scenes type: {type(scenes)}, length: {len(scenes) if isinstance(scenes, list) else list(scenes.keys())}')
        
        url_map = {}
        if isinstance(scenes, dict) and 'items' in scenes:
            scenes_list = scenes['items']
        else:
            scenes_list = scenes
            
        print(f'scenes_list length: {len(scenes_list)}')
        
        proj_id = scenes_list[0].get('project_id')
        resp_req = await client.get(f'http://127.0.0.1:8100/api/requests?project_id={proj_id}')
        reqs = resp_req.json()
        if isinstance(reqs, dict): reqs = reqs.get('items', [])
        for r in reqs:
            if r.get('type') == 'GENERATE_IMAGE' and r.get('output_url'):
                url_map[r['scene_id']] = r['output_url']
                
        print(f'url_map keys: {len(url_map)}')
        
        for i, s in enumerate(scenes_list):
            url = s.get('vertical_image_url') or s.get('horizontal_image_url') or url_map.get(s.get('id'))
            print(f'Scene {i}: {url}')

asyncio.run(main())
