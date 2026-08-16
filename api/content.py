"""REST endpoints for selecting and maintaining canonical content scripts."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from api.content_repository import get_content_repository
from api.content_schema import ContentValidationError


router = APIRouter()


class ContentCreate(BaseModel):
    payload: dict[str, Any]
    status: str = "Draft"
    channel: str = ""


class ContentUpdate(BaseModel):
    payload: dict[str, Any]
    status: str | None = None
    channel: str | None = None


class StatusUpdate(BaseModel):
    status: str


@router.get("")
def list_content(
    status: str | None = None,
    search: str | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    repo = get_content_repository()
    try:
        return repo.list_scripts(status=status, search=search, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{content_id}")
def get_content(content_id: str):
    item = get_content_repository().get_script(content_id)
    if not item:
        raise HTTPException(status_code=404, detail="Content script not found")
    return item


@router.post("", status_code=201)
def create_content(request: ContentCreate):
    try:
        return get_content_repository().save_script(
            request.payload, status=request.status, channel=request.channel
        )
    except ContentValidationError as exc:
        raise HTTPException(status_code=422, detail={"validation_errors": exc.errors}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/{content_id}")
def update_content(content_id: str, request: ContentUpdate):
    try:
        item = get_content_repository().update_script(
            content_id, request.payload, status=request.status, channel=request.channel
        )
    except ContentValidationError as exc:
        raise HTTPException(status_code=422, detail={"validation_errors": exc.errors}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Content script not found")
    return item


@router.patch("/{content_id}/status")
def update_status(content_id: str, request: StatusUpdate):
    try:
        item = get_content_repository().update_content_status(content_id, request.status)
    except ContentValidationError as exc:
        raise HTTPException(status_code=422, detail={"validation_errors": exc.errors}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Content script not found")
    return item
