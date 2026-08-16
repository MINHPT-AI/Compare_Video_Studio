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
    assert "releaseDetailMedia(slug)" in delete
    assert "await openVideoDetail(slug).catch(() => {})" in delete


def test_delete_releases_active_detail_media_before_request():
    start = HTML.index("function releaseDetailMedia")
    release = HTML[start:HTML.index("function startNewVideo", start)]

    assert "#detail-layout video, #scene-preview-video" in release
    assert "video.pause()" in release
    assert "video.removeAttribute('src')" in release
    assert "video.load()" in release
    assert "#detail-layout img" in release
    assert "img.removeAttribute('src')" in release
    assert "pathname.startsWith(mediaPrefix)" in release


def test_stored_content_renderers_use_dom_text_and_safe_media_urls():
    library = HTML[HTML.index("async function loadLibrary"):HTML.index("async function openVideoDetail")]
    prompts = _function_source("renderPromptCards", "renderPromptDropdown")

    assert "grid.replaceChildren(...cards)" in library
    assert "title.textContent" in library
    assert "versionMediaUrl(v.thumbnail, v.asset_revisions?.thumbnail)" in library
    assert "content.textContent" in prompts
    assert "addEventListener('click'" in prompts


def test_library_uses_paginated_contract_and_ignores_stale_responses():
    library = HTML[HTML.index("const libraryState"):HTML.index("async function openVideoDetail")]

    assert "pageSize: 8" in library
    assert "`/videos/library?page=${encodeURIComponent(requestedPage)}&page_size=${encodeURIComponent(libraryState.pageSize)}`" in library
    assert "Array.isArray(response?.items) ? response.items : []" in library
    assert "Number(response?.total_pages)" in library
    assert "if (requestId !== libraryState.requestId) return" in library
    assert "previous.disabled = libraryState.page <= 1" in library
    assert "next.disabled = libraryState.page >= libraryState.totalPages" in library
    assert "pageButton.textContent = String(page)" in library
    assert "pageButton.setAttribute('aria-current', 'page')" in library
    assert "pagination.append(previous, ...pageButtons, next)" in library
    assert "library: () => loadLibrary(1)" in HTML


def test_library_cards_have_four_safe_actions_and_stop_card_clicks():
    library = HTML[HTML.index("async function loadLibrary"):HTML.index("async function openVideoDetail")]

    assert "play.disabled = !renderUrl" in library
    assert "if (renderUrl) playVideo(slug, renderUrl)" in library
    assert "openVideoDetail(slug)" in library
    assert "download.href = renderUrl" in library
    assert "download.download = ''" in library
    assert "download.disabled = true" in library
    assert "deleteLibraryVideo(event, slug, remove)" in library
    assert library.count("event.stopPropagation()") >= 4
    assert "actions.appendChild(play)" in library
    assert "actions.appendChild(detail)" in library
    assert "actions.appendChild(download)" in library
    assert "actions.appendChild(remove)" in library


def test_library_delete_encodes_slug_and_adjusts_last_page():
    start = HTML.index("async function deleteLibraryVideo")
    deletion = HTML[start:HTML.index("async function loadLibrary", start)]

    assert "event.stopPropagation()" in deletion
    assert "`/api/videos/${encodeURIComponent(slug)}`" in deletion
    assert "method: 'DELETE'" in deletion
    assert "response.status !== 200 && response.status !== 202" in deletion
    assert "Math.max(0, libraryState.total - 1)" in deletion
    assert "Math.ceil(libraryState.total / libraryState.pageSize)" in deletion
    assert "Math.min(libraryState.page, remainingPages)" in deletion
    assert "await loadLibrary(libraryState.page)" in deletion
    assert "innerHTML" not in deletion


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


def test_library_card_renders_safe_title_without_duplicate_visible_title_for_thumbnails():
    library = HTML[HTML.index("async function loadLibrary"):HTML.index("async function openVideoDetail")]

    assert "const hasThumbnail = Boolean(thumbnailUrl)" in library
    assert "img.alt = displayTitle" in library
    assert "card.setAttribute('aria-label', displayTitle)" in library
    assert "card.setAttribute('title', displayTitle)" in library
    assert "if (!hasThumbnail)" in library
    assert "title.textContent = displayTitle" in library
    assert "const name = String(v.name || '').trim()" in library
    assert "const safeSlug = String(slug || '').trim()" in library
    assert "(a && b) ? `${a} vs ${b}` : (a || b || name || safeSlug || 'Video')" in library
    assert "versionMediaUrl(v.thumbnail, v.asset_revisions?.thumbnail)" in library


def test_thumbnail_media_url_uses_stable_revision_and_preserves_legacy_fallback():
    helper = _function_source("versionMediaUrl", "cacheBustUrl")

    assert "const safeUrl = safeMediaUrl(url)" in helper
    assert "String(version ?? '').trim()" in helper
    assert "if (!normalizedVersion) return safeUrl" in helper
    assert "parsed.searchParams.set('v', normalizedVersion)" in helper
    assert "return parsed.pathname + parsed.search" in helper

    detail = HTML[HTML.index("async function openVideoDetail"):HTML.index("function renderSceneCards")]
    assert "versionMediaUrl(v.thumbnail, v.asset_revisions?.thumbnail)" in detail


def test_thumbnail_upload_mode_dropdown_and_encoding():
    assert '<select id="thumbnail_upload_mode"' in HTML
    assert '<option value="finished"' in HTML
    assert '<option value="background"' in HTML

    handle_upload = HTML[HTML.index("async function handleUpload"):HTML.index("function setFastFinalizeVisibility")]
    assert "document.getElementById('thumbnail_upload_mode')" in handle_upload
    assert "encodeURIComponent(mode)" in handle_upload
