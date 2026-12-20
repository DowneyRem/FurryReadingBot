"""会员体系：激活码生成 / 激活 / 作废与手动赠送，以及按用户限流防撞库。

核心规则：

  - **时长只信元数据**：激活时读库里的 ``plan_months``，不信用户说「这是年卡」；
    ``plan_months == PLAN_LIFETIME``（``-1``）是永久会员，定时档位按固定天数折算
    （1/3/6/12 个月 → 30/91/182/365 天，见 ``utils.time.plan_days``）；
  - **一码一用**：`mark_used` 原子占用并绑定第一个激活的 TG 用户；
  - **到期时间叠加**：``max(现在, 当前到期) + 档位天数``——有效期内续费从原到期日往后加，
    已过期则从现在重新起算；永久会员不再消耗其他激活码；
  - **防撞库**：同一用户滑动窗口内最多 ``ACTIVATION_MAX_ATTEMPTS`` 次尝试，
    超限进入冷却；成功激活会清零计数；
  - **事务顺序**：先占用码，再写会员到期时间；会员写入失败时回滚码状态，
    不会让用户白丢一张码；
  - **手动赠送 / 扣减**：`/grant` 正数加、负数扣（扣到 <= 现在即视为到期，档位归 0）；
    永久会员不参与加减。

本模块不 import telegram，便于单测（依赖红线见 docs/04）。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from storage.activation_codes import (
	PLAN_LIFETIME,
	PLAN_NONE,
	STATUS_REVOKED,
	STATUS_UNUSED,
	STATUS_USED,
	ActivationCodeStore,
	get_activation_codes,
	normalize_code,
)
from storage.json_store import config_default
from storage.members import MemberStore, get_members
from utils.json import JsonDict
from utils.time import add_months, plan_days, utc_now


logger = logging.getLogger(__name__)

# 激活结果状态
ACTIVATION_OK = "ok"
ACTIVATION_INVALID = "invalid"
ACTIVATION_USED = "used"
ACTIVATION_REVOKED = "revoked"
ACTIVATION_RATE_LIMITED = "rate_limited"
# 已经是永久会员：不再消耗新的激活码（定时码 / 永久码都一样）
ACTIVATION_LIFETIME = "already_lifetime"

# 作废结果状态
REVOKE_NOT_FOUND = "not_found"
REVOKE_ALREADY = "already_revoked"
REVOKE_DONE = "revoked"

# 手动赠送 / 扣减结果状态
GRANT_OK = "ok"
GRANT_LIFETIME = "lifetime"
GRANT_NO_MEMBERSHIP = "no_membership"

# 内存里最多跟踪多少个用户的尝试记录，超过时顺手清掉过期的
_MAX_TRACKED_USERS = 10000


@dataclass(frozen=True)
class ActivationResult:
	"""一次激活尝试的结果；``ok`` 为 True 时其余字段才有意义。"""

	status: str
	code: str = ""
	plan_months: int = 0
	expires_at: datetime | None = None
	previous_expires_at: datetime | None = None
	retry_after: float = 0.0

	@property
	def ok(self) -> bool:
		return self.status == ACTIVATION_OK


@dataclass(frozen=True)
class RevokeResult:
	"""一次作废操作的结果；``record`` 是作废前的记录（用于提示绑定用户）。"""

	status: str
	record: JsonDict | None = None

	@property
	def ok(self) -> bool:
		return self.status == REVOKE_DONE


@dataclass(frozen=True)
class GrantResult:
	"""一次手动加减会员的结果。

	``duration_days`` 表示这次实际加减的天数（正数加、负数扣）；
	``active`` 表示操作后会员是否仍然有效。
	"""

	status: str
	expires_at: datetime | None = None
	previous_expires_at: datetime | None = None
	plan_months: int = PLAN_NONE
	duration_days: int = 0
	active: bool = False

	@property
	def ok(self) -> bool:
		return self.status == GRANT_OK


@dataclass
class _AttemptState:
	"""单个用户的尝试时间戳与冷却截止时刻（``time.monotonic``）。"""

	attempts: list[float] = field(default_factory=list)
	cooldown_until: float = 0.0


def next_expires_at(
		current: datetime | None, months: int, now: datetime) -> datetime:
	"""叠加规则：有效期内从当前到期日往后加，已过期 / 没有会员从现在起算。

	只接受正的定时月数（固定天数算，见 ``utils.time.plan_days``）；
	永久会员（``PLAN_LIFETIME``）不走这里。
	"""
	plan = int(months)
	if plan <= 0:
		raise ValueError(f"定时档位必须是正整数：{months!r}")
	start = current if current is not None and current > now else now
	return add_months(start, plan)


class ActivationRateLimiter:
	"""按 TG 用户限流：窗口内最多 N 次尝试，超限冷却一段时间。

	内存态（重启清空），只用来挡住「脚本狂试」；``clock`` 默认
	``time.monotonic``，测试里注入假时钟即可。``max_attempts <= 0`` 表示不限流。
	"""

	def __init__(
		self,
		*,
		max_attempts: int | None = None,
		window_seconds: float | None = None,
		cooldown_seconds: float | None = None,
		clock: Callable[[], float] | None = None,
	) -> None:
		self.max_attempts = int(config_default(max_attempts, "ACTIVATION_MAX_ATTEMPTS"))
		self.window_seconds = float(config_default(
			window_seconds, "ACTIVATION_ATTEMPT_WINDOW_SECONDS"))
		self.cooldown_seconds = float(config_default(
			cooldown_seconds, "ACTIVATION_COOLDOWN_SECONDS"))
		self._clock = clock or time.monotonic
		self._states: dict[str, _AttemptState] = {}

	def allow(self, user_id: str | int) -> float:
		"""登记一次尝试：允许返回 0，否则返回还需等待的秒数（同时进入冷却）。"""
		if self.max_attempts <= 0:
			return 0.0
		key = str(user_id)
		now = self._clock()
		if len(self._states) > _MAX_TRACKED_USERS:
			self._prune(now)
		state = self._states.get(key)
		if state is None:
			state = _AttemptState()
			self._states[key] = state
		if state.cooldown_until > now:
			return state.cooldown_until - now
		state.cooldown_until = 0.0
		state.attempts = [
			stamp for stamp in state.attempts
			if now - stamp < self.window_seconds
		]
		if len(state.attempts) >= self.max_attempts:
			state.attempts.clear()
			state.cooldown_until = now + self.cooldown_seconds
			return max(self.cooldown_seconds, 0.0)
		state.attempts.append(now)
		return 0.0

	def reset(self, user_id: str | int) -> None:
		"""激活成功后清除该用户的记录。"""
		self._states.pop(str(user_id), None)

	def clear(self) -> None:
		"""清空全部限流状态（测试 / 手动解封）。"""
		self._states.clear()

	def _prune(self, now: float) -> None:
		"""丢掉冷却已过、窗口内也没有尝试的用户，避免内存无限增长。"""
		alive: dict[str, _AttemptState] = {}
		for key, state in self._states.items():
			in_cooldown = state.cooldown_until > now
			recent = [t for t in state.attempts if now - t < self.window_seconds]
			if in_cooldown or recent:
				state.attempts = recent
				alive[key] = state
		self._states = alive


class MembershipService:
	"""会员激活码编排：生成、激活、作废、赠送、状态查询。"""

	def __init__(
		self,
		*,
		codes: ActivationCodeStore | None = None,
		members: MemberStore | None = None,
		limiter: ActivationRateLimiter | None = None,
		clock: Callable[[], datetime] | None = None,
	) -> None:
		self.codes = codes or get_activation_codes()
		self.members = members or get_members()
		self.limiter = limiter or get_activation_limiter()
		self._now = clock or utc_now

	# ----- 生成 / 作废 / 统计 -----

	def generate(
			self, plan_months: int, count: int = 1, *,
			order_no: str = "") -> list[str]:
		"""生成一批未使用的激活码（按档位入库）。"""
		return self.codes.generate(
			plan_months, count, order_no=order_no)

	def revoke(self, raw_code: str) -> RevokeResult:
		"""作废一张码；已作废 / 不存在的码不重复写盘。"""
		code = normalize_code(raw_code)
		if not code:
			return RevokeResult(REVOKE_NOT_FOUND)
		record = self.codes.lookup(code)
		if record is None:
			return RevokeResult(REVOKE_NOT_FOUND)
		if str(record.get("status") or "") == STATUS_REVOKED:
			return RevokeResult(REVOKE_ALREADY, record)
		previous = self.codes.set_status(code, STATUS_REVOKED)
		if previous is None:
			return RevokeResult(REVOKE_NOT_FOUND)
		logger.info(
			"作废激活码 plan=%s previous=%s",
			record.get("plan_months"), record.get("status"))
		return RevokeResult(REVOKE_DONE, record)

	def stats(self) -> dict[int, JsonDict]:
		"""各档位码池统计（透传存储层）。"""
		return self.codes.stats()

	def export_unused(self, plan_months: int) -> list[str]:
		"""导出某档位未使用的码（用于粘到爱发电码池）。"""
		return self.codes.export_unused(plan_months)

	# ----- 激活 -----

	def activate(self, user_id: str | int, raw_code: str) -> ActivationResult:
		"""校验并激活一张码，把时长叠加写到该用户会员到期时间上。"""
		wait = self.limiter.allow(user_id)
		if wait > 0:
			logger.info("激活尝试过于频繁 user=%s wait=%.0fs", user_id, wait)
			return ActivationResult(ACTIVATION_RATE_LIMITED, retry_after=wait)

		code = normalize_code(raw_code)
		if not code:
			return ActivationResult(ACTIVATION_INVALID)
		record = self.codes.lookup(code)
		if record is None:
			return ActivationResult(ACTIVATION_INVALID)
		status = str(record.get("status") or "")
		if status == STATUS_USED:
			return ActivationResult(ACTIVATION_USED, code)
		if status != STATUS_UNUSED:
			return ActivationResult(ACTIVATION_REVOKED, code)

		plan = int(record.get("plan_months") or 0)
		if not (plan == PLAN_LIFETIME or plan > 0):
			return ActivationResult(ACTIVATION_INVALID, code)

		now = self._now()
		status = self.members.status(user_id, now=now)
		if status.lifetime:
			# 已是永久会员：不再消耗任何码（定时码 / 永久码都一样）
			return ActivationResult(ACTIVATION_LIFETIME, code)

		if plan == PLAN_LIFETIME:
			if not self.codes.mark_used(
					code, user_id, now=now, expires_at=None):
				return ActivationResult(ACTIVATION_USED, code)
			try:
				self.members.set_lifetime(user_id, now=now)
			except Exception:
				self.codes.release(code)
				raise
			self.limiter.reset(user_id)
			logger.info("激活成功（永久） user=%s", user_id)
			return ActivationResult(
				ACTIVATION_OK, code=code, plan_months=PLAN_LIFETIME)

		previous = self.members.expires_at(user_id)
		expires = next_expires_at(previous, plan, now)
		if not self.codes.mark_used(
				code, user_id, now=now, expires_at=expires):
			# 并发抢同一张码：另一个请求先占用了
			return ActivationResult(ACTIVATION_USED, code)
		try:
			self.members.set_expires_at(
				user_id, expires, plan_months=plan, now=now)
		except Exception:
			self.codes.release(code)
			raise
		self.limiter.reset(user_id)
		logger.info(
			"激活成功 user=%s plan=%s expires=%s",
			user_id, plan, expires.isoformat())
		return ActivationResult(
			ACTIVATION_OK,
			code=code,
			plan_months=plan,
			expires_at=expires,
			previous_expires_at=previous,
		)

	# ----- 人工赠送 / 查询 -----

	def grant(self, user_id: str | int, months: int) -> GrantResult:
		"""管理员手动加减会员：正数加、负数扣（按固定天数），永久会员不参与。

		扣减后到期时间 <= 现在即视为到期：``expires_at`` 记成当前时间、档位归 0。
		"""
		plan = int(months)
		if plan == 0:
			raise ValueError(f"months 不能为 0：{months!r}")
		now = self._now()
		status = self.members.status(user_id, now=now)
		if status.lifetime:
			return GrantResult(
				GRANT_LIFETIME, plan_months=PLAN_LIFETIME, active=True)
		previous = self.members.expires_at(user_id)

		if plan > 0:
			expires = next_expires_at(previous, plan, now)
			self.members.set_expires_at(
				user_id, expires, plan_months=plan, now=now)
			days = plan_days(plan)
			logger.info(
				"手动加会员 user=%s months=%s days=%s expires=%s",
				user_id, plan, days, expires.isoformat())
			return GrantResult(
				GRANT_OK,
				expires_at=expires,
				previous_expires_at=previous,
				plan_months=plan,
				duration_days=days,
				active=True,
			)

		days = plan_days(plan)  # 负数
		if not status.active or previous is None:
			return GrantResult(
				GRANT_NO_MEMBERSHIP,
				previous_expires_at=previous,
				duration_days=days)
		new_expiry = previous + timedelta(days=days)
		if new_expiry <= now:
			new_expiry = now
			plan_months = PLAN_NONE
			active = False
		else:
			plan_months = int(status.plan_months or PLAN_NONE)
			active = True
		self.members.set_expires_at(
			user_id, new_expiry, plan_months=plan_months, now=now)
		logger.info(
			"手动减会员 user=%s months=%s days=%s expires=%s active=%s",
			user_id, plan, days, new_expiry.isoformat(), active)
		return GrantResult(
			GRANT_OK,
			expires_at=new_expiry,
			previous_expires_at=previous,
			plan_months=plan_months,
			duration_days=days,
			active=active,
		)

	def member_status(self, user_id: str | int) -> JsonDict:
		"""用户当前会员状态快照（纯查询，不占限流配额）。"""
		return self.members.status(user_id, now=self._now())

	def is_member(self, user_id: str | int) -> bool:
		"""鉴权：``expires_at > 现在`` 才算有效会员。"""
		return bool(self.member_status(user_id).active)


_default_limiter: ActivationRateLimiter | None = None


def get_activation_limiter() -> ActivationRateLimiter:
	"""进程内共享的激活尝试限流器。"""
	global _default_limiter
	if _default_limiter is None:
		_default_limiter = ActivationRateLimiter()
	return _default_limiter


def clear_activation_limiter() -> None:
	"""清空默认限流器的状态（测试 / 手动解封）。"""
	get_activation_limiter().clear()

