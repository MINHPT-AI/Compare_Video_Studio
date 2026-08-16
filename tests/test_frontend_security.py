from pathlib import Path


HTML = (Path(__file__).parent.parent / "static" / "index.html").read_text(encoding="utf-8")


def _function_source(name: str, next_name: str) -> str:
    start = HTML.index(f"function {name}")
    end = HTML.index(f"function {next_name}", start)
    return HTML[start:end]


def test_video_detail_ignores_stale_responses_and_delete_uses_displayed_slug():
    detail = HTML[HTML.index("async function openVideoDetail"):HTML.index("function renderSceneCards")]
    delete = HTML[HTML.index("async function deleteVideo"):HTML.index("// ═", HTML.index("async function deleteVideo"))]

    assert "const detailEpoch = ++S.detailEpoch" in detail
    assert "if (detailEpoch !== S.detailEpoch) return" in detail
    assert "const slug = String(displayedVideo?.slug || '')" in delete
    assert "`/videos/${S.slug}`" not in delete


def test_stored_content_renderers_use_dom_text_and_safe_media_urls():
    library = HTML[HTML.index("async function loadLibrary"):HTML.index("async function openVideoDetail")]
    prompts = _function_source("renderPromptCards", "renderPromptDropdown")

    assert "grid.replaceChildren(...cards)" in library
    assert "title.textContent" in library
    assert "safeMediaUrl(v.thumbnail)" in library
    assert "content.textContent" in prompts
    assert "addEventListener('click'" in prompts


def test_batch_only_selects_backend_accepted_prepare_states():
    assert "BATCH_AUTO_PREPARE_STATUSES = new Set(['Draft', 'Ready'])" in HTML
    assert "BATCH_EXPLICIT_PREPARE_STATUSES = new Set(BATCH_AUTO_PREPARE_STATUSES)" in HTML
    assert "const checked = BATCH_AUTO_PREPARE_STATUSES.has(r.status) ? 'checked' : ''" in HTML


def test_schedule_sources_do_not_interpolate_stored_topics_slugs_or_tags():
    sources = _function_source("renderSchedSources", "renderCaptionPreview")

    assert "autoBox.replaceChildren(...autoRows)" in sources
    assert "manualBox.replaceChildren(...manualRows)" in sources
    assert "topic.textContent" in sources
    assert "addEventListener('change'" in sources
    assert "addEventListener('input'" in sources
    assert "autoBox.innerHTML" not in sources
    assert "manualBox.innerHTML" not in sources


def test_schedule_table_uses_safe_dom_and_surfaces_remote_media_lock_notice():
    schedule = HTML[HTML.index("function scheduleMediaNotice"):HTML.index("async function editScheduleTime")]

    assert "row.media_locked_notice" in schedule
    assert "row.media_version_notice" in schedule
    assert "row.already_uploaded" in schedule
    assert "Fast Finalize" in schedule
    assert "body.replaceChildren(...tableRows)" in schedule
    assert "notice.textContent" in schedule
    assert "addEventListener('click'" in schedule
    assert "body.innerHTML = rows.map" not in schedule


def test_pipeline_uses_server_canonical_slug_after_create_response():
    start = HTML.index("async function startPipeline")
    pipeline = HTML[start:HTML.index("// ═", start)]

    assert "let slug = getActiveVideoSlug()" in pipeline
    assert "const created = await api('/pipeline/create'" in pipeline
    assert pipeline.index("if (!isCurrentWizardSession(wizardEpoch)) return") < pipeline.index(
        "const activeSlug = String(created?.slug || slug).trim()"
    )
    assert "S.slug = activeSlug" in pipeline
    assert "S.editingSlug = activeSlug" in pipeline
    assert "document.getElementById('slug_preview').value = activeSlug" in pipeline
    assert "encodeURIComponent(activeSlug)" in pipeline
    assert "playVideo(activeSlug, msg.render_url)" in pipeline
    assert "encodeURIComponent(slug)}`" not in pipeline
