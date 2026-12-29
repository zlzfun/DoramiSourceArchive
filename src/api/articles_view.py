"""文章查询过滤与对外视图序列化（阶段1 共享 helper 模块化）。

把原本散落在 app.py、被 articles/feed/reader/public 多域共享的文章相关 helper
集中到此：查询过滤器拼装、列表/feed 视图序列化、Markdown 导出，以及 ArticleRecord →
GenericContent 的转换。仅依赖 ORM、内容模型与 textutils 的纯工具，不依赖
app 级可变全局（db_sink 等），故可被任意 Router 安全 import、不与 api.app 成环。
"""

import json
from collections.abc import Collection
from typing import Any, Dict, Optional

from sqlalchemy import literal_column, or_

from api.textutils import _date_end_value, _json_loads, _split_csv
from models.content import BaseContent
from models.db import ArticleRecord
from services import content_classification, podcast_premium, source_catalog
from services.paper_content import strip_layout_markers
from services.title_cache import cached_title
from storage.fts import build_search_components, fts_search_ids


class GenericContent(BaseContent):
    # 拆分为结构类型与来源通道
    content_type = "restored_from_db"
    source_id = "database_restore"


def _podcast_optional_int(value: Any) -> Optional[int]:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _podcast_projection(
    extensions: Dict[str, Any],
    analysis: Any = None,
    processing: Any = None,
    published_text_kinds: Collection[str] = (),
    *,
    premium_score_threshold: float = podcast_premium.DEFAULT_PREMIUM_SCORE_THRESHOLD,
    digest_audio: Any = None,
    include_diagnostics: bool = False,
) -> Dict[str, Any]:
    """生成列表/详情共用的轻量播客对象，不透出 raw_data。

    Reader responses intentionally omit provider errors, quota windows and
    pipeline-stage details.  Admin ledger callers opt in to diagnostics; this
    keeps new operational fields from becoming reader copy by accident.
    """
    raw_premium_guide = extensions.get("premium_guide")
    premium_guide = (
        raw_premium_guide if isinstance(raw_premium_guide, dict) else {}
    )
    duration_seconds = _podcast_optional_int(extensions.get("duration_seconds"))
    raw_transcripts = extensions.get("transcripts") or []
    if isinstance(raw_transcripts, dict):
        raw_transcripts = [raw_transcripts]
    transcripts = []
    if isinstance(raw_transcripts, list):
        for value in raw_transcripts:
            if not isinstance(value, dict):
                continue
            transcript = {
                key: str(value.get(key) or "").strip()
                for key in ("url", "type", "language", "rel")
            }
            if transcript["url"]:
                transcripts.append(transcript)

    explicit_value = extensions.get("explicit")
    if not isinstance(explicit_value, bool):
        normalized = str(explicit_value or "").strip().lower()
        if normalized in {"yes", "true", "explicit", "1"}:
            explicit_value = True
        elif normalized in {"no", "false", "clean", "0"}:
            explicit_value = False
        else:
            explicit_value = None

    # 分析记录是评分依据的权威来源。extensions.analysis_basis 只用于兼容
    # 尚未经过新分析链的旧播客；不能让 RSS 元数据覆盖已落库的实际输入依据。
    if analysis is not None:
        # 迁移前的分析行没有 basis；保守降级为简介依据，绝不能据 extensions
        # 中可能由旧 premium 流程写下的 transcript 标记冒充全文权威分析。
        analysis_basis = str(
            getattr(analysis, "analysis_basis", "") or "podcast_show_notes"
        )
    else:
        analysis_basis = str(extensions.get("analysis_basis") or "show_notes")

    transcript_basis = analysis_basis in {
        "publisher_transcript",
        "asr_transcript",
    }
    processing_status = (
        str(getattr(processing, "processing_status", "") or "")
        if processing is not None
        else str(extensions.get("processing_status") or "")
    )
    processing_stage = str(getattr(processing, "stage", "") or "")
    input_kind = str(getattr(processing, "input_artifact_kind", "") or "")
    transcript_source = (
        analysis_basis
        if transcript_basis
        else (
            "publisher_transcript"
            if input_kind == "publisher_transcript"
            else "asr_transcript"
            if input_kind == "normalized_transcript"
            or (
                input_kind == "source_media_snapshot"
                and processing_stage == "analyze"
            )
            else ""
        )
    )
    score_initial = podcast_premium.initial_score(analysis)
    score_final = podcast_premium.final_score(analysis)
    final_premium = (
        score_final >= premium_score_threshold if score_final is not None else None
    )

    guide_status = str(premium_guide.get("status") or "")
    if digest_audio is not None:
        effective_guide_status = "ready"
    elif guide_status:
        effective_guide_status = guide_status
    else:
        effective_guide_status = ""

    # Reader-safe recovery copy, never raw supplier errors or storage paths.
    audio_notice = ""
    code = str(premium_guide.get("error_code") or "")
    if digest_audio is None and guide_status in {"failed", "retry_wait"}:
        if code in {"podcast_audio_quota_full", "podcast_audio_disk_full", "tts_receipt_cache_full", "tts_receipt_disk_full"}:
            audio_notice = "导读音频等待容量恢复，请联系管理员。"
        elif "InvalidParameter" in code or "InvalidModel" in code or code.startswith("http_400"):
            audio_notice = "导读音频配置待修复，请联系管理员。"
        elif code.startswith(("transport_error", "invalid_response", "http_5", "http_408", "http_409")):
            audio_notice = "导读音频生成结果待核对，请联系管理员。"
        if audio_notice:
            alternatives = []
            if "digest_blog_zh" in published_text_kinds:
                alternatives.append("阅读中文导读")
            if extensions.get("audio_url"):
                alternatives.append("收听原节目")
            if alternatives:
                audio_notice += "可先" + "或".join(alternatives) + "。"

    projected = {
        "show_title": str(extensions.get("show_title") or ""),
        "audio_url": str(extensions.get("audio_url") or ""),
        "audio_mime": str(extensions.get("audio_mime") or ""),
        "audio_bytes": _podcast_optional_int(extensions.get("audio_bytes")),
        "duration_seconds": duration_seconds,
        "episode": _podcast_optional_int(extensions.get("episode")),
        "season": _podcast_optional_int(extensions.get("season")),
        "explicit": explicit_value,
        "image_url": str(extensions.get("image_url") or ""),
        "transcripts": transcripts,
        "chapters_url": str(extensions.get("chapters_url") or ""),
        "chapters_mime": str(extensions.get("chapters_mime") or ""),
        "is_long_form": duration_seconds is not None and duration_seconds > 1800,
        # RSS transcript entries are untrusted download candidates.  Reader
        # visibility starts only after a validated artifact is published.
        "transcript_available": bool(
            {"publisher_transcript", "normalized_transcript", "transcript_zh"}
            .intersection(published_text_kinds)
        ),
        # Stable reader fact: the score came from a complete transcript.  Keep
        # the implementation basis (publisher/ASR) in admin diagnostics only.
        "full_analysis_ready": transcript_basis,
        "status": processing_status,
        "processing_status": processing_status,
        "retryable": processing_status
        in {"retry_wait", "reconciliation_required", "failed"},
        "premium_guide": {
            "status": effective_guide_status,
            "audio_ready": digest_audio is not None,
            **({"audio_notice": audio_notice} if audio_notice else {}),
            "blog_ready": "digest_blog_zh" in published_text_kinds,
            "script_ready": "narration_script_zh" in published_text_kinds,
            "mode": str(premium_guide.get("mode") or ""),
        },
        "condensed_audio_url": (
            f"/api/reader/podcast-artifacts/{digest_audio.id}/audio"
            if digest_audio is not None
            else ""
        ),
        "condensed_duration_seconds": _podcast_optional_int(
            getattr(digest_audio, "duration_seconds", None)
        ),
    }
    if include_diagnostics:
        projected.update({
            # Internal evidence/provenance belongs to the admin ledger only.
            # Reader copy is expressed through transcript_available and the
            # stable guide readiness flags above.
            "analysis_basis": analysis_basis,
            "final_premium": final_premium,
            "id": str(getattr(processing, "id", "") or ""),
            "attempt_count": getattr(processing, "attempt_count", 0),
            "next_retry_at": str(getattr(processing, "next_retry_at", "") or ""),
            "stage": processing_stage,
            "error": str(getattr(processing, "error_message", "") or ""),
            "error_code": str(getattr(processing, "error_code", "") or ""),
            "transcript_source": transcript_source,
            "full_analysis_candidate": bool(
                analysis is not None
                and analysis_basis == "podcast_show_notes"
                and getattr(analysis, "status", "") == "succeeded"
                and score_initial is not None
                and score_initial >= podcast_premium.INITIAL_PROCESSING_THRESHOLD
            ),
        })
        projected["premium_guide"].update({
            "failed_stage": str(premium_guide.get("failed_stage") or ""),
            "error": str(premium_guide.get("error") or ""),
            "error_code": str(premium_guide.get("error_code") or ""),
            "next_retry_at": str(premium_guide.get("next_retry_at") or ""),
            "language": str(premium_guide.get("language") or ""),
            "language_source": str(premium_guide.get("language_source") or ""),
        })
    return projected


def _record_to_content(record: ArticleRecord) -> GenericContent:
    """将 ArticleRecord 还原为 GenericContent 内容对象。"""
    obj = GenericContent(
        id=record.id, title=record.title, publish_date=record.publish_date,
        source_url=record.source_url, content=record.content,
        fetched_date=record.fetched_date, has_content=record.has_content,
    )
    obj.content_type = record.content_type
    obj.source_id = record.source_id
    return obj


# 条目来路的展示名(issue #262):抓取器入库的条目没有 ingest_channel,对外用伪值 fetch。
INGEST_CHANNEL_FETCH = "fetch"
INGEST_CHANNEL_LABELS = {INGEST_CHANNEL_FETCH: "抓取", "push": "推送", "manual": "手工", "import": "导入"}


def ingest_channel_label(value: Optional[str]) -> str:
    key = (value or "").strip().lower() or INGEST_CHANNEL_FETCH
    return INGEST_CHANNEL_LABELS.get(key, key)


def apply_article_query_filters(
        query,
        content_type: Optional[str] = None,
        content_types: Optional[str] = None,
        source_id: Optional[str] = None,
        source_ids: Optional[str] = None,
        exclude_source_ids: Optional[str] = None,
        job_id: Optional[int] = None,
        job_run_id: Optional[int] = None,
        fetch_run_id: Optional[int] = None,
        run_scope: Optional[str] = None,
        has_content: Optional[bool] = None,
        search: Optional[str] = None,
        publish_date_start: Optional[str] = None,
        publish_date_end: Optional[str] = None,
        fetched_date_start: Optional[str] = None,
        fetched_date_end: Optional[str] = None,
        ingest_channel: Optional[str] = None,
        exclude_system_sources: bool = False,
        session=None,
):
    if content_type:
        query = query.where(ArticleRecord.content_type == content_type)
    # 来路(issue #262):抓取器入库的条目没有 ingest_channel,台账用伪值 fetch 筛它们。
    channel = (ingest_channel or "").strip().lower()
    if channel == INGEST_CHANNEL_FETCH:
        query = query.where(or_(ArticleRecord.ingest_channel.is_(None), ArticleRecord.ingest_channel == ""))
    elif channel:
        query = query.where(ArticleRecord.ingest_channel == channel)
    content_type_list = _split_csv(content_types)
    if content_type_list:
        query = query.where(ArticleRecord.content_type.in_(content_type_list))

    if source_id:
        query = query.where(ArticleRecord.source_id == source_id)
    source_id_list = _split_csv(source_ids)
    if source_id_list:
        query = query.where(ArticleRecord.source_id.in_(source_id_list))
    exclude_source_id_list = _split_csv(exclude_source_ids)
    if exclude_system_sources:
        # 知识台账不列系统源的条目(公共日报、其它生成流程的产出):名单在策展源目录里(issue #72)
        exclude_source_id_list = sorted({*exclude_source_id_list, *source_catalog.system_source_ids()})
    if exclude_source_id_list:
        query = query.where(ArticleRecord.source_id.notin_(exclude_source_id_list))

    if job_id is not None:
        query = query.where(ArticleRecord.job_id == job_id)
    if job_run_id is not None:
        query = query.where(ArticleRecord.job_run_id == job_run_id)
    if fetch_run_id is not None:
        query = query.where(ArticleRecord.fetch_run_id == fetch_run_id)
    if run_scope:
        query = query.where(ArticleRecord.run_scope == run_scope)

    if has_content is not None:
        query = query.where(ArticleRecord.has_content == has_content)
    if search:
        # 先试 FTS5 全文检索（标题+正文）；不可用/输入过短时 fts_search_ids 返回
        # None，回退到原标题 LIKE。命中按 rowid 过滤，排序/分页/其它过滤保持不变。
        fts_ids = fts_search_ids(session, search) if session is not None else None
        if fts_ids is not None:
            query = query.where(literal_column("articles.rowid").in_(fts_ids))
            # trigram 匹配不了 < 3 字的词（如「AI Agent」里的 AI），FTS 只按长词
            # 召回；短词在此补一条标题 LIKE（AND），不再被静默丢弃。
            _, short_words = build_search_components(search)
            for word in short_words:
                query = query.where(ArticleRecord.title.contains(word, autoescape=True))
        else:
            query = query.where(ArticleRecord.title.contains(search))

    if publish_date_start:
        query = query.where(ArticleRecord.publish_date >= publish_date_start)
    if publish_date_end:
        query = query.where(ArticleRecord.publish_date <= _date_end_value(publish_date_end))

    if fetched_date_start:
        query = query.where(ArticleRecord.fetched_date >= fetched_date_start)
    if fetched_date_end:
        query = query.where(ArticleRecord.fetched_date <= _date_end_value(fetched_date_end))

    return query


def serialize_feed_article(record: ArticleRecord, include_content: bool = True) -> Dict[str, Any]:
    from services.paper_content import delivery_body, delivery_metadata
    extensions = delivery_metadata(record)
    metadata = {
        "id": record.id,
        "title": record.title,
        "source_url": record.source_url,
        "source_id": record.source_id,
        "content_type": record.content_type,
        "publish_date": record.publish_date,
        "fetched_date": record.fetched_date,
        "fetch_run_id": record.fetch_run_id,
        "job_id": record.job_id,
        "job_run_id": record.job_run_id,
        "source_group_id": record.source_group_id,
        "run_scope": record.run_scope,
        "has_content": record.has_content,
        "extensions": extensions,
    }

    item = {
        "id": record.id,
        "title": record.title,
        "url": record.source_url,
        "metadata": metadata,
    }
    if include_content:
        item["content"] = delivery_body(record)
    return item


def serialize_article_list_item(
    record: ArticleRecord,
    include_content: bool = True,
    include_extensions: bool = False,
    analysis: Any = None,
    tags: Optional[list[Dict[str, Any]]] = None,
    display_tags: Optional[list[Dict[str, Any]]] = None,
    premium_score_threshold: float = podcast_premium.DEFAULT_PREMIUM_SCORE_THRESHOLD,
    processing: Any = None,
    published_podcast_text_kinds: Collection[str] = (),
    digest_audio: Any = None,
    include_podcast_diagnostics: bool = False,
    source_kinds: Optional[Dict[str, str]] = None,
    include_ingest_actor: bool = False,
) -> Dict[str, Any]:
    content = record.content or ""
    # AI 要点摘要(extensions_json.summary_zh)作为轻字段随条目透出:
    # 列表卡摘要优先用它替代正文截断(content_preview 对英文长文几乎无信息量)。
    summary = None
    ext: Dict[str, Any] = {}
    try:
        parsed_extensions = json.loads(record.extensions_json or "{}")
        if isinstance(parsed_extensions, dict):
            ext = parsed_extensions
            value = parsed_extensions.get("summary_zh")
            if isinstance(value, str) and value.strip():
                summary = value
    except (ValueError, TypeError):
        pass
    if analysis is not None and (
        getattr(analysis, "status", None) == "succeeded"
        or getattr(analysis, "analyzed_at", None)
    ):
        unified_summary = str(getattr(analysis, "summary", "") or "").strip()
        if unified_summary:
            summary = unified_summary
    projected_tags = list(display_tags if display_tags is not None else (tags or []))
    machine_tag = any(
        tag.get("type") == "extracted" or tag.get("assignment_source") == "llm"
        for tag in [*(tags or []), *projected_tags]
    )
    analysis_has_result = bool(
        (analysis is not None and getattr(analysis, "quality_score", None) is not None)
        or (analysis is not None and bool(getattr(analysis, "content_genre", None)))
        or machine_tag
    )
    genre = getattr(analysis, "content_genre", None)
    classification = content_classification.classify_item(
        source_id=record.source_id,
        source_url=record.source_url,
        content_type=record.content_type,
        content_genre=genre,
        source_kinds=source_kinds,
        content_kind=getattr(analysis, "content_kind", None),
    )
    item = {
        "id": record.id,
        "title": record.title,
        "title_zh": cached_title(record),
        "content_type": record.content_type,
        "content_type_label": content_classification.content_type_label(record.content_type),
        "source_id": record.source_id,
        "source_url": record.source_url,
        "publish_date": record.publish_date,
        "fetched_date": record.fetched_date,
        "fetch_run_id": record.fetch_run_id,
        "job_id": record.job_id,
        "job_run_id": record.job_run_id,
        "source_group_id": record.source_group_id,
        "run_scope": record.run_scope,
        "has_content": record.has_content,
        "content_preview": strip_layout_markers(content)[:280],
        "summary_zh": summary,
        "read_count": record.read_count or 0,
        # 来路(issue #262):抓取条目为空串;收录者(令牌调用方 / 管理员名)只对管理员透出。
        "ingest_channel": record.ingest_channel or "",
        "ingest_channel_label": ingest_channel_label(record.ingest_channel),
        **({"ingest_actor": record.ingest_actor or ""} if include_ingest_actor else {}),
        "analysis_status": getattr(analysis, "status", None),
        "tagging_status": getattr(analysis, "tagging_status", None),
        "analysis_has_result": analysis_has_result,
        "analysis_next_attempt_at": getattr(analysis, "next_attempt_at", None),
        "quality_score": getattr(analysis, "quality_score", None),
        "score_reason": getattr(analysis, "score_reason", None) or None,
        # 双评分(issue #178 第二波):新闻价值 / 内容价值各自缺失即缺席,主分按内容类型与例外线在读取时计算。
        **content_classification.score_projection(
            content_type=record.content_type,
            kind=classification.kind,
            analysis=analysis,
        ),
        "content_genre": genre,
        "content_genre_label": content_classification.genre_label(genre) or None,
        # 内容类型 / 事件类型(issue #178):读取时由来源先验、数据结构、链接形状与体裁推导。
        **classification.as_projection(),
        "primary_tag": next((tag for tag in (tags or []) if tag.get("is_primary")), None),
        "tags": tags or [],
        # Reader-facing projection: canonical + flexible AI-extracted labels,
        # independently bounded by the display-tag service.  ``tags`` remains
        # canonical-only for filtering, interests and digest selection.
        "display_tags": projected_tags,
        "is_premium_podcast": bool(
            record.content_type == "podcast_episode"
            and podcast_premium.is_premium(analysis, premium_score_threshold)
        ),
    }
    if record.content_type != "podcast_episode" or include_podcast_diagnostics:
        item.update({
            "analysis_basis": getattr(analysis, "analysis_basis", None) or None,
            "analysis_input_hash": getattr(analysis, "analysis_input_hash", None) or None,
            "transcript_artifact_id": getattr(analysis, "transcript_artifact_id", None) or None,
            "prompt_version": getattr(analysis, "prompt_version", None) or None,
            "scoring_version": getattr(analysis, "scoring_version", None) or None,
        })
    if include_content:
        item["content"] = content
    if record.content_type == "podcast_episode":
        item["podcast"] = _podcast_projection(
            ext,
            analysis,
            processing,
            published_podcast_text_kinds,
            premium_score_threshold=premium_score_threshold,
            digest_audio=digest_audio,
            include_diagnostics=include_podcast_diagnostics,
        )
    else:
        # 文章点播精简旁白（issue #124）：轻量投影，不透出 content_hash。
        from services.article_listen_guides import projection_from_extensions

        item["listen_guide"] = projection_from_extensions(record.id, ext)
    # Reader list/cache paths deliberately do not carry the full extensions.
    # Keep reading provenance small and available before loading the body.
    paper = ext.get("paper")
    item["paper"] = ({
        key: paper.get(key) for key in ("content_level", "arxiv_id", "source_url")
    } if isinstance(paper, dict) else None)
    if (include_content or include_extensions) and (
        record.content_type != "podcast_episode" or include_podcast_diagnostics
    ):
        item["extensions_json"] = record.extensions_json or "{}"
    if record.content_type == "social_post" and (include_content or include_extensions):
        # 推文译文(issue #349):与 title_zh 同一做法——只在缓存的指纹仍对得上当前原文时才给,
        # 前端不自己校验缓存。只随带正文的推文载荷给(卡片要同时拿到原文与译文才切得动)。
        from services.reader_ai import cached_social_translation

        item["social_zh"] = cached_social_translation(content, ext)
    return item


def article_recency_order(*prefix_ordering):
    """Canonical newest-first ordering for cross-source archive views."""
    return (
        *prefix_ordering,
        ArticleRecord.publish_date.desc(),
        ArticleRecord.fetched_date.desc(),
        ArticleRecord.id.desc(),
    )


def article_to_markdown(record: ArticleRecord, *, external_delivery: bool = False) -> str:
    from services.paper_content import delivery_body
    metadata = serialize_feed_article(record, include_content=False)["metadata"]
    if not external_delivery:
        metadata["extensions"] = _json_loads(record.extensions_json, {})
    frontmatter = json.dumps(metadata, ensure_ascii=False, indent=2)
    content = delivery_body(record) if external_delivery else record.content or ""
    return f"---\n{frontmatter}\n---\n\n# {record.title}\n\n{content}".strip()
