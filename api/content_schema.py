"""Canonical schema and compatibility adapters for the content library.

Schema version 2 is deliberately represented as plain dictionaries.  This keeps the
stored JSON portable and lets both the FastAPI layer and the batch pipeline consume
the same normalizer without depending on a particular Pydantic major version.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping


SCHEMA_VERSION = 2
LINE_ROLES = (
    "hook_a",
    "hook_b",
    "content_a1",
    "content_b1",
    "content_a2",
    "climax",
    "truth",
    "content_b2",
    "advice_1",
    "advice_2",
    "summary",
    "cta",
)
PROMPT_FIELDS = ("thumbnail_prompt", "cta_prompt", "left_prompt", "right_prompt")


class ContentValidationError(ValueError):
    """Raised when a payload requested as Ready does not satisfy schema v2."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


def _text(value: Any) -> str:
    return str(value or "").strip()


def _first_text(*values: Any) -> str:
    for value in values:
        result = _text(value)
        if result:
            return result
    return ""


def _prompt(payload: Mapping[str, Any], flat_name: str, *legacy_names: str) -> str:
    nested = payload.get("image_prompts")
    if not isinstance(nested, Mapping):
        nested = {}
    candidates = [payload.get(flat_name)]
    candidates.extend(payload.get(name) for name in legacy_names)
    candidates.extend(nested.get(name) for name in legacy_names)
    return _first_text(*candidates)


def normalize_content_payload(payload: Mapping[str, Any] | None, *, strict: bool = False) -> dict:
    """Return one deterministic, frontend-compatible schema-v2 payload.

    Older producers used ``image_prompts.thumbnail/card_left/card_right`` and omitted
    roles and scene prompts.  The adapter retains their data, assigns fixed roles and
    pads missing lines so every consumer always sees exactly twelve entries.  Drafts
    carry ``validation_errors``; Ready content is rejected when any error remains.
    """
    source: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    raw_lines = source.get("lines")
    if not isinstance(raw_lines, list):
        raw_lines = []

    lines: list[dict] = []
    indexed: dict[int, Mapping[str, Any]] = {}
    for position, raw in enumerate(raw_lines, start=1):
        if not isinstance(raw, Mapping):
            continue
        try:
            line_id = int(raw.get("id", position))
        except (TypeError, ValueError):
            line_id = position
        if 1 <= line_id <= 12 and line_id not in indexed:
            indexed[line_id] = raw

    errors: list[str] = []
    if len(raw_lines) != 12:
        errors.append(f"lines must contain exactly 12 items (received {len(raw_lines)})")

    for line_id, role in enumerate(LINE_ROLES, start=1):
        raw = indexed.get(line_id, {})
        text = _text(raw.get("text"))
        image_prompt = _first_text(raw.get("image_prompt"), raw.get("prompt"))
        raw_role = _text(raw.get("role"))
        if raw_role and raw_role != role:
            errors.append(f"line {line_id} role must be {role}")
        if not text:
            errors.append(f"line {line_id} text is required")
        if not image_prompt:
            errors.append(f"line {line_id} image_prompt is required")
        lines.append({
            "id": line_id,
            "role": role,
            "text": text,
            "image_prompt": image_prompt,
        })

    result = {
        "schema_version": SCHEMA_VERSION,
        "topic_a": _text(source.get("topic_a")),
        "topic_b": _text(source.get("topic_b")),
        "title_a": _first_text(source.get("title_a"), source.get("topic_a")),
        "title_b": _first_text(source.get("title_b"), source.get("topic_b")),
        "ghost_word": _text(source.get("ghost_word")),
        "hook_text": _text(source.get("hook_text")),
        "cta_text": _text(source.get("cta_text")),
        "lines": lines,
        "thumbnail_prompt": _prompt(source, "thumbnail_prompt", "thumbnail", "intro"),
        "cta_prompt": _prompt(source, "cta_prompt", "cta", "outro"),
        "left_prompt": _prompt(source, "left_prompt", "card_left", "left"),
        "right_prompt": _prompt(source, "right_prompt", "card_right", "right"),
    }

    for field in ("topic_a", "topic_b", "hook_text", "cta_text", *PROMPT_FIELDS):
        if not result[field]:
            errors.append(f"{field} is required")

    # Preserve harmless forward-compatible metadata without allowing it to replace
    # canonical fields.  Asset paths are metadata only; no code opens them here.
    metadata = source.get("metadata")
    result["metadata"] = deepcopy(metadata) if isinstance(metadata, Mapping) else {}
    result["validation_errors"] = list(dict.fromkeys(errors))
    result["is_valid"] = not result["validation_errors"]

    if strict and result["validation_errors"]:
        raise ContentValidationError(result["validation_errors"])
    return result


def validate_ready_payload(payload: Mapping[str, Any] | None) -> dict:
    """Normalize and strictly validate a payload intended for production use."""
    return normalize_content_payload(payload, strict=True)

