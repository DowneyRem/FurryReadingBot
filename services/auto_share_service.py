"""自动私密分享：下载后超时未选择分享方式，按私密分享发到频道。

- 只处理 txt（zip / 作者整包没有分享按钮，不会进待办）；
- 私密分享（``public=False``）：caption 署名匿名，且**不加**「下载作者」次数
  （`ShareService` 只在 ``public`` 时调 ``add_share_bonus``）；
- 到点先 ``claim`` 取走待办再发送：这期间用户点了任一分享按钮，待办已被取消，
  这里取不到就什么都不做；取走即删，并发也只有一次能发。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from services.share_service import (
	ShareRequest,
	ShareResult,
	ShareService,
	ShareUploadCallback,
)
from storage.auto_share import AutoShareStore, get_auto_shares
from utils.json import JsonDict


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AutoShareTask:
	"""一条待执行的自动私密分享：``delay_seconds`` 秒后执行。"""

	cache_key: str
	kind: str
	item_id: str
	file_type: str = "txt"
	user_id: str = ""
	user_name: str = ""
	delay_seconds: float = 0.0


@dataclass(frozen=True)
class AutoShareOutcome:
	"""一次到期执行的结果；``task`` / ``result`` 为空 = 待办已取消或已被取走。"""

	task: AutoShareTask | None = None
	result: ShareResult | None = None


def _task_from_row(row: JsonDict) -> AutoShareTask:
	return AutoShareTask(
		cache_key=str(row.cache_key or ""),
		kind=str(row.kind or ""),
		item_id=str(row.item_id or ""),
		file_type=str(row.file_type or "txt"),
		user_id=str(row.user_id or ""),
		user_name=str(row.user_name or ""),
		delay_seconds=float(row.delay_seconds or 0.0),
	)


class AutoShareService:
	"""自动私密分享的用例入口。"""

	def __init__(
		self,
		store: AutoShareStore | None = None,
		share: ShareService | None = None,
	) -> None:
		self._store = store
		self._share = share

	@property
	def store(self) -> AutoShareStore:
		if self._store is None:
			self._store = get_auto_shares()
		return self._store

	@property
	def share_service(self) -> ShareService:
		if self._share is None:
			self._share = ShareService()
		return self._share

	def schedule(
		self,
		kind: str,
		item_id: str | int,
		file_type: str = "txt",
		*,
		user_id: str | int | None = None,
		user_name: str = "",
	) -> AutoShareTask:
		"""下载成功：登记待办（覆盖旧窗口），返回要等待的任务。"""
		row = self.store.schedule(
			kind, item_id, file_type, user_id=user_id, user_name=user_name)
		return _task_from_row(row)

	def cancel(self, kind: str, item_id: str | int, file_type: str = "txt") -> bool:
		"""用户已经做了分享选择（公开 / 私密 / 拒绝）：撤掉待办。"""
		return self.store.cancel(kind, item_id, file_type)

	def pending(self) -> tuple[AutoShareTask, ...]:
		"""还没执行的待办（进程重启后恢复用）。"""
		return tuple(_task_from_row(row) for row in self.store.pending())

	async def run(
		self,
		cache_key: str,
		*,
		upload: ShareUploadCallback,
	) -> AutoShareOutcome:
		"""到点执行：取走待办 → 私密分享。

		待办已被取消 / 还没到点（被新窗口刷新）返回空 outcome，不发送。
		"""
		row = self.store.claim(cache_key)
		if not row:
			return AutoShareOutcome()
		task = _task_from_row(row)
		user_id = task.user_id if task.user_id.isdigit() else None
		request = ShareRequest(
			kind=task.kind,
			item_id=task.item_id,
			file_type=task.file_type,
			# 私密分享：匿名署名 + 不加「下载作者」次数
			public=False,
			user_id=int(user_id) if user_id else None,
			user_name=task.user_name,
		)
		result = await self.share_service.share(request, upload=upload)
		logger.info(
			"自动私密分享 %s → %s（私密分享不加下载作者次数）",
			task.cache_key, result.status)
		return AutoShareOutcome(task=task, result=result)