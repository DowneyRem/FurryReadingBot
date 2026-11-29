"""WebDAV 归档：下载后先暂存临时区，确认分享后才转入长期区。

只保留一条链路：**单网盘、按 ``root/小说/年/月/文件名`` 归档**。

两段式存储（业务要求「只有确认分享的文件才能长期保存」）：

  - 下载完成 → 上传 ``root/待确认/年/月/文件名``；
  - 用户点分享且发到正式频道、或管理员 ``cfy`` 放行 → ``MOVE`` 到 ``root/小说/年/月/``；
  - 用户拒绝（``snn``）/ 管理员拒绝（``cfn``）→ 删除临时区文件；
  - 一直没确认 → 后台任务按 ``WEBDAV_PENDING_TTL_HOURS`` 清理。

列表 / 下载属于本地导出脚本（`script/webdav_export.py`），不经过这里；
多网盘、加密压缩都不在项目范围内。

临时区的定时清理循环（`cleanup_pending_loop`）也在这里：它只依赖
`WebDAVService.cleanup_pending()`，由 `bot.py` 的 `post_init` 启动、
`post_shutdown` 取消，不需要再单独拆一个模块。

本模块不 import telegram，便于单测；配置在构造时从 `config` 读。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import AsyncIterator, Callable

from infra.webdav import WebDAVClient, WebDAVConfig, join_path


logger = logging.getLogger(__name__)


def _as_utc(moment: datetime) -> datetime:
	"""无时区的时间按 UTC 处理：网盘 getlastmodified 与测试给的都是 UTC。"""
	return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class WebDAVResult:
	"""一次归档的结果。"""

	ok: bool
	remote_path: str = ""
	detail: str = ""


def load_config() -> WebDAVConfig | None:
	"""按当前 ``config`` 构造单网盘配置；未配置返回 ``None``。"""
	from config import (
		WEBDAV_BASEURL,
		WEBDAV_PASSWORD,
		WEBDAV_ROOT,
		WEBDAV_USERNAME,
	)

	if not WEBDAV_BASEURL:
		return None
	return WebDAVConfig(
		base_url=WEBDAV_BASEURL,
		username=WEBDAV_USERNAME,
		password=WEBDAV_PASSWORD,
		root=WEBDAV_ROOT,
	)


class WebDAVService:
	"""分享归档的统一入口；``client_factory`` 供测试注入替身。"""

	def __init__(
		self,
		config: WebDAVConfig | None = None,
		*,
		client_factory: Callable[[WebDAVConfig], WebDAVClient] = WebDAVClient,
		now: datetime | None = None,
		official_dir: str | None = None,
		pending_dir: str | None = None,
		pending_ttl_hours: float | None = None,
	) -> None:
		self._config = config if config is not None else load_config()
		self._factory = client_factory
		self._now = now
		# 默认值只在 config 里定义；测试可显式注入，避免依赖 .env
		from config import (
			WEBDAV_OFFICIAL_DIR,
			WEBDAV_PENDING_DIR,
			WEBDAV_PENDING_TTL_HOURS,
		)

		self._official_dir = (
			official_dir if official_dir is not None else WEBDAV_OFFICIAL_DIR)
		self._pending_dir = (
			pending_dir if pending_dir is not None else WEBDAV_PENDING_DIR)
		self._pending_ttl_hours = float(
			pending_ttl_hours
			if pending_ttl_hours is not None
			else WEBDAV_PENDING_TTL_HOURS)

	@property
	def enabled(self) -> bool:
		return self._config is not None

	def _require_config(self) -> WebDAVConfig:
		"""业务方法统一从这里拿配置：未配置时保持抛 ``RuntimeError`` 的既有契约。"""
		if self._config is None:
			raise RuntimeError("未配置 WEBDAV_BASEURL")
		return self._config

	@asynccontextmanager
	async def _client(self) -> AsyncIterator[WebDAVClient]:
		"""按需建客户端、退出时关闭：上传 / MOVE / DELETE / 清理共用。"""
		client = self._factory(self._require_config())
		try:
			yield client
		finally:
			await client.close()

	def _moment(self) -> datetime:
		return self._now or datetime.now()

	def _dated(self, category: str, *parts: str) -> str:
		"""``root/category/YYYY/MM/...``；category 由调用方决定长期区还是临时区。"""
		moment = self._moment()
		return self._require_config().remote(
			f"{moment.year:04d}", f"{moment.month:02d}", *parts, category=category)

	def remote_path(self, name: str) -> str:
		"""长期区路径：``root/小说/YYYY/MM/文件名``（确认分享后才用）。"""
		filename = PurePosixPath(join_path(name)).name
		return self._dated(self._official_dir, filename)

	def pending_path(self, name: str) -> str:
		"""临时区路径：``root/待确认/YYYY/MM/文件名``（下载完成即上传）。"""
		filename = PurePosixPath(join_path(name)).name
		return self._dated(self._pending_dir, filename)

	def official_path(self, pending_remote: str) -> str:
		"""把临时区路径换算成长期区路径；不是临时区路径时抛 ``ValueError``。"""
		config = self._require_config()
		source = join_path(pending_remote)
		prefix = join_path(config.root, self._pending_dir)
		if not source.startswith(prefix + "/"):
			raise ValueError(f"不是临时区路径：{pending_remote}")
		return join_path(config.root, self._official_dir, source[len(prefix):])

	async def _upload_to(
		self, path: str | Path, remote: str
	) -> WebDAVResult:
		"""上传一个文件到指定远端路径；失败不抛，翻译成 ``ok=False``。"""
		source = Path(path)
		if not source.is_file():
			raise FileNotFoundError(source)
		self._require_config()  # 未配置时保持抛 RuntimeError 的既有契约

		try:
			async with self._client() as client:
				await client.upload(source, remote)
		except Exception as error:
			logger.warning(
				"WebDAV 上传失败 %s → %s：%s",
				source.name, remote, error, exc_info=error)
			return WebDAVResult(False, remote, str(error))
		return WebDAVResult(True, remote)

	async def upload(self, path: str | Path) -> WebDAVResult:
		"""上传一个文件到长期区；失败不抛，翻译成 ``ok=False`` 的结果。"""
		remote = self.remote_path(Path(path).name)
		return await self._upload_to(path, remote)

	async def upload_pending(self, path: str | Path) -> WebDAVResult:
		"""上传一个文件到临时区（下载完成、尚未确认分享时）。"""
		remote = self.pending_path(Path(path).name)
		return await self._upload_to(path, remote)

	async def promote(self, remote_path: str) -> WebDAVResult:
		"""把临时区文件 MOVE 到长期区（只改路径，不重传字节）。

		先探测再操作：
		  - 临时区存在 → MOVE（目标同名直接覆盖）；
		  - 临时区不存在、长期区已有 → 视为已转正，不再 MOVE；
		  - 两者都不存在 → ``ok=False``，交给上层 get_file 兜底。
		"""
		self._require_config()
		if not remote_path:
			return WebDAVResult(False, "", "缺少临时区路径")
		try:
			target = self.official_path(remote_path)
		except ValueError as error:
			return WebDAVResult(False, "", str(error))

		try:
			async with self._client() as client:
				if not await client.exists(remote_path):
					if await client.exists(target):
						return WebDAVResult(True, target, "已转正")
					return WebDAVResult(False, target, "临时文件不存在")
				await client.move(remote_path, target)
		except Exception as error:
			logger.warning(
				"WebDAV 转正失败 %s → %s：%s",
				remote_path, target, error, exc_info=error)
			return WebDAVResult(False, target, str(error))
		return WebDAVResult(True, target)

	async def discard(self, remote_path: str) -> WebDAVResult:
		"""删除临时区文件；先探测存在性，已经不存在也算成功（幂等）。"""
		self._require_config()
		if not remote_path:
			return WebDAVResult(False, "", "缺少临时区路径")

		try:
			async with self._client() as client:
				if not await client.exists(remote_path):
					return WebDAVResult(True, remote_path, "已不存在")
				removed = await client.delete(remote_path)
		except Exception as error:
			logger.warning(
				"WebDAV 临时文件删除失败 %s：%s",
				remote_path, error, exc_info=error)
			return WebDAVResult(False, remote_path, str(error))
		return WebDAVResult(True, remote_path, "" if removed else "已不存在")

	async def cleanup_pending(self, *, now: datetime | None = None) -> int:
		"""删除临时区里超过 ``WEBDAV_PENDING_TTL_HOURS`` 的文件，返回删除数量。

		只按 ``getlastmodified`` 判断；缺失 / 解析失败的文件跳过（保守不误删）。
		目录结构固定为 ``root/待确认/年/月/文件``，只遍历两层。
		"""
		if not self.enabled:
			return 0

		cutoff = _as_utc(now or datetime.now(timezone.utc)) - timedelta(
			hours=self._pending_ttl_hours)
		root = self._require_config().remote(category=self._pending_dir)

		removed = 0
		unknown = 0
		async with self._client() as client:
			for year in await client.list(root):
				if not year.is_dir:
					continue
				for month in await client.list(year.path):
					if not month.is_dir:
						continue
					for entry in await client.list(month.path):
						if entry.is_dir:
							continue
						if entry.modified is None:
							unknown += 1
							continue
						if _as_utc(entry.modified) > cutoff:
							continue
						if await client.delete(entry.path):
							removed += 1

		if removed:
			logger.info("WebDAV 临时区已清理 %d 个文件", removed)
		if unknown:
			logger.warning(
				"WebDAV 临时区有 %d 个文件缺少 getlastmodified，未参与清理", unknown)
		return removed


# 扫描间隔：临时区 TTL 以小时计，1 小时扫一次足够
CLEANUP_INTERVAL_SECONDS = 3600


async def cleanup_pending_loop(
	*, interval: float = CLEANUP_INTERVAL_SECONDS
) -> None:
	"""启动先扫一次，之后每 ``interval`` 秒扫一次；未配置 WebDAV 直接退出。

	由 ``bot.py`` 的 ``post_init`` 起后台任务，``post_shutdown`` 取消；
	单次清理失败只记日志，下一轮继续（网盘临时故障不杀死任务）。
	"""
	service = WebDAVService()
	if not service.enabled:
		logger.info("未配置 WEBDAV_BASEURL，跳过临时区清理任务")
		return
	while True:
		try:
			removed = await service.cleanup_pending()
			if removed:
				logger.info("WebDAV 临时区清理完成：%d 个文件", removed)
		except asyncio.CancelledError:
			raise
		except Exception:
			# 网盘临时故障不该让任务退出，下一轮继续
			logger.exception("WebDAV 临时区清理失败")
		await asyncio.sleep(interval)
