"""storage 装配：名单单例 + 各使用方的默认注入。

`storage/` 是唯一的持久化层：只有它读写 JSON，上层只调语义方法。
名单由 `get_lists()` 提供进程内唯一实例，策略 / 申请 / 下载 / 审核四处共用。

运行：.venv\\Scripts\\python.exe -m pytest test/test_storage_wiring.py -q
"""

from __future__ import annotations

from policy.author import AuthorPolicy
from services.apply_service import ApplyService
from services.download_service import DownloadService
from services.review_service import ReviewService
from services.share_service import ShareService
from storage import ListManager, get_lists
from storage.download_quotas import DownloadQuotaStore
from storage.members import MemberStore


def test_get_lists_is_singleton() -> None:
	"""同一个进程里反复取到的是同一个对象。"""
	assert get_lists() is get_lists()


def test_get_lists_is_list_manager() -> None:
	assert isinstance(get_lists(), ListManager)


def test_consumers_share_default_lists() -> None:
	"""策略 / 申请 / 下载 / 审核的默认名单是同一个实例。"""
	manager = get_lists()
	assert AuthorPolicy().list_manager is manager
	assert ApplyService().list_manager is manager
	assert DownloadService().list_manager is manager
	assert ReviewService().list_manager is manager


def test_injected_manager_wins(tmp_path) -> None:
	"""显式注入优先于单例，测试仍可完全脱离真实 data/。"""
	own = ListManager(tmp_path)
	assert AuthorPolicy(own).list_manager is own
	assert ApplyService(list_manager=own).list_manager is own
	assert DownloadService(list_manager=own).list_manager is own
	assert ReviewService(list_manager=own).list_manager is own


def test_injected_quota_store_wins(tmp_path) -> None:
	"""下载 / 分享的配额存储都可注入，测试不碰真实 data/。"""
	own = DownloadQuotaStore(path=tmp_path / "download_quotas.json")
	assert DownloadService(quotas=own).quotas is own
	assert ShareService(quotas=own).quotas is own


def test_injected_member_store_wins(tmp_path) -> None:
	"""下载 / 分享读取会员上限的会员存储可注入，测试不碰真实 data/。"""
	own = MemberStore(path=tmp_path / "members.json")
	assert DownloadService(members=own).members is own
	assert ShareService(members=own).members is own
