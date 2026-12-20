"""services.membership_service + storage.members：激活 / 叠加 / 一码一用 / 限流。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_membership_service.py -q
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from services.membership_service import (
	ACTIVATION_INVALID,
	ACTIVATION_OK,
	ACTIVATION_RATE_LIMITED,
	ACTIVATION_REVOKED,
	ACTIVATION_USED,
	REVOKE_ALREADY,
	REVOKE_DONE,
	REVOKE_NOT_FOUND,
	ActivationRateLimiter,
	MembershipService,
	next_expires_at,
)
from storage.activation_codes import (
	STATUS_REVOKED,
	STATUS_UNUSED,
	STATUS_USED,
	ActivationCodeStore,
)
from storage.members import MemberStore
from utils.time import add_months

NOW = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)


def _unlimited_limiter() -> ActivationRateLimiter:
	return ActivationRateLimiter(max_attempts=0)


def _service(tmp_path, *, limiter=None):
	"""测试用服务：默认不限流，时间固定在 NOW。"""
	codes = ActivationCodeStore(path=tmp_path / "activation_codes.json")
	members = MemberStore(path=tmp_path / "members.json")
	service = MembershipService(
		codes=codes,
		members=members,
		limiter=limiter or _unlimited_limiter(),
		clock=lambda: NOW,
	)
	return service, codes, members


# ----- 时间工具 -----

def test_add_months_clamps_month_end() -> None:
	assert add_months(datetime(2026, 1, 31), 1) == datetime(2026, 2, 28)
	# 闰年 2 月是 29 天
	assert add_months(datetime(2028, 1, 31), 1) == datetime(2028, 2, 29)
	assert add_months(datetime(2026, 12, 20), 3) == datetime(2027, 3, 20)
	assert add_months(datetime(2026, 12, 20), 12) == datetime(2027, 12, 20)


def test_next_expires_at_stacks_only_when_still_active() -> None:
	future = NOW + timedelta(days=10)

	assert next_expires_at(None, 1, NOW) == add_months(NOW, 1)
	assert next_expires_at(NOW - timedelta(days=1), 1, NOW) == add_months(NOW, 1)
	assert next_expires_at(future, 1, NOW) == add_months(future, 1)


# ----- 激活 -----

def test_activate_first_time_starts_from_now(tmp_path) -> None:
	service, codes, members = _service(tmp_path)
	code = codes.generate(1, 1)[0]

	result = service.activate(42, code)

	assert result.ok is True
	assert result.status == ACTIVATION_OK
	assert result.plan_months == 1
	assert result.expires_at == datetime(2027, 1, 20, tzinfo=timezone.utc)
	assert result.previous_expires_at is None
	record = codes.lookup(code)
	assert record.status == STATUS_USED
	assert record.tg_user_id == "42"
	assert members.expires_at(42) == result.expires_at
	assert service.is_member(42) is True


def test_activate_stacks_on_active_membership(tmp_path) -> None:
	service, codes, _ = _service(tmp_path)
	first = codes.generate(1, 1)[0]
	second = codes.generate(3, 1)[0]

	assert service.activate(42, first).ok
	result = service.activate(42, second)

	assert result.ok
	assert result.plan_months == 3
	assert result.previous_expires_at == datetime(2027, 1, 20, tzinfo=timezone.utc)
	# 从原到期日 1 月 20 日再 +3 个月，而不是从今天
	assert result.expires_at == datetime(2027, 4, 20, tzinfo=timezone.utc)


def test_activate_after_expiry_restarts_from_now(tmp_path) -> None:
	service, codes, members = _service(tmp_path)
	members.set_expires_at(42, NOW - timedelta(days=10))
	code = codes.generate(1, 1)[0]

	result = service.activate(42, code)

	assert result.ok
	assert result.expires_at == datetime(2027, 1, 20, tzinfo=timezone.utc)


def test_code_can_only_be_used_once(tmp_path) -> None:
	service, codes, members = _service(tmp_path)
	code = codes.generate(1, 1)[0]
	assert service.activate(42, code).ok

	result = service.activate(43, code)

	assert result.status == ACTIVATION_USED
	assert codes.lookup(code).tg_user_id == "42"
	assert members.expires_at(43) is None
	assert service.is_member(43) is False


def test_activate_accepts_lowercase_and_spaces(tmp_path) -> None:
	service, codes, _ = _service(tmp_path)
	code = codes.generate(1, 1)[0]

	result = service.activate(42, f"  {code.lower().replace('-', ' ')} ")

	assert result.ok


def test_invalid_and_revoked_codes_are_rejected(tmp_path) -> None:
	service, codes, members = _service(tmp_path)

	assert service.activate(42, "not-a-code").status == ACTIVATION_INVALID
	assert service.activate(42, "K7M2-9PWH-3XNQ-T8BR-A3CD").status == ACTIVATION_INVALID

	revoked = codes.generate(1, 1)[0]
	service.revoke(revoked)
	result = service.activate(42, revoked)

	assert result.status == ACTIVATION_REVOKED
	assert members.expires_at(42) is None


# ----- 限流防撞库 -----

def test_rate_limiter_blocks_after_max_attempts(tmp_path) -> None:
	clock = [0.0]
	limiter = ActivationRateLimiter(
		max_attempts=2, window_seconds=60, cooldown_seconds=300,
		clock=lambda: clock[0])
	service, _, _ = _service(tmp_path, limiter=limiter)

	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	blocked = service.activate(42, "bad")
	assert blocked.status == ACTIVATION_RATE_LIMITED
	assert blocked.retry_after == 300.0
	# 冷却期内即使拿的是合法码也不行：挡的就是脚本狂试
	code = service.codes.generate(1, 1)[0]
	assert service.activate(42, code).status == ACTIVATION_RATE_LIMITED
	# 冷却结束恢复
	clock[0] = 301.0
	assert service.activate(42, code).ok


def test_rate_limiter_window_expires(tmp_path) -> None:
	clock = [0.0]
	limiter = ActivationRateLimiter(
		max_attempts=2, window_seconds=60, cooldown_seconds=300,
		clock=lambda: clock[0])
	service, _, _ = _service(tmp_path, limiter=limiter)

	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	# 窗口滑过，之前两次不再计数
	clock[0] = 61.0
	assert service.activate(42, "bad").status == ACTIVATION_INVALID


def test_rate_limit_is_per_user(tmp_path) -> None:
	clock = [0.0]
	limiter = ActivationRateLimiter(
		max_attempts=2, window_seconds=60, cooldown_seconds=300,
		clock=lambda: clock[0])
	service, _, _ = _service(tmp_path, limiter=limiter)
	service.activate(42, "bad")
	service.activate(42, "bad")
	assert service.activate(42, "bad").status == ACTIVATION_RATE_LIMITED

	code = service.codes.generate(1, 1)[0]
	assert service.activate(43, code).ok


def test_successful_activation_resets_attempts(tmp_path) -> None:
	clock = [0.0]
	limiter = ActivationRateLimiter(
		max_attempts=2, window_seconds=60, cooldown_seconds=300,
		clock=lambda: clock[0])
	service, _, _ = _service(tmp_path, limiter=limiter)
	code = service.codes.generate(1, 1)[0]

	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	assert service.activate(42, code).ok
	# 成功后计数清零：还能再错两次，第三次才限流
	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	assert service.activate(42, "bad").status == ACTIVATION_INVALID
	assert service.activate(42, "bad").status == ACTIVATION_RATE_LIMITED


# ----- 事务回滚 -----

def test_activation_rolls_back_code_when_member_write_fails(
		tmp_path, monkeypatch) -> None:
	service, codes, members = _service(tmp_path)
	code = codes.generate(1, 1)[0]

	def boom(*args, **kwargs):
		raise OSError("disk full")

	monkeypatch.setattr(members, "set_expires_at", boom)
	with pytest.raises(OSError):
		service.activate(42, code)

	record = codes.lookup(code)
	assert record.status == STATUS_UNUSED
	assert record.tg_user_id == ""

	monkeypatch.undo()
	assert service.activate(42, code).ok


# ----- 作废 / 赠送 -----

def test_revoke_results(tmp_path) -> None:
	service, codes, _ = _service(tmp_path)
	code = codes.generate(1, 1)[0]

	assert service.revoke("not-a-code").status == REVOKE_NOT_FOUND
	unknown = "K7M2-9PWH-3XNQ-T8BR-A3CD"
	assert service.revoke(unknown).status == REVOKE_NOT_FOUND

	done = service.revoke(code)
	assert done.status == REVOKE_DONE
	assert done.record.status == STATUS_UNUSED
	assert codes.lookup(code).status == STATUS_REVOKED

	again = service.revoke(code)
	assert again.status == REVOKE_ALREADY
	assert again.record.status == STATUS_REVOKED


def test_revoke_used_code_keeps_binding_info(tmp_path) -> None:
	service, codes, _ = _service(tmp_path)
	code = codes.generate(1, 1)[0]
	assert service.activate(42, code).ok

	result = service.revoke(code)

	assert result.status == REVOKE_DONE
	assert result.record.status == STATUS_USED
	assert result.record.tg_user_id == "42"
	assert codes.lookup(code).status == STATUS_REVOKED


def test_grant_stacks_and_validates(tmp_path) -> None:
	service, _, members = _service(tmp_path)

	assert service.grant(42, 3) == datetime(2027, 3, 20, tzinfo=timezone.utc)
	assert service.grant(42, 1) == datetime(2027, 4, 20, tzinfo=timezone.utc)
	assert members.expires_at(42) == datetime(2027, 4, 20, tzinfo=timezone.utc)
	for bad in (0, -1):
		with pytest.raises(ValueError):
			service.grant(42, bad)


# ----- 会员表 -----

def test_member_store_status_and_persistence(tmp_path) -> None:
	path = tmp_path / "members.json"
	store = MemberStore(path=path)
	assert store.status(42, now=NOW).active is False
	assert store.status(42, now=NOW).remaining_seconds == 0

	expires = NOW + timedelta(days=30)
	store.set_expires_at(42, expires, now=NOW)
	status = store.status(42, now=NOW)
	assert status.active is True
	assert status.remaining_seconds == 30 * 24 * 3600
	assert status.expires_at

	other = MemberStore(path=path)
	assert other.expires_at(42) == expires
	# 过期后 active=False，但记录还在（留作历史）
	assert other.status(42, now=expires + timedelta(seconds=1)).active is False
	assert other.expires_at(42) == expires


def test_member_store_drops_invalid_records(tmp_path) -> None:
	path = tmp_path / "members.json"
	path.write_text(json.dumps({
		"updated_at": "2026-12-20T00:00:00+0000",
		"members": {
			"bad": {"expires_at": "not-a-time"},
			"42": {"expires_at": "2027-01-20T00:00:00+0000", "updated_at": ""},
		},
	}), encoding="utf-8")
	store = MemberStore(path=path)

	assert store.expires_at("bad") is None
	assert store.expires_at(42) == datetime(2027, 1, 20, tzinfo=timezone.utc)
