"""DownloadQuotaStore：按 TG 用户的每日下载作者配额、公开分享奖励与封顶。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_download_quota.py -q
"""

from __future__ import annotations

import json

from datetime import date

import config

import storage.download_quotas as quota_module
from storage.download_quotas import DownloadQuotaStore


def _store(tmp_path, **kwargs) -> DownloadQuotaStore:
	kwargs.setdefault("daily_limit", 2)
	kwargs.setdefault("share_bonus", 1)
	kwargs.setdefault("max_limit", 5)
	return DownloadQuotaStore(
		path=tmp_path / "download_quotas.json", **kwargs)


def test_default_quota(tmp_path) -> None:
	store = _store(tmp_path)
	status = store.status("42")
	assert status.used == 0
	assert status.bonus == 0
	assert status.limit == 2
	assert status.remaining == 2
	assert store.consume("42") is True
	status = store.status(42)
	assert status.used == 1
	assert status.remaining == 1


def test_consume_stops_at_daily_limit(tmp_path) -> None:
	store = _store(tmp_path)
	assert store.consume("42") is True
	assert store.consume("42") is True
	assert store.consume("42") is False
	assert store.remaining("42") == 0
	assert store.status("42").used == 2


def test_share_bonus_adds_one_and_caps_at_max(tmp_path) -> None:
	store = _store(tmp_path)
	assert store.add_share_bonus("42") == 3
	assert store.add_share_bonus("42") == 4
	assert store.add_share_bonus("42") == 5
	# 已到当天上限：继续分享不再增加
	assert store.add_share_bonus("42") == 5
	assert store.status("42").bonus == 3
	assert store.status("42").limit == 5


def test_bonus_is_usable_for_consuming(tmp_path) -> None:
	store = _store(tmp_path)
	store.consume("42")
	store.consume("42")
	assert store.consume("42") is False

	store.add_share_bonus("42")
	assert store.remaining("42") == 1
	assert store.consume("42") is True
	assert store.consume("42") is False


def test_refund_restores_consumed_slot(tmp_path) -> None:
	store = _store(tmp_path)
	store.consume("42")
	store.consume("42")
	store.refund("42")
	status = store.status("42")
	assert status.used == 1
	assert status.remaining == 1
	assert store.consume("42") is True
	# 无记录时退款不写坏数据，也不会变成负数
	store.refund("999")
	assert store.status("999").used == 0


def test_daily_reset_and_old_dates_are_pruned(tmp_path) -> None:
	day = ["2026-12-15"]
	store = _store(tmp_path, today=lambda: day[0])
	store.consume("42")
	store.consume("42")
	store.add_share_bonus("42")
	assert store.status("42").used == 2
	assert store.status("42").limit == 3

	day[0] = "2026-12-16"
	status = store.status("42")
	assert status.date == "2026-12-16"
	assert status.used == 0
	assert status.bonus == 0
	assert status.limit == 2
	assert status.remaining == 2

	store.consume("42")
	raw = json.loads(store.path.read_text(encoding="utf-8"))
	# 写盘后只保留当天记录
	assert raw["quotas"] == {
		"42": {"date": "2026-12-16", "used": 1, "bonus": 0, "pending": 1},
	}


def test_users_are_independent(tmp_path) -> None:
	store = _store(tmp_path)
	store.consume("42")
	store.consume("42")
	assert store.consume("42") is False
	assert store.remaining("43") == 2
	assert store.consume("43") is True


def test_persist_across_instances(tmp_path) -> None:
	path = tmp_path / "download_quotas.json"
	store = DownloadQuotaStore(
		path=path, daily_limit=2, share_bonus=1, max_limit=5)
	store.consume("42")
	store.add_share_bonus("42")

	other = DownloadQuotaStore(
		path=path, daily_limit=2, share_bonus=1, max_limit=5)
	status = other.status("42")
	assert status.used == 1
	assert status.bonus == 1
	assert status.limit == 3
	assert status.remaining == 2


def test_invalid_records_are_dropped(tmp_path) -> None:
	path = tmp_path / "download_quotas.json"
	path.write_text(
		json.dumps({
			"updated_at": "2026-12-15T00:00:00+0000",
			"quotas": {
				"bad": {"date": "not-a-date", "used": 1, "bonus": 1},
				"42": {"date": "2026-12-15", "used": "2", "bonus": 1},
			},
		}),
		encoding="utf-8",
	)
	store = DownloadQuotaStore(
		path=path, daily_limit=2, share_bonus=1, max_limit=5,
		today=lambda: "2026-12-15")
	assert store.status("bad").used == 0
	status = store.status("42")
	assert status.used == 2
	assert status.limit == 3


def test_defaults_come_from_config(tmp_path) -> None:
	store = DownloadQuotaStore(path=tmp_path / "download_quotas.json")
	assert store.daily_limit == config.AUTHOR_DOWNLOAD_DAILY_LIMIT
	assert store.share_bonus == config.AUTHOR_DOWNLOAD_SHARE_BONUS
	assert store.max_limit == config.AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT
	assert store.member_bonus == config.AUTHOR_DOWNLOAD_MEMBER_BONUS
	assert store.member_max_limit == config.AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT


def test_member_limits_and_share_bonus(tmp_path) -> None:
	store = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=1, share_bonus=1, max_limit=5,
		member_bonus=5, member_max_limit=10)

	assert store.limit_for(0) == 1
	assert store.limit_for(0, is_member=True) == 6
	assert store.limit_for(4) == 5
	assert store.limit_for(4, is_member=True) == 10
	assert store.limit_for(9, is_member=True) == 10
	assert [store.add_share_bonus("42", is_member=True) for _ in range(5)] == [
		7, 8, 9, 10, 10]
	status = store.status("42", is_member=True)
	assert status.bonus == 4
	assert status.limit == 10
	assert status.remaining == 10
	# 同一份当天记录按非会员看（会员到期 / 扣减后上限立即回落）
	assert store.status("42").limit == 5


def test_member_consume_uses_member_limit_and_falls_back(tmp_path) -> None:
	store = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=1, share_bonus=1, max_limit=5,
		member_bonus=5, member_max_limit=10)
	for _ in range(6):
		assert store.consume("42", is_member=True) is True
	assert store.consume("42", is_member=True) is False
	assert store.status("42", is_member=True).used == 6

	# 会员失效后按非会员规则：未分享时上限只有基础 1，已用 6 已超限
	assert store.consume("42", is_member=False) is False
	assert store.status("42").limit == 1
	assert store.status("42").remaining == 0
	assert store.remaining("42") == 0


def test_zero_member_cap_falls_back_to_non_member_limit(tmp_path) -> None:
	"""``member_max_limit=0`` 视为关闭会员档位，按非会员规则算。"""
	store = DownloadQuotaStore(
		path=tmp_path / "download_quotas.json",
		daily_limit=1, share_bonus=1, max_limit=5,
		member_bonus=5, member_max_limit=0)
	assert store.limit_for(0, is_member=True) == 1
	assert store.add_share_bonus("42", is_member=True) == 2
	assert store.status("42", is_member=True).limit == 2


def test_default_day_is_utc_plus_8(monkeypatch, tmp_path) -> None:
	"""不注入 today 时按 UTC+8 自然日取日期。"""
	monkeypatch.setattr(quota_module, "utc8_today", lambda: date(2026, 12, 15))
	store = DownloadQuotaStore(path=tmp_path / "download_quotas.json")
	assert store.status("42").date == "2026-12-15"


def test_complete_keeps_the_charge_and_clears_the_mark(tmp_path) -> None:
	"""文件已经发出：次数留下，未完成标记去掉。再启动不会退回。"""
	store = _store(tmp_path)
	assert store.consume("42") is True
	assert store.status("42").pending == 1
	store.complete("42")
	status = store.status("42")
	assert status.used == 1
	assert status.pending == 0
	assert store.refund_unfinished() == 0
	assert store.status("42").used == 1
	# 没有标记时再标一次完成，不写盘、不把次数减成负数
	store.complete("42")
	store.complete("999")
	assert store.status("42").used == 1


def test_refund_clears_the_unfinished_mark(tmp_path) -> None:
	"""失败当场退回后，启动不再退第二次。"""
	store = _store(tmp_path)
	store.consume("42")
	store.refund("42")
	assert store.status("42").used == 0
	assert store.status("42").pending == 0
	assert store.refund_unfinished() == 0


def test_startup_refunds_only_unfinished_same_day_charges(tmp_path) -> None:
	"""当天没标完成的扣次在启动时退回。旧记录和已经完成的次数不动。"""
	path = tmp_path / "download_quotas.json"
	path.write_text(
		json.dumps({
			"quotas": {
				"42": {"date": "2026-12-31", "used": 1, "bonus": 0},
				"43": {"date": "2026-12-31", "used": 2, "bonus": 1, "pending": 1},
				"44": {"date": "2026-12-30", "used": 1, "bonus": 0, "pending": 1},
			},
		}),
		encoding="utf-8",
	)
	store = DownloadQuotaStore(
		path=path, daily_limit=2, share_bonus=1, max_limit=5,
		today=lambda: "2026-12-31")

	assert store.refund_unfinished() == 1
	assert store.status("42").used == 1
	assert store.status("42").pending == 0
	assert store.status("43").used == 1
	assert store.status("43").pending == 0
	assert store.status("43").bonus == 1
	# 跨天的未完成记录随当天清理丢掉，不单独退回
	assert store.status("44").used == 0
	assert store.refund_unfinished() == 0


def test_share_bonus_keeps_unfinished_mark(tmp_path) -> None:
	"""分享加次数时不能把还没完成的扣次标记清掉。"""
	store = _store(tmp_path)
	store.consume("42")
	store.add_share_bonus("42")
	assert store.status("42").used == 1
	assert store.status("42").bonus == 1
	assert store.status("42").pending == 1
	assert store.refund_unfinished() == 1
	assert store.status("42").used == 0
	assert store.status("42").bonus == 1


def test_zero_limit_can_disable_download(tmp_path) -> None:
	store = _store(tmp_path, daily_limit=0, share_bonus=0, max_limit=0)
	assert store.consume("42") is False
	assert store.add_share_bonus("42") == 0
	assert store.status("42").remaining == 0
