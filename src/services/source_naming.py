"""来源取名与角色运行时单点 (src/services/source_naming.py)。

v3.31 退役清仓波自 storage/impl/vector_storage.py 迁出(原模块随向量层退役,
取名职责与向量存储本就无关)。v3.22.5 源命名核对波拍板的机制不变:

现役源一律经 :func:`friendly_source_name` 从预设源目录现取(改名零维护);
没有抓取器类的内建 id——日报特殊源(非抓取器)与「删类下线但归档文章仍留库」的历史源——的名称
登记在策展源目录文件 ``src/sources/catalog/system.toml``(系统源与墓碑,issue #262 R2;此前是本模块的
``SOURCE_FRIENDLY_NAMES`` 常量,与注册表里的墓碑名单各写一份),经 :func:`builtin_source_name` 取。

issue #262 R1a 余项:本模块不再直接读抓取器注册表,预设源的名称与策展元数据经
``services.source_catalog``(读注册表身份的唯一入口)。函数签名与取名 / 角色的优先级不变。
``source_catalog`` 在函数内延迟导入——``models.db`` 导入本模块,顶层导入会成环。

v3.35 起本模块同时是**信息角色**的后端单点::func:`source_role` 以运行时
SourceConfig/注册表/内建目录元数据(source_scope / provenance_tier)判定
官方/媒体/个人/榜单,与前端
``sourceTaxonomy.js`` 的 ``sourceRoleOf`` 同一套判定序(个人→榜单→媒体→官方),
供日报权威机械层(同事件代表权/同分排序/跨天查重官方例外)消费。
"""

from typing import Dict, Optional


def builtin_source_name(source_id: str) -> str:
    """没有抓取器类的内建 id(系统源、已下线源的墓碑)在目录文件里登记的名称;不是内建 id 返回空串。

    源目录读服务在函数内延迟导入(同本模块其它函数:``models.db`` 导入本模块,顶层导入会成环)。
    """
    try:
        from services import source_catalog

        return source_catalog.builtin_name(source_id)
    except Exception:  # noqa: BLE001 - 取名失败绝不阻断展示/检索主流程
        return ""


# ── 信息角色(官方/媒体/个人/榜单)──
# 三个 scope 集合与判定序**必须**与 frontend/src/sourceTaxonomy.js 保持逐字一致
# (前端是展示半边,这里是日报权威机械层的判定半边;改一处须同步另一处)。
PERSONAL_SCOPES = frozenset({
    "personal_commentary", "expert_commentary", "executive_commentary", "expert_newsletter",
})
LEADERBOARD_SCOPES = frozenset({
    "community", "developer_community", "research_community", "forum",
    "ai_benchmark_platform", "ai_benchmark_analysis",
})
MEDIA_SCOPES = frozenset({"ai_media", "tech_media"})

# 缺少任何可考策展元数据的源不给官方待遇,统一按媒体处理。
DEFAULT_SOURCE_ROLE = "media"


def _role_from_metadata(scope: str, tier: str, *, fallback: str) -> str:
    if tier == "tier2_personal_social" or scope in PERSONAL_SCOPES:
        return "personal"
    if scope in LEADERBOARD_SCOPES:
        return "leaderboard"
    if scope in MEDIA_SCOPES or tier == "tier1_curated":
        return "media"
    return fallback


def source_role(
    source_id: str,
    *,
    source_scope: Optional[str] = None,
    provenance_tier: Optional[str] = None,
) -> str:
    """source_id → 信息角色 'official' | 'media' | 'personal' | 'leaderboard'。

    判定序与前端 sourceRoleOf 一致:个人→榜单→媒体→官方。调用方已持有的
    SourceConfig 元数据优先，其次查预设源目录，再以 Podcast 内建目录兜底；三处都
    缺失才回落 media，权威加成只授予身份可考的策展源。
    """
    if not source_id:
        return DEFAULT_SOURCE_ROLE
    # Runtime SourceConfig metadata is authoritative when the caller already has
    # it.  Empty metadata on an arbitrary config source must not grant the
    # registry-only official fallback.
    if source_scope is not None or provenance_tier is not None:
        normalized_scope = str(source_scope or "")
        normalized_tier = str(provenance_tier or "")
        return _role_from_metadata(
            normalized_scope,
            normalized_tier,
            fallback=(
                "official"
                if normalized_scope or normalized_tier
                else DEFAULT_SOURCE_ROLE
            ),
        )
    # Curated Podcast IDs deliberately are not registry classes: all execute via
    # the shared generic_podcast_rss template.  The immutable catalog is a cheap
    # fallback for callers that do not already hold their SourceConfig row.
    try:
        from services import source_catalog

        preset = source_catalog.registry_view(source_id)
        catalog_source = (
            None if preset is not None else source_catalog.podcast_catalog_source(source_id)
        )
    except Exception:  # noqa: BLE001 - 判定失败绝不阻断日报 / 早报主流程
        preset = catalog_source = None
    if preset is not None:
        return _role_from_metadata(
            preset.source_scope,
            preset.provenance_tier,
            fallback="official",
        )
    if catalog_source is not None:
        return _role_from_metadata(
            str(catalog_source.source_scope or ""),
            str(catalog_source.provenance_tier or ""),
            fallback="official",
        )
    return DEFAULT_SOURCE_ROLE


def _static_source_name(source_id: str) -> str:
    """前两级取名:预设源目录的 name → 兜底映射;都没有返回空串(不碰数据库)。

    延迟导入源目录(首次调用触发 impl/ 扫描),避免服务层在 import 期背上抓取器依赖。
    """
    try:
        from services import source_catalog

        preset = source_catalog.registry_view(source_id)
        name = preset.name if preset is not None else ""
        if name:
            return str(name)
    except Exception:  # noqa: BLE001 - 取名失败绝不阻断展示/检索主流程
        pass
    return builtin_source_name(source_id)


def friendly_source_name(source_id: str) -> str:
    """source_id → 读者可读来源名:现役源取预设源目录的 name,其余查兜底映射,最后回落原 id。"""
    if not source_id:
        return source_id
    name = _static_source_name(source_id)
    if name:
        return name
    # 第三级兜底(v3.40):配置源(用户自定源/X config 源等)不在注册表与兜底表,
    # 查 source_configs 行取展示名——否则问答上下文块头/引用出处显示裸 id。
    name = _config_source_name(source_id)
    return name or source_id


def friendly_source_names(source_ids, session=None) -> Dict[str, str]:
    """批量版 :func:`friendly_source_name`(issue #184 台账分面):前两级逐个取,剩下的配置源
    一次查询取名(传入 session 就复用调用方的,不再每个 id 各开一次);取不到的回落原 id。"""
    names: Dict[str, str] = {}
    pending = []
    for source_id in dict.fromkeys(sid for sid in source_ids if sid):
        name = _static_source_name(source_id)
        if name:
            names[source_id] = name
        else:
            pending.append(source_id)
    if pending:
        config_names = _config_source_names(pending, session)
        for source_id in pending:
            names[source_id] = config_names.get(source_id) or source_id
    return names


def _config_source_names(source_ids, session=None) -> Dict[str, str]:
    """一次查询取一批配置源的展示名;任何失败静默返回空映射(取名绝不阻断主流程)。"""
    try:
        import json

        from sqlalchemy import bindparam, func, literal_column
        from sqlmodel import Session, select

        from models.db import SourceConfigRecord

        unique_ids = list(dict.fromkeys(str(s) for s in source_ids if s))
        if not unique_ids:
            return {}

        def _query(active_session: Session):
            if active_session.connection().dialect.name == "sqlite":
                param = bindparam("cfg_src_names_json", json.dumps(unique_ids, ensure_ascii=False))
                subq = select(literal_column("value")).select_from(func.json_each(param))
                stmt = select(SourceConfigRecord.source_id, SourceConfigRecord.name).where(
                    SourceConfigRecord.source_id.in_(subq)
                )
            else:
                stmt = select(SourceConfigRecord.source_id, SourceConfigRecord.name).where(
                    SourceConfigRecord.source_id.in_(unique_ids)
                )
            return active_session.exec(stmt).all()

        if session is not None:
            rows = _query(session)
        else:
            from api import deps

            sink = deps.get_db_sink()
            if sink is None:
                return {}
            with Session(sink.engine) as own:
                rows = _query(own)
        return {str(sid): str(name) for sid, name in rows if name}
    except Exception:  # noqa: BLE001 - 同上
        return {}


def _config_source_name(source_id: str) -> str:
    """SourceConfigRecord.name 兜底查询;任何失败(无 DB/无行)静默返回空串。"""
    try:
        from sqlmodel import Session

        from api import deps
        from models.db import SourceConfigRecord

        sink = deps.get_db_sink()
        if sink is None:
            return ""
        with Session(sink.engine) as session:
            record = session.get(SourceConfigRecord, source_id)
            return str(record.name) if record is not None and record.name else ""
    except Exception:  # noqa: BLE001 - 同上,兜底取名绝不抛
        return ""
