import os
import sys
import json
import re
import httpx
from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel
from typing import List, Optional
from api.paths import VIDEOS_DIR, resolve_video_path, validate_video_slug
from api.thumbnail_service import publish_thumbnail

router = APIRouter(tags=["flowkit"])

FLOWKIT_API = "http://127.0.0.1:8100/api"
FLOWKIT_UNAVAILABLE_DETAIL = (
    "Flowkit Agent is unavailable at 127.0.0.1:8100. "
    "Start the app with Start_App.bat, then check logs/flowkit-agent.err.log "
    "and confirm the Flowkit browser extension is connected."
)


def _get_model_override(scene_type: str) -> str:
    """Trả về mã model tối ưu theo loại scene (Pro cho Thumbnail/CTA, Narwhal cho Content)."""
    stype = (scene_type or "").lower()
    if stype in ("thumbnail", "cta", "root"):
        return "NANO_BANANA_PRO"
    return "NANO_BANANA_2"


def _flowkit_unavailable_exception() -> HTTPException:
    """Return an actionable response when the local Flowkit service is down."""
    return HTTPException(status_code=503, detail=FLOWKIT_UNAVAILABLE_DETAIL)



def _validated_video_slug(video_slug: str) -> str:
    try:
        return validate_video_slug(video_slug)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _video_assets_dir(video_slug: str):
    try:
        return resolve_video_path(video_slug, "assets")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _get_thumbnail_title(video_slug: str, title_override: str = "") -> str:
    """Đọc meta.json của dự án để lấy tiêu đề tiếng Việt hiển thị trên thumbnail, có hỗ trợ fallback."""
    if title_override and title_override.strip():
        return title_override.strip()
    try:
        meta_path = resolve_video_path(video_slug, "meta.json")
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            val = meta.get("name") or (f"{meta.get('topic_a', '')} vs {meta.get('topic_b', '')}".strip() if meta.get("topic_a") else "")
            if val:
                return val
    except Exception:
        pass
    # Fallback parsing từ slug khi meta.json chưa được khởi tạo (VD: "cardio-vs-tap-khang-luc" -> "Cardio vs Tap Khang Luc")
    if "-vs-" in video_slug:
        parts = video_slug.split("-vs-")
        if len(parts) == 2:
            a = parts[0].replace("-", " ").strip().title()
            b = parts[1].replace("-", " ").strip().title()
            return f"{a} vs {b}"
    return video_slug.replace("-", " ").strip().title()


COACH_DUONGHOANG_CHARACTER = {
    "name": "Coach_DuongHoang",
    "entity_type": "character",
    "description": (
        "Female Vietnamese fitness coach Dương Hoàng, 35-40 years old, athletic fit feminine physique, "
        "warm light-medium Asian skin tone, dark brown eyes, black hair, wearing sporty professional fitness outfit."
    ),
    "image_prompt": (
        "High-end commercial fitness portrait of Coach_DuongHoang, female Vietnamese fitness presenter, 35-40 years old, "
        "athletic fit physique, warm light-medium Asian skin tone, dark brown eyes, black hair, athletic posture, "
        "friendly confident smile, photorealistic commercial photography."
    ),
    "reference_image_url": "http://127.0.0.1:8000/media/references/characters/Coach_DuongHoang_FRONT.png"
}


THUMBNAIL_NEGATIVE_PROMPT_CONSTRAINT = (
    "BACKGROUND IMAGE ONLY. No text, no letters, no words, no numbers, "
    "no typography, no logo, no watermark, no labels, no badges, no UI. "
    "Leave clean safe areas for deterministic FITTIPS branding and headline overlays."
)


def enrich_prompt_for_character(prompt: str, scene_type: str, topic_a: str = "", topic_b: str = "") -> str:
    """
    Chuẩn hoá và bổ sung nhận diện nhân vật Coach_DuongHoang + bố cục chuẩn FITTIPS:
    - Thumbnail: Coach_DuongHoang ở BOTTOM, pointing UP, 1 hero presenter, 9:16, photorealistic.
    - CTA: Coach_DuongHoang ở TOP, pointing DOWN, 1 hero presenter, 9:16, photorealistic.
    """
    stype = (scene_type or "").lower()
    raw_prompt = (prompt or "").strip()

    if stype == "thumbnail":
        prefix = (
            "Photorealistic 9:16 vertical commercial photo of Coach_DuongHoang "
            "(female Vietnamese fitness coach, 35-40 years old, athletic fit build, black hair, warm Asian skin tone, sporty fitness outfit) "
            "located at the BOTTOM of the frame, facing forward with a friendly confident smile, pointing UP towards the comparison visual. "
            "Single hero presenter. Top-left reserved clean space for logo. High resolution studio lighting, natural skin texture, NOT CGI, NOT 3D model."
        )
        if "Coach_DuongHoang" in raw_prompt or "Coach" in raw_prompt:
            base = raw_prompt
        else:
            base = f"{prefix} Scene topic: {raw_prompt}" if raw_prompt else prefix

        if THUMBNAIL_NEGATIVE_PROMPT_CONSTRAINT not in base:
            base = f"{base}. {THUMBNAIL_NEGATIVE_PROMPT_CONSTRAINT}"
        return base

    elif stype == "cta":
        prefix = (
            "Photorealistic 9:16 vertical commercial photo of Coach_DuongHoang "
            "(female Vietnamese fitness coach, 35-40 years old, athletic fit build, black hair, warm Asian skin tone, sporty fitness outfit) "
            "located at the TOP of the frame, facing forward with an energetic encouraging smile, pointing DOWN towards the call-to-action area. "
            "Single hero presenter. Top-left reserved clean space for logo. High resolution studio lighting, natural skin texture, NOT CGI, NOT 3D model."
        )
        if "Coach_DuongHoang" in raw_prompt or "Coach" in raw_prompt:
            return raw_prompt
        return f"{prefix} CTA topic: {raw_prompt}" if raw_prompt else prefix

    return raw_prompt


# ─────────────────────────────────────────────
# Helper: Tìm project theo tên slug, tạo mới nếu chưa có
# ─────────────────────────────────────────────
async def find_or_create_project(client: "httpx.AsyncClient", slug: str, story: str = "") -> str:
    """Tìm project có tên = slug (ưu tiên project mới nhất). Nếu chưa có thì tạo mới và trả về project_id."""
    resp = await client.get(f"{FLOWKIT_API}/projects", timeout=10.0)
    if resp.status_code == 200:
        projects = resp.json()
        if isinstance(projects, dict):
            projects = projects.get("items", [])
        for p in reversed(projects):
            if p.get("name") == slug:
                return p["id"]
    proj_data = {
        "name": slug,
        "story": story or f"Video {slug}",
        "characters": [COACH_DUONGHOANG_CHARACTER]
    }
    res = await client.post(f"{FLOWKIT_API}/projects", json=proj_data, timeout=10.0)
    res.raise_for_status()
    return res.json()["id"]

# ─────────────────────────────────────────────
# Helper: Sắp xếp scenes theo thứ tự chain (ROOT → CONTINUATION → ...)
# ─────────────────────────────────────────────
def sort_scenes_by_chain(scenes: list) -> list:
    """Sắp xếp scenes theo chain ROOT → CONTINUATION bằng parent_scene_id."""
    if not scenes:
        return scenes
    root = next((s for s in scenes if s.get("chain_type") == "ROOT" or not s.get("parent_scene_id")), None)
    if not root:
        return scenes
    children = {}
    for s in scenes:
        parent = s.get("parent_scene_id")
        if parent:
            children.setdefault(parent, []).append(s)
    ordered, visited = [], set()
    current = root
    while current and current["id"] not in visited:
        ordered.append(current)
        visited.add(current["id"])
        kids = children.get(current["id"], [])
        current = kids[0] if kids else None
    for s in scenes:
        if s["id"] not in visited:
            ordered.append(s)
    return ordered


class FlowkitGenerateRequest(BaseModel):
    video_slug: str
    topic_a: str
    topic_b: str
    orientation: str = "VERTICAL"
    thumbnail_prompt: str
    cta_prompt: str
    left_prompt: str
    right_prompt: str
    scenes: List[dict]  # [{"id": 1, "image_prompt": "..."}]

class FlowkitSingleRequest(BaseModel):
    video_slug: str
    scene_type: str   # thumbnail | cta | left | right | scene-N
    prompt: str
    orientation: str = "VERTICAL"

class DownloadSingleRequest(BaseModel):
    video_slug: str
    scene_id: str
    video_id: str
    scene_type: str   # thumbnail | cta | left | right | scene-N
    title_text: Optional[str] = None

@router.get("/health")
async def health_check():
    try:
        async with httpx.AsyncClient(verify=False) as client:
            resp = await client.get("http://127.0.0.1:8100/health", timeout=3.0)
            return resp.json()
    except (httpx.ConnectError, httpx.TimeoutException):
        raise _flowkit_unavailable_exception()
    except Exception as e:
        return {"status": "error", "extension_connected": False, "message": str(e)}

@router.post("/generate-all")
async def generate_all_images(req: FlowkitGenerateRequest):
    """
    Tự động giao tiếp với Flowkit API để tạo project, video, scenes và đẩy request tạo ảnh.
    """
    video_slug = _validated_video_slug(req.video_slug)
    try:
        async with httpx.AsyncClient(verify=False) as client:
            # 1. Tìm hoặc tạo project theo slug
            story = f"So sánh {req.topic_a} và {req.topic_b}"
            project_id = await find_or_create_project(client, video_slug, story)

            # 2. Tạo video
            vid_data = {"project_id": project_id, "title": f"Video {video_slug}"}
            res_vid = await client.post(f"{FLOWKIT_API}/videos", json=vid_data, timeout=10.0)
            res_vid.raise_for_status()
            video_id = res_vid.json()["id"]

            # 3. Tạo Scenes & Gom requests sinh ảnh
            requests_batch = []

            async def create_scene(chain_type: str, prompt: str, parent_id: str = None):
                sc_data = {
                    "video_id": video_id,
                    "prompt": prompt,
                    "chain_type": chain_type
                }
                if parent_id:
                    sc_data["parent_scene_id"] = parent_id
                r = await client.post(f"{FLOWKIT_API}/scenes", json=sc_data, timeout=10.0)
                r.raise_for_status()
                return r.json().get("id")

            # ROOT scene đầu tiên cho Thumbnail (NANO_BANANA_PRO)
            thumb_prompt = enrich_prompt_for_character(req.thumbnail_prompt, "thumbnail", req.topic_a, req.topic_b)
            thumb_scene_id = await create_scene("ROOT", thumb_prompt)
            requests_batch.append({
                "type": "GENERATE_IMAGE",
                "scene_id": thumb_scene_id,
                "project_id": project_id,
                "video_id": video_id,
                "orientation": req.orientation,
                "model_override": _get_model_override("thumbnail")
            })

            # Left Card (NANO_BANANA_2)
            left_scene_id = await create_scene("CONTINUATION", req.left_prompt, parent_id=thumb_scene_id)
            requests_batch.append({
                "type": "GENERATE_IMAGE",
                "scene_id": left_scene_id,
                "project_id": project_id,
                "video_id": video_id,
                "orientation": req.orientation,
                "model_override": _get_model_override("left")
            })

            # Right Card (NANO_BANANA_2)
            right_scene_id = await create_scene("CONTINUATION", req.right_prompt, parent_id=left_scene_id)
            requests_batch.append({
                "type": "GENERATE_IMAGE",
                "scene_id": right_scene_id,
                "project_id": project_id,
                "video_id": video_id,
                "orientation": req.orientation,
                "model_override": _get_model_override("right")
            })

            # Các scene kịch bản (NANO_BANANA_2)
            last_scene_id = right_scene_id
            for i, scene in enumerate(req.scenes):
                sc_prompt = scene.get("image_prompt", "")
                if not sc_prompt:
                    continue
                # Tạo scene
                sc_id = await create_scene("CONTINUATION", sc_prompt, parent_id=last_scene_id)
                last_scene_id = sc_id
                # Thêm vào batch sinh ảnh
                requests_batch.append({
                    "type": "GENERATE_IMAGE",
                    "scene_id": sc_id,
                    "project_id": project_id,
                    "video_id": video_id,
                    "orientation": req.orientation,
                    "model_override": _get_model_override("scene")
                })

            # Scene cuối cho CTA (NANO_BANANA_PRO)
            cta_prompt = enrich_prompt_for_character(req.cta_prompt, "cta", req.topic_a, req.topic_b)
            cta_scene_id = await create_scene("CONTINUATION", cta_prompt, parent_id=last_scene_id)
            requests_batch.append({
                "type": "GENERATE_IMAGE",
                "scene_id": cta_scene_id,
                "project_id": project_id,
                "video_id": video_id,
                "orientation": req.orientation,
                "model_override": _get_model_override("cta")
            })


            # 4. Gửi batch requests sinh ảnh
            if requests_batch:
                res_req = await client.post(f"{FLOWKIT_API}/requests/batch", json={"requests": requests_batch}, timeout=10.0)
                res_req.raise_for_status()

            return {
                "status": "success",
                "project_id": project_id,
                "video_id": video_id,
                "message": f"Đã đẩy {len(requests_batch)} ảnh sang Flowkit."
            }

    except (httpx.ConnectError, httpx.TimeoutException):
        raise _flowkit_unavailable_exception()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail=f"Flowkit API lỗi: {exc.response.text}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi hệ thống: {str(e)}")


# ─────────────────────────────────────────────
# POST /generate-single  (Tạo 1 ảnh đơn lẻ)
# ─────────────────────────────────────────────
@router.post("/generate-single")
async def generate_single_image(req: FlowkitSingleRequest):
    """Tạo 1 ảnh đơn lẻ trong project của slug. Trả về video_id + scene_id để poll."""
    video_slug = _validated_video_slug(req.video_slug)
    try:
        async with httpx.AsyncClient(verify=False) as client:
            project_id = await find_or_create_project(client, video_slug)

            # Tạo video mới (1 video = 1 lần generate đơn)
            vid_data = {"project_id": project_id, "title": f"Single-{req.scene_type}"}
            res_vid = await client.post(f"{FLOWKIT_API}/videos", json=vid_data, timeout=10.0)
            res_vid.raise_for_status()
            video_id = res_vid.json()["id"]

            # Tạo scene ROOT
            final_prompt = enrich_prompt_for_character(req.prompt, req.scene_type)
            sc_data = {"video_id": video_id, "prompt": final_prompt, "chain_type": "ROOT"}
            res_sc = await client.post(f"{FLOWKIT_API}/scenes", json=sc_data, timeout=10.0)
            res_sc.raise_for_status()
            scene_id = res_sc.json()["id"]

            # Gửi request tạo ảnh
            batch = [{
                "type": "GENERATE_IMAGE",
                "scene_id": scene_id,
                "project_id": project_id,
                "video_id": video_id,
                "orientation": req.orientation,
                "model_override": _get_model_override(req.scene_type)
            }]
            res_req = await client.post(f"{FLOWKIT_API}/requests/batch", json={"requests": batch}, timeout=10.0)

            res_req.raise_for_status()

            return {"status": "success", "project_id": project_id, "video_id": video_id,
                    "scene_id": scene_id, "message": f"Đang tạo ảnh '{req.scene_type}' qua Flowkit..."}

    except (httpx.ConnectError, httpx.TimeoutException):
        raise _flowkit_unavailable_exception()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail=f"Flowkit API lỗi: {exc.response.text}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─────────────────────────────────────────────
# POST /download-single  (Tải 1 ảnh về theo scene_id)
# ─────────────────────────────────────────────
@router.post("/download-single")
async def download_single_image(req: DownloadSingleRequest):
    """Tải 1 ảnh từ Flowkit về dự án theo scene_id."""
    assets_dir = _video_assets_dir(req.video_slug)
    type_map = {"thumbnail": "thumbnail.png", "cta": "cta.png",
                "left": "card-left.png", "right": "card-right.png"}
    filename = type_map.get(req.scene_type)
    if not filename:
        if re.fullmatch(r"scene-[1-9][0-9]{0,3}", req.scene_type):
            filename = f"{req.scene_type}.png"
        else:
            raise HTTPException(status_code=400, detail=f"scene_type không hợp lệ: {req.scene_type}")
    try:
        async with httpx.AsyncClient(follow_redirects=True, verify=False) as client:
            url = None
            project_id = None
            # Tìm URL từ scenes
            resp = await client.get(f"{FLOWKIT_API}/scenes?video_id={req.video_id}", timeout=10.0)
            if resp.status_code == 200:
                for s in resp.json():
                    if s["id"] == req.scene_id:
                        url = s.get("vertical_image_url") or s.get("horizontal_image_url")
                        project_id = s.get("project_id")
                        break
            # Fallback: tìm trong requests
            if not url and project_id:
                resp2 = await client.get(f"{FLOWKIT_API}/requests?project_id={project_id}", timeout=10.0)
                if resp2.status_code == 200:
                    reqs = resp2.json()
                    if isinstance(reqs, dict): reqs = reqs.get("items", [])
                    for r in reqs:
                        if r.get("scene_id") == req.scene_id and r.get("output_url"):
                            url = r["output_url"]
                            break
            if not url:
                raise HTTPException(status_code=404, detail="Không tìm thấy URL ảnh cho scene này")

            assets_dir.mkdir(parents=True, exist_ok=True)
            CDN_HEADERS = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Referer": "https://labs.google/"
            }
            img_resp = await client.get(url, headers=CDN_HEADERS, timeout=30.0)
            if img_resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Tải ảnh thất bại: HTTP {img_resp.status_code}")
            if filename == "thumbnail.png":
                title_text = _get_thumbnail_title(req.video_slug, title_override=req.title_text or "")
                res = await publish_thumbnail(
                    slug=req.video_slug,
                    payload=img_resp.content,
                    mode="background",
                    title_text=title_text,
                )
                return {"status": "success", "filename": filename, "url": res.get("url")}
            else:
                dest_file = assets_dir / filename
                dest_file.write_bytes(img_resp.content)

            return {"status": "success", "filename": filename}

    except (httpx.ConnectError, httpx.TimeoutException):
        raise _flowkit_unavailable_exception()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi hệ thống: {str(e)}")

@router.get("/status")
async def get_flowkit_generation_status(video_id: str):
    """Lấy trạng thái batch sinh ảnh"""
    try:
        async with httpx.AsyncClient(verify=False) as client:
            resp = await client.get(f"{FLOWKIT_API}/requests/batch-status?video_id={video_id}&type=GENERATE_IMAGE", timeout=5.0)
            resp.raise_for_status()
            return resp.json()
    except (httpx.ConnectError, httpx.TimeoutException):
        raise _flowkit_unavailable_exception()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class DownloadImagesRequest(BaseModel):
    video_slug: str
    video_id: Optional[str] = None

@router.post("/download-images")
async def download_flowkit_images(req: DownloadImagesRequest):
    """
    Tải ảnh từ Flowkit về dự án (lưu vào data/videos/{slug}/assets) sau khi tạo xong.
    """
    video_slug = _validated_video_slug(req.video_slug)
    assets_dir = _video_assets_dir(video_slug)
    try:
        async with httpx.AsyncClient(follow_redirects=True, verify=False) as client:
            video_id = req.video_id
            project_id = None
            if not video_id:
                resp_p = await client.get(f"{FLOWKIT_API}/projects", timeout=10.0)
                if resp_p.status_code == 200:
                    projects = resp_p.json()
                    if isinstance(projects, dict): projects = projects.get("items", [])
                    matching = [p["id"] for p in reversed(projects) if p.get("name") == video_slug]
                    for pid in matching:
                        resp_v = await client.get(f"{FLOWKIT_API}/videos?project_id={pid}", timeout=10.0)
                        if resp_v.status_code == 200:
                            vids = resp_v.json()
                            if isinstance(vids, dict): vids = vids.get("items", [])
                            if vids:
                                video_id = vids[-1]["id"]
                                project_id = pid
                                break
            if not video_id:
                raise HTTPException(status_code=404, detail="Không tìm thấy video nào trong Flowkit cho slug này")

            if not project_id:
                resp_v_single = await client.get(f"{FLOWKIT_API}/videos/{video_id}", timeout=10.0)
                if resp_v_single.status_code == 200:
                    project_id = resp_v_single.json().get("project_id")

            resp = await client.get(f"{FLOWKIT_API}/scenes?video_id={video_id}", timeout=10.0)
            resp.raise_for_status()
            scenes = resp.json()
            
            # Sắp xếp scenes theo chain để đảm bảo thứ tự đúng
            scenes = sort_scenes_by_chain(scenes)

            # Fetch requests để lấy output_url dự phòng
            url_map = {}
            if project_id:
                resp_req = await client.get(f"{FLOWKIT_API}/requests?project_id={project_id}", timeout=10.0)
                if resp_req.status_code == 200:
                    reqs = resp_req.json()
                    if isinstance(reqs, dict): reqs = reqs.get("items", [])
                    for r in reqs:
                        if r.get("type") == "GENERATE_IMAGE" and r.get("video_id") == video_id and r.get("output_url"):
                            url_map[r["scene_id"]] = r["output_url"]

            assets_dir.mkdir(parents=True, exist_ok=True)
            
            downloaded = 0
            
            # The scenes are returned in order (1st=thumbnail, last=cta, middle=scenes)
            for i, scene in enumerate(scenes):
                url = scene.get("vertical_image_url") or scene.get("horizontal_image_url") or url_map.get(scene.get("id"))
                if not url:
                    continue
                
                # Xác định tên file
                if i == 0:
                    filename = "thumbnail.png"
                elif i == 1:
                    filename = "card-left.png"
                elif i == 2:
                    filename = "card-right.png"
                elif i == len(scenes) - 1:
                    filename = "cta.png"
                else:
                    filename = f"scene-{i - 2}.png"
                    
                dest_path = assets_dir / filename
                
                CDN_HEADERS = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Referer": "https://labs.google/"
                }
                img_resp = await client.get(url, headers=CDN_HEADERS, timeout=30.0)
                if img_resp.status_code == 200:
                    if filename == "thumbnail.png":
                        title_text = _get_thumbnail_title(video_slug)
                        try:
                            await publish_thumbnail(
                                slug=video_slug,
                                payload=img_resp.content,
                                mode="background",
                                title_text=title_text,
                            )
                            downloaded += 1
                        except Exception as exc:
                            import logging
                            logging.getLogger(__name__).error(f"Failed to publish downloaded thumbnail for {video_slug}: {exc}")
                            if "failed_items" not in locals():
                                failed_items = []
                            failed_items.append("thumbnail")
                    else:
                        dest_path.write_bytes(img_resp.content)
                        downloaded += 1
                else:
                    if "failed_items" not in locals():
                        failed_items = []
                    failed_items.append(filename)
                    print(f"Failed to download {filename} from {url}, status {img_resp.status_code}")
            
            result = {"status": "success", "downloaded": downloaded, "total": len(scenes)}
            if "failed_items" in locals() and failed_items:
                result["failed_items"] = failed_items
            return result
    except (httpx.ConnectError, httpx.TimeoutException):
        raise _flowkit_unavailable_exception()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
