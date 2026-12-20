from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


# 每日配额按 UTC+8 自然日重置（不依赖系统 tzdata，固定 +8 偏移）
UTC_PLUS_8 = timezone(timedelta(hours=8))


def utc_now() -> datetime:
	return datetime.now(timezone.utc)


def utc8_now() -> datetime:
	return datetime.now(UTC_PLUS_8)


def utc8_today() -> date:
	return utc8_now().date()


def utc_now_iso() -> str:
	return to_iso(utc_now())


def to_iso(moment: datetime) -> str:
	"""把 datetime 序列化成存储格式（``2026-12-20T08:00:00+0000``，与 ``utc_now_iso`` 一致）。"""
	return moment.strftime("%Y-%m-%dT%H:%M:%S%z")


# 会员月数按固定天数折算：1/3/6/12 个月 → 30/91/182/365 天；
# 其它月数按 30 天/月兜底。固定天数避免「1 月 31 日 +1 月 = 2 月 28 日」这类月末漂移。
PLAN_MONTH_DAYS = {1: 30, 3: 91, 6: 182, 12: 365}
DAYS_PER_MONTH = 30


def plan_days(months: int) -> int:
	"""会员月数折算成天数：已知档位按固定天数，其它按 30 天/月；负数表示扣除。

	注意：``-1`` 在激活码里是「永久会员」哨兵，不是扣 1 个月；
	调用方要先把永久会员分支掉，再对普通月数调用本函数。
	"""
	count = int(months)
	days = PLAN_MONTH_DAYS.get(abs(count), abs(count) * DAYS_PER_MONTH)
	return -days if count < 0 else days


def add_months(moment: datetime, months: int) -> datetime:
	"""按固定天数加月数（不按自然月）：1/3/6/12 个月 → 30/91/182/365 天。"""
	return moment + timedelta(days=plan_days(months))


def parse_iso(s: str) -> datetime | None:
	"""解析存储里的时间字符串，兼容 ``+0000`` 与 ``+00:00``。"""
	if not s:
		return None
	try:
		s = s.strip()
		if len(s) >= 5 and (s[-5] in "+-" and s[-3] != ":"):
			s = s[:-2] + ":" + s[-2:]
		return datetime.fromisoformat(s)
	except Exception:
		return None


def cooldown_remaining(moment: datetime | None, hours: float) -> float:
	"""距离 ``moment + hours`` 还剩多少秒；时间缺失或已过期返回 0。"""
	return remaining_seconds(moment, timedelta(hours=hours))


def cooldown_left(stamp: str, hours: float) -> float:
	"""直接吃存储里的时间字符串：``stamp + hours`` 还剩多少秒。

	空串 / 格式坏 / 已过期都返回 0（调用方按「现在就能申请」处理）；
	省掉每个 Store 再写一遍 ``cooldown_remaining(parse_iso(...), hours)``。
	"""
	return cooldown_remaining(parse_iso(stamp), hours)


def remaining_seconds(moment: datetime | None, window: timedelta) -> float:
	"""距离 ``moment + window`` 还剩多少秒；时间缺失或已过期返回 0。

	冷却（小时）/ 分享冷却（天）/ 材料窗口（分钟）都走这里，
	单位由调用方传进 ``window``，不用各自再写一遍减法。
	"""
	if moment is None:
		return 0.0
	return max(0.0, (moment + window - utc_now()).total_seconds())


def is_expired(stamp: str, *, now: datetime | None = None, missing: bool = False) -> bool:
	"""``expires_at`` 这类「绝对到期时间戳」是否已到期。

	解析失败（空串 / 手写坏）按 ``missing`` 决定：
	cache 传 ``True``（没有到期时间的缓存条目本就该重建），
	``file_cache`` 的旧条目传 ``False``（升级前写入的记录还能继续复用）。

	``now`` 可传入同一批淘汰共用的「当前时间」，避免逐条取时钟。
	"""
	expires = parse_iso(str(stamp or ""))
	if expires is None:
		return missing
	return (now or utc_now()) >= expires


def is_older_than(moment: datetime | None, days: float) -> bool:
	"""``moment`` 是否已经早于「现在 - days 天」（存储层 TTL 淘汰用）。

	时间缺失（``None``，例如升级前的旧数据 / 手写坏字段）返回 ``False``：
	宁可留下一条无法判断时间的记录，也不要静默删掉业务数据。
	``days=0`` 表示「过去的都算过期」，与其它 TTL 的 0 语义一致。
	"""
	return moment is not None and remaining_seconds(
		moment, timedelta(days=days)) <= 0.0


def format_remaining(seconds: float) -> str:
	"""把剩余秒数格式化为「x 天 y 小时」/「x 小时 y 分钟」/「x 分钟」。"""
	minutes = int(seconds // 60) + (1 if seconds % 60 else 0)
	days, minutes = divmod(minutes, 24 * 60)
	hours, minutes = divmod(minutes, 60)
	if days:
		return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
	if hours:
		return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
	return f"{max(minutes, 1)} 分钟"
