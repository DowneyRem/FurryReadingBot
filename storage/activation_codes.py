"""会员激活码存储：按档位分池生成、一码只能用一次、作废与统计。

安全语义：

  - **生成**：`secrets`（CSPRNG）从 32 字符字母表里随机取，字符集去掉了易混的
    ``0O1I``；默认 5 组 × 4 = 20 字符，空间约 ``32^20 ≈ 2^100``，撞不出来；
  - **入库去重**：以规范化后的码作为 JSON 的键（唯一约束），重复就重抽；
  - **时长只信元数据**：码字符串本身不带月数，`plan_months` 存在记录里，
    改前缀骗不了时长；``PLAN_LIFETIME``（``-1``）表示永久会员，
    ``PLAN_NONE``（``0``）只是「非会员」的展示约定，**不能**作为激活码档位；
  - **一次性**：`mark_used()` 在跨进程文件锁内复查 `status == unused` 再写，
    并发抢同一个码只有一个请求能成功。
  - **输入归一化**：NFKC（全角 → 半角）+ 大写 + 去空白/分隔符，用户手抄 / 粘贴更宽容。

数据结构（``DATA_KEY = "codes"``，键 = 规范化后的码 ``XXXX-XXXX-...``）：

	"K7M2-9PWH-3XNQ-T8BR-A3CD": {
		"code": "K7M2-9PWH-3XNQ-T8BR-A3CD",
		"plan_months": 1,            # -1 = 永久，>0 = 月数，0 非法
		"status": "unused" | "used" | "revoked",
		"tg_user_id": "",            # 激活后写入，绑定第一个激活的人
		"activated_at": "",
		"expires_at": "",            # 激活时算出的会员到期时间；永久码为空串
		"created_at": "ISO 时间",
		"order_no": ""               # 可选：爱发电订单号，方便对账
	}

状态未知的脏数据按 ``revoked`` 读（宁可用不了，也不让坏数据被激活）。
"""

from __future__ import annotations

import logging
import secrets
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from storage.json_store import JsonStore, config_default
from utils.json import JsonDict, to_int
from utils.time import to_iso, utc_now_iso


logger = logging.getLogger(__name__)

# 去掉易混字符 0/O、1/I：不在表里，用户手抄不容易错（32 个字符）
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
GROUP_LEN = 4
# 规范化时接受的长度范围：够长（防撞库）又不至于写错就整个丢
MIN_CODE_CHARS = 16
MAX_CODE_CHARS = 32
CODE_CHARS = frozenset(ALPHABET)
# 用户输入里允许夹带的空白与分隔符（粘贴时常带空格）
_SEPARATORS = frozenset("- \t\r\n\u3000")

# 档位哨兵：-1 = 永久会员；0 = 非会员（仅展示用，不能作为码的档位）
PLAN_LIFETIME = -1
PLAN_NONE = 0

STATUS_UNUSED = "unused"
STATUS_USED = "used"
STATUS_REVOKED = "revoked"
STATUSES = (STATUS_UNUSED, STATUS_USED, STATUS_REVOKED)

# 生成时最多重试次数（相对目标数量的倍数）：唯一约束冲突概率极低，撞满说明随机源坏了
_COLLISION_FACTOR = 100


def mask_code(code: str) -> str:
	"""日志脱敏：只保留前 4 位，避免完整激活码落盘泄露。"""
	text = str(code or "")
	return f"{text[:4]}…" if text else ""


def normalize_code(raw: Any) -> str:
	"""把用户输入规范化为 ``XXXX-XXXX-...``；格式不对返回空串。

	先做 NFKC（全角字母 / 数字 / 连接号转半角），再大写化、去掉空白与分隔符，
	逐字符校验（必须在 ``ALPHABET`` 里），长度必须在 16～32 之间；
	最后按每组 4 个字符重新分段。
	"""
	text = "".join(
		ch for ch in unicodedata.normalize("NFKC", str(raw or "")).upper()
		if ch not in _SEPARATORS)
	if not (MIN_CODE_CHARS <= len(text) <= MAX_CODE_CHARS):
		return ""
	if any(ch not in CODE_CHARS for ch in text):
		return ""
	return "-".join(text[i:i + GROUP_LEN] for i in range(0, len(text), GROUP_LEN))


def generate_code(groups: int = 5, group_len: int = GROUP_LEN) -> str:
	"""用 CSPRNG 生成一个激活码（``XXXX-XXXX-...``）；默认 5 组 × 4 = 20 字符。"""
	parts = [
		"".join(secrets.choice(ALPHABET) for _ in range(group_len))
		for _ in range(groups)
	]
	return "-".join(parts)


def _valid_plan(plan: int) -> bool:
	"""码的档位是否合法：``PLAN_LIFETIME``（-1）或正整数；0 / 更小的负数非法。"""
	return plan == PLAN_LIFETIME or plan > 0


class ActivationCodeStore(JsonStore):
	"""激活码表：生成 / 查询 / 原子占用 / 作废 / 统计。"""

	DATA_KEY = "codes"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "activation_codes.json"
		super().__init__(path)

	# ----- JsonStore 钩子 -----

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		code = normalize_code(info.get("code") or "")
		plan = to_int(info.get("plan_months"))
		if not code or not _valid_plan(plan):
			return None
		status = str(info.get("status") or STATUS_UNUSED).strip().lower()
		if status not in STATUSES:
			logger.warning(
				"激活码 %s 状态 %r 无法识别，按作废处理", mask_code(code), status)
			status = STATUS_REVOKED
		return JsonDict(
			code=code,
			plan_months=plan,
			status=status,
			tg_user_id=str(info.get("tg_user_id") or ""),
			activated_at=str(info.get("activated_at") or ""),
			expires_at=str(info.get("expires_at") or ""),
			created_at=str(info.get("created_at") or ""),
			order_no=str(info.get("order_no") or ""),
		)

	# ----- 生成 -----

	def generate(
		self,
		plan_months: int,
		count: int = 1,
		*,
		groups: int | None = None,
		group_len: int | None = None,
		order_no: str = "",
	) -> list[str]:
		"""生成 ``count`` 个未使用的码并落盘；返回规范化后的码列表。

		CSPRNG 随机 + 与已有记录（以及本批已抽出的码）比对，冲突就重抽；
		整批只写一次盘。``plan_months`` / ``count`` 非法直接抛 ``ValueError``。
		"""
		months = int(plan_months)
		total = int(count)
		if not _valid_plan(months):
			raise ValueError(
				f"plan_months 必须为 -1（永久）或正整数：{plan_months!r}")
		if total <= 0:
			raise ValueError(f"count 必须为正整数：{count!r}")
		groups = int(config_default(groups, "ACTIVATION_CODE_GROUPS"))
		group_len = int(config_default(group_len, "ACTIVATION_CODE_GROUP_LEN"))
		if not (MIN_CODE_CHARS <= groups * group_len <= MAX_CODE_CHARS):
			raise ValueError(
				f"激活码长度 {groups}×{group_len}={groups * group_len} "
				f"不在 {MIN_CODE_CHARS}～{MAX_CODE_CHARS} 之间（改配置会读不回旧码）")
		created_at = utc_now_iso()
		note = str(order_no or "")

		with self._lock:
			self._maybe_reload()
			codes: list[str] = []
			pending: set[str] = set()
			attempts = 0
			limit = total * _COLLISION_FACTOR
			while len(codes) < total:
				attempts += 1
				if attempts > limit:
					raise RuntimeError("激活码生成连续冲突，随机源可能异常")
				code = generate_code(groups, group_len)
				if code in self._items or code in pending:
					continue
				pending.add(code)
				codes.append(code)
			for code in codes:
				self._items[code] = JsonDict(
					code=code,
					plan_months=months,
					status=STATUS_UNUSED,
					tg_user_id="",
					activated_at="",
					expires_at="",
					created_at=created_at,
					order_no=note,
				)
			self._persist()
		logger.info("生成激活码 plan=%s count=%s", months, len(codes))
		return codes

	# ----- 读 -----

	def lookup(self, raw_code: str) -> JsonDict | None:
		"""按用户输入查一条码（自动规范化）；不存在返回 None。"""
		code = normalize_code(raw_code)
		if not code:
			return None
		with self._lock:
			self._maybe_reload()
			item = self._items.get(code)
			return JsonDict.from_obj(item) if item else None

	def stats(self) -> dict[int, JsonDict]:
		"""各档位的码池统计：``{月数: {unused, used, revoked, total}}``，按月数升序。"""
		with self._lock:
			self._maybe_reload()
			buckets: dict[int, JsonDict] = {}
			for item in self._items.values():
				plan = to_int(item.get("plan_months"))
				if plan <= 0:
					continue
				bucket = buckets.setdefault(
					plan, JsonDict(unused=0, used=0, revoked=0, total=0))
				status = str(item.get("status") or "")
				if status in STATUSES:
					bucket[status] += 1
				bucket["total"] += 1
			return {plan: buckets[plan] for plan in sorted(buckets)}

	def export_unused(self, plan_months: int) -> list[str]:
		"""导出某档位所有未使用的码（排序后返回），用于粘贴到爱发电码池。"""
		with self._lock:
			self._maybe_reload()
			return sorted(
				str(item.get("code") or key)
				for key, item in self._items.items()
				if to_int(item.get("plan_months")) == int(plan_months)
				and str(item.get("status") or "") == STATUS_UNUSED
			)

	# ----- 写 -----

	def mark_used(
		self,
		raw_code: str,
		user_id: str | int,
		*,
		now: datetime,
		expires_at: datetime | None,
	) -> bool:
		"""原子占用：只有 ``unused`` 才能改成 ``used`` 并绑定用户；并发只有一个成功。

		``expires_at`` 传 ``None`` 表示永久码（记录里的 ``expires_at`` 留空串）。
		"""
		code = normalize_code(raw_code)
		if not code:
			return False
		with self._lock:
			self._maybe_reload()
			item = self._items.get(code)
			if not item or str(item.get("status") or "") != STATUS_UNUSED:
				return False
			item["status"] = STATUS_USED
			item["tg_user_id"] = str(user_id)
			item["activated_at"] = to_iso(now)
			item["expires_at"] = to_iso(expires_at) if expires_at is not None else ""
			self._persist()
			return True

	def release(self, raw_code: str) -> bool:
		"""激活事务回滚：把刚占用的码退回 ``unused``（仅当它仍是 ``used``）。

		只给 ``MembershipService.activate`` 在「码已占用但会员写入失败」时用；
		恢复成未使用后，用户重试仍能激活成功，不会白丢一张码。
		"""
		code = normalize_code(raw_code)
		if not code:
			return False
		with self._lock:
			self._maybe_reload()
			item = self._items.get(code)
			if not item or str(item.get("status") or "") != STATUS_USED:
				return False
			item["status"] = STATUS_UNUSED
			item["tg_user_id"] = ""
			item["activated_at"] = ""
			item["expires_at"] = ""
			self._persist()
			return True

	def set_status(self, raw_code: str, status: str) -> JsonDict | None:
		"""把码改成指定状态，返回**修改前**的记录；不存在返回 None，状态没变不写盘。"""
		code = normalize_code(raw_code)
		if not code or status not in STATUSES:
			return None
		with self._lock:
			self._maybe_reload()
			item = self._items.get(code)
			if not item:
				return None
			previous = JsonDict.from_obj(item)
			if str(item.get("status") or "") == status:
				return previous
			item["status"] = status
			self._persist()
			return previous


_default_store: ActivationCodeStore | None = None


def get_activation_codes() -> ActivationCodeStore:
	"""进程内共享的激活码存储。"""
	global _default_store
	if _default_store is None:
		_default_store = ActivationCodeStore()
	return _default_store

