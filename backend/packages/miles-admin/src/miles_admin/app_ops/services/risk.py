"""运营端风控：风险事件、IP 黑名单与限流规则。"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from miles_admin.app_ops.repositories.risk import (
    IpBlacklistRepository,
    RateLimitRuleRepository,
    RiskEventRepository,
)
from miles_admin.app_ops.schemas.risk import (
    IpBlacklistCreate,
    IpBlacklistOut,
    RateLimitRuleCreate,
    RateLimitRuleOut,
    RateLimitRuleUpdate,
    RiskEventOut,
)
from miles_admin.models import IpBlacklist, RateLimitRule, RiskEvent, RiskSeverity
from miles_common.exceptions import BadRequestError, ConflictError
from miles_common.schema import PageParams, PageResult
from miles_core.risk.enforce import platform_risk_enforcer

_IP_MAX = 64
_RULE_NAME_MAX = 128
_PATTERN_MAX = 255
_RULE_NOT_NULL_FIELDS = ("name", "path_pattern", "scope", "limit_per_minute", "is_active")


def _normalize_ip(raw: object) -> str:
    ip = raw.strip() if isinstance(raw, str) else ""
    if not ip:
        raise BadRequestError("IP 地址不能为空")
    if len(ip) > _IP_MAX:
        raise BadRequestError(f"IP 地址不能超过 {_IP_MAX} 个字符")
    return ip


def _normalize_rule_name(raw: object) -> str:
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        raise BadRequestError("规则名称不能为空")
    if len(name) > _RULE_NAME_MAX:
        raise BadRequestError(f"规则名称不能超过 {_RULE_NAME_MAX} 个字符")
    return name


def _normalize_path_pattern(raw: object) -> str:
    pattern = raw.strip() if isinstance(raw, str) else ""
    if not pattern:
        raise BadRequestError("路径匹配模式不能为空")
    if len(pattern) > _PATTERN_MAX:
        raise BadRequestError(f"路径匹配模式不能超过 {_PATTERN_MAX} 个字符")
    return pattern


def _validate_rule_fields(data: dict) -> dict:
    if "name" in data:
        data["name"] = _normalize_rule_name(data["name"])
    if "path_pattern" in data:
        data["path_pattern"] = _normalize_path_pattern(data["path_pattern"])
    if "scope" in data and data["scope"] not in ("ip", "api_key"):
        raise BadRequestError("scope 仅支持 ip 或 api_key")
    if "limit_per_minute" in data:
        limit = data["limit_per_minute"]
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10000:
            raise BadRequestError("每分钟请求上限须在 1..10000 之间")
    return data


class AdminRiskService:
    """风控事件查询与黑名单/限流规则维护。"""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.risk_events = RiskEventRepository(db)
        self.ip_blacklist = IpBlacklistRepository(db)
        self.rate_limits = RateLimitRuleRepository(db)

    async def list_risk_events(
        self,
        params: PageParams,
        *,
        severity: RiskSeverity | None = None,
        resolved: bool | None = None,
    ) -> PageResult[RiskEventOut]:
        """分页查询风险事件，可按 severity / resolved 筛选。"""
        filters = []
        if severity:
            filters.append(RiskEvent.severity == severity)
        if resolved is not None:
            filters.append(RiskEvent.is_resolved == resolved)
        page = await self.risk_events.list_page(
            page=params.page,
            size=params.size,
            filters=filters,
            order_by=RiskEvent.created_at.desc(),
        )
        return PageResult(
            items=[RiskEventOut.model_validate(r) for r in page.items],
            total=page.total,
            page=page.page,
            size=page.size,
        )

    async def resolve_risk(self, event_id: UUID) -> RiskEventOut:
        """标记风险事件为已处理。"""
        event = await self.risk_events.get_by_id_or_raise(event_id, label="风险事件不存在")
        event.is_resolved = True
        await self.db.flush()
        return RiskEventOut.model_validate(event)

    async def list_ip_blacklist(self, params: PageParams) -> PageResult[IpBlacklistOut]:
        """分页列出 IP 黑名单。"""
        page = await self.ip_blacklist.list_page(
            page=params.page,
            size=params.size,
            order_by=IpBlacklist.created_at.desc(),
        )
        return PageResult(
            items=[IpBlacklistOut.model_validate(r) for r in page.items],
            total=page.total,
            page=page.page,
            size=page.size,
        )

    async def add_ip_blacklist(self, body: IpBlacklistCreate, admin_id: UUID) -> IpBlacklistOut:
        """新增 IP 黑名单并刷新 enforcer 缓存。"""
        ip = _normalize_ip(body.ip_address)
        exists = await self.db.scalar(select(IpBlacklist.id).where(IpBlacklist.ip_address == ip).limit(1))
        if exists:
            raise ConflictError(f"IP「{ip}」已在黑名单中")
        row = await self.ip_blacklist.create(
            ip_address=ip,
            reason=body.reason,
            created_by=admin_id,
        )
        platform_risk_enforcer.invalidate_cache()
        return IpBlacklistOut.model_validate(row)

    async def toggle_ip(self, ip_id: UUID, is_active: bool) -> IpBlacklistOut:
        """启用/禁用黑名单条目。"""
        row = await self.ip_blacklist.get_by_id_or_raise(ip_id, label="记录不存在")
        row.is_active = is_active
        await self.db.flush()
        platform_risk_enforcer.invalidate_cache()
        return IpBlacklistOut.model_validate(row)

    async def list_rate_limits(self, params: PageParams) -> PageResult[RateLimitRuleOut]:
        """分页列出 API 限流规则。"""
        page = await self.rate_limits.list_page(
            page=params.page,
            size=params.size,
            order_by=RateLimitRule.created_at.desc(),
        )
        return PageResult(
            items=[RateLimitRuleOut.model_validate(r) for r in page.items],
            total=page.total,
            page=page.page,
            size=page.size,
        )

    async def create_rate_limit(self, body: RateLimitRuleCreate) -> RateLimitRuleOut:
        """创建限流规则并刷新 enforcer 缓存。"""
        data = _validate_rule_fields(body.model_dump())
        row = await self.rate_limits.create(**data)
        platform_risk_enforcer.invalidate_cache()
        return RateLimitRuleOut.model_validate(row)

    async def update_rate_limit(self, rule_id: UUID, body: RateLimitRuleUpdate) -> RateLimitRuleOut:
        """更新限流规则并刷新 enforcer 缓存。"""
        row = await self.rate_limits.get_by_id_or_raise(rule_id, label="规则不存在")
        data = body.model_dump(exclude_unset=True)
        # 显式 null 不写入 NOT NULL 列（description 可为空），视为未修改
        data = {k: v for k, v in data.items() if k == "description" or v is not None}
        _validate_rule_fields(data)
        for key, value in data.items():
            setattr(row, key, value)
        await self.db.flush()
        platform_risk_enforcer.invalidate_cache()
        return RateLimitRuleOut.model_validate(row)
