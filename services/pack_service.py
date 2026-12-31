"""WebDAV 合集打包：解析时间段、调用导出脚本、维护长期缓存。

只负责「算出要打包什么、打包到哪、缓存是否命中」；
Telegram 上传与提示留在 handler（本模块不 import telegram）。

时间段格式（大小写不敏感）：

	26 / 2026      全年
	26H1 / 2026H1  上半年（H2 同理）
	26S1 / 2026S1  第 1 季度（1~3 月，S2 / S3 / S4 各 3 个月）
	2601 / 202601  该月

合法年份：2 位 ``20-50``（→ 2020-2050），4 位 ``2020-2050``。

缓存：成功后由调用方 ``remember()`` 写入 ``pack:<名称>``：
已经走完的时间段永久有效；当前时间段（还在新增文件）只留 `CURRENT_PERIOD_TTL_DAYS`，
过期后可重新打包。上传成功后由 handler 调 ``cleanup()`` 只删 zip，
月份目录留下，同一年再打更小的时间段时直接复用。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from infra.files import remove_file
from services.webdav_export_service import collection_name, export as default_export
from storage.file_cache import FileCacheStore, get_file_cache
from utils.time import utc_now


logger = logging.getLogger(__name__)

YEAR_MIN_2 = 20
YEAR_MAX_2 = 50
YEAR_MIN_4 = 2020
YEAR_MAX_4 = 2050
# Telegram Bot API 单文件上限；超过先提示，不上传
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# 当前时间段（当年 / 当前半年 / 当前季度 / 当前月）还在新增文件，
# 缓存只留 `CURRENT_PERIOD_TTL_DAYS`；已经走完的时间段不再变化，永久缓存。
CURRENT_PERIOD_TTL_DAYS = 1
CACHE_PREFIX = "pack"
_SEMESTER = re.compile(r"(\d{2}|\d{4})H([12])")
_QUARTER = re.compile(r"(\d{2}|\d{4})S([1-4])")

# 单进程内只允许一个未命中缓存的合集打包（含后面的上传）。
# 事件循环是单线程的，布尔标记即可，避免 asyncio.Lock 绑死在某个循环上。
# 命中缓存不占这个名额。handler 可以先 try_acquire，再 pack(locked=True)，
# 上传结束后 release；直接 pack() 时名额只盖住导出本身。
_running = False


class PackError(Exception):
	"""打包失败的基类；handler 统一按它给用户提示。"""


class PackBusyError(PackError):
	"""已有打包任务在进行。"""


class PackConfigError(PackError):
	"""打包前置条件不满足（例如未配置 WEBDAV_BASEURL）。"""


@dataclass(frozen=True)
class PackPeriod:
	"""一次打包的时间段；``name`` 同时用作合集名与缓存名。"""

	year: int
	half: int | None = None
	month: int | None = None
	quarter: int | None = None

	@property
	def name(self) -> str:
		return collection_name(
			self.year, self.half, self.month, self.quarter)

	@property
	def title(self) -> str:
		if self.month is not None:
			return f"{self.year} 年 {self.month:02d} 月"
		if self.quarter is not None:
			return f"{self.year} 第{self.quarter}季度"
		if self.half == 1:
			return f"{self.year} 上半年"
		if self.half == 2:
			return f"{self.year} 下半年"
		return f"{self.year} 全年"

	@property
	def cache_key(self) -> str:
		return f"{CACHE_PREFIX}:{self.name}"

	def is_finished(self, today: date | None = None) -> bool:
		"""时间段是否已经走完：结束时不再新增文件，可永久缓存。"""
		current = today or utc_now().date()
		if self.month is not None:
			return (self.year, self.month) < (current.year, current.month)
		if self.quarter is not None:
			end_month = self.quarter * 3
			return (self.year, end_month) < (current.year, current.month)
		if self.half is not None:
			end_month = 6 if self.half == 1 else 12
			return (self.year, end_month) < (current.year, current.month)
		return self.year < current.year

	def cache_ttl_days(self, today: date | None = None) -> float | None:
		"""永久缓存返回 None；当前时间段（还在新增）返回 `CURRENT_PERIOD_TTL_DAYS`。"""
		if self.is_finished(today):
			return None
		return CURRENT_PERIOD_TTL_DAYS


def _year(token: str) -> int | None:
	"""2 位年份映射到 20xx，4 位年份原样；超出范围返回 None。"""
	if not token.isdigit():
		return None
	value = int(token)
	if len(token) == 2:
		return 2000 + value if YEAR_MIN_2 <= value <= YEAR_MAX_2 else None
	if len(token) == 4:
		return value if YEAR_MIN_4 <= value <= YEAR_MAX_4 else None
	return None


def parse_period(text: str) -> PackPeriod | None:
	"""解析 `/pack` 参数；无法识别返回 None。"""
	value = (text or "").strip().upper()
	if not value:
		return None

	match = _QUARTER.fullmatch(value)
	if match:
		year = _year(match.group(1))
		if year is None:
			return None
		return PackPeriod(year, quarter=int(match.group(2)))

	match = _SEMESTER.fullmatch(value)
	if match:
		year = _year(match.group(1))
		return PackPeriod(year, half=int(match.group(2))) if year else None

	if not value.isdigit():
		return None

	if len(value) == 6:
		year, month = int(value[:4]), int(value[4:])
		if YEAR_MIN_4 <= year <= YEAR_MAX_4 and 1 <= month <= 12:
			return PackPeriod(year, month=month)
		return None

	if len(value) == 4:
		# 先当 4 位年份（2026）；不合法再当 YYMM（2601）
		year = _year(value)
		if year is not None:
			return PackPeriod(year)
		month = int(value[2:])
		year = _year(value[:2])
		if year is not None and 1 <= month <= 12:
			return PackPeriod(year, month=month)
		return None

	if len(value) == 2:
		year = _year(value)
		return PackPeriod(year) if year is not None else None

	return None


@dataclass(frozen=True)
class PackResult:
	"""一次打包的结果；上传由 handler 根据 ``path`` / ``file_id`` 决定。"""

	period: PackPeriod
	file_id: str = ""
	path: Path | None = None
	folder: Path | None = None
	filename: str = ""
	size: int = 0
	empty: bool = False
	too_large: bool = False
	from_cache: bool = False
	failed: tuple[str, ...] = ()


class PackService:
	"""打包入口；``export_func`` 与 ``cache`` 供测试注入。"""

	def __init__(
		self,
		*,
		export_func=default_export,
		cache: FileCacheStore | None = None,
		today=None,
	) -> None:
		self._export = export_func
		self._cache = cache or get_file_cache()
		self._today = today or (lambda: utc_now().date())

	def cached_file(self, period: PackPeriod) -> str:
		"""有效缓存里的 file_id；没有则返回空串。不占打包名额。"""
		cached = self._cache.get_valid(period.cache_key)
		if cached is None or not cached.file_id:
			return ""
		return str(cached.file_id)

	def try_acquire(self) -> bool:
		"""占住唯一的合集打包名额。已经有人在打时返回 False。"""
		global _running
		if _running:
			return False
		_running = True
		return True

	def release(self) -> None:
		"""归还合集打包名额。重复归还无效果。"""
		global _running
		_running = False

	async def pack(
		self, period: PackPeriod, *, force: bool = False,
		locked: bool = False,
	) -> PackResult:
		"""打包一个时间段；命中长期缓存时直接返回 file_id。

		``locked=True`` 表示调用方已经 ``try_acquire``。这里不再抢名额，
		结束时也不释放，方便调用方把上传算进同一个名额。
		"""
		if not force:
			cached = self._cache.get_valid(period.cache_key)
			if cached is not None and cached.file_id:
				return PackResult(
					period,
					file_id=str(cached.file_id),
					filename=str(
						cached.file_name or f"{period.name}.zip"),
					from_cache=True,
				)

		owns_lock = False
		if not locked:
			if not self.try_acquire():
				raise PackBusyError("已有打包任务在进行")
			owns_lock = True
		try:
			try:
				result = await self._export(
					period.year, period.half, month=period.month,
					quarter=period.quarter, quiet=True)
			except RuntimeError as error:
				raise PackConfigError(str(error)) from error

			if result.downloaded + result.skipped == 0:
				return PackResult(
					period, folder=Path(result.folder), empty=True,
					failed=result.failed)

			path = Path(result.path)
			size = path.stat().st_size if path.is_file() else 0
			common = dict(
				path=path,
				folder=Path(result.folder),
				filename=f"{period.name}.zip",
				size=size,
				failed=result.failed,
			)
			# 超过 Telegram 上限：只提示，不上传
			return PackResult(
				period, too_large=size > MAX_UPLOAD_BYTES, **common)
		except PackError:
			raise
		except Exception as error:
			logger.exception("打包失败 period=%s", period.name)
			raise PackError(f"打包失败：{error}") from error
		finally:
			if owns_lock:
				self.release()

	def remember(
		self, period: PackPeriod, file_id: str, *,
		filename: str = "",
	) -> None:
		"""打包成功后写缓存：已结束时间段永久，当前时间段按 `CURRENT_PERIOD_TTL_DAYS`。"""
		if not file_id:
			return
		common = dict(
			file_name=filename or f"{period.name}.zip",
			caption=f"{period.title}合集",
		)
		ttl = period.cache_ttl_days(self._today())
		if ttl is None:
			self._cache.set(
				period.cache_key, file_id, persistent=True, **common)
			return
		self._cache.set(period.cache_key, file_id, ttl_days=ttl, **common)

	def forget(self, period: PackPeriod) -> None:
		"""删除缓存；file_id 失效时由 handler 调用。"""
		self._cache.delete(period.cache_key)

	async def cleanup(self, result: PackResult) -> None:
		"""只删 zip。有小说的月份目录留下，同一年再打其他时间段时复用。

		一次文件都没有的空目录删掉。有失败文件时目录（含 ``.part``）也留下。
		"""
		targets = []
		if result.path is not None and result.path != result.folder:
			targets.append(result.path)
		if result.folder is not None and result.empty and not result.failed:
			targets.append(result.folder)
		if targets:
			await remove_file(targets)


_default_service: PackService | None = None


def get_pack_service() -> PackService:
	"""进程内共享的打包服务。"""
	global _default_service
	if _default_service is None:
		_default_service = PackService()
	return _default_service
