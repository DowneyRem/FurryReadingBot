"""handlers.activation：/redeem 与管理员 /gencode、/revokecode、/grant。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_activation_command.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timezone
from types import SimpleNamespace

from handlers.start import ADMIN_COMMANDS, USER_COMMANDS, help_text
from policy.admin import AdminDecision
from services.membership_service import (
	ACTIVATION_INVALID,
	ACTIVATION_LIFETIME,
	ACTIVATION_OK,
	ACTIVATION_RATE_LIMITED,
	GRANT_LIFETIME,
	GRANT_NO_MEMBERSHIP,
	GRANT_OK,
	REVOKE_ALREADY,
	REVOKE_DONE,
	REVOKE_NOT_FOUND,
	ActivationResult,
	GrantResult,
	RevokeResult,
)
from storage.activation_codes import (
	PLAN_LIFETIME,
	STATUS_UNUSED,
	STATUS_USED,
)
from utils.json import JsonDict

# handlers/__init__ 导出的 redeem 等是函数，会遮住同名子模块，这里显式取模块
activation_module = importlib.import_module("handlers.activation")


def run(coro):
	return asyncio.run(coro)


class FakeUser:
	id = 42


class FakeMessage:
	def __init__(self) -> None:
		self.replies: list[str] = []

	async def reply_text(self, text: str, **kwargs):
		self.replies.append(text)
		return None


class FakeUpdate:
	def __init__(self, chat_type: str = "private") -> None:
		self.effective_user = FakeUser()
		self.effective_chat = SimpleNamespace(type=chat_type, id=42)
		self.effective_message = FakeMessage()


class FakeContext:
	def __init__(self, *args: str) -> None:
		self.args = list(args)
		self.bot = object()


class FakeAdminPolicy:
	def __init__(self, allowed: bool) -> None:
		self.allowed = allowed

	async def check(self, user_id):
		return AdminDecision(str(user_id), self.allowed)


class FakeService:
	"""记录调用的服务替身：各分支按测试需要改属性。"""

	def __init__(self) -> None:
		self.member: JsonDict = JsonDict(active=False, expires_at="")
		self.activation = ActivationResult(ACTIVATION_INVALID)
		self.pool_stats: dict[int, JsonDict] = {}
		self.generated: list[str] = ["AAAA-BBBB-CCCC-DDDD-EEEE"]
		self.generate_calls: list[tuple[int, int]] = []
		self.activate_calls: list[tuple[str, str]] = []
		self.revoke_calls: list[str] = []
		self.revoke_result = RevokeResult(REVOKE_NOT_FOUND)
		self.grant_calls: list[tuple[str, int]] = []
		self.grant_result = GrantResult(
			GRANT_OK,
			expires_at=datetime(2027, 1, 20, tzinfo=timezone.utc),
			plan_months=3,
			duration_days=91,
			active=True,
		)

	def member_status(self, user_id):
		return self.member

	def activate(self, user_id, raw_code):
		self.activate_calls.append((str(user_id), raw_code))
		return self.activation

	def stats(self):
		return self.pool_stats

	def generate(self, months, count=1, *, order_no=""):
		self.generate_calls.append((months, count))
		return self.generated

	def revoke(self, raw_code):
		self.revoke_calls.append(raw_code)
		return self.revoke_result

	def grant(self, user_id, months):
		self.grant_calls.append((str(user_id), months))
		return self.grant_result


def patch_service(monkeypatch, service: FakeService | None = None) -> FakeService:
	service = service or FakeService()
	monkeypatch.setattr(activation_module, "MembershipService", lambda: service)
	return service


def patch_admin(monkeypatch, *, allowed: bool = True) -> None:
	monkeypatch.setattr(
		activation_module, "transit_admin_policy",
		lambda bot: FakeAdminPolicy(allowed))


# ----- /redeem -----

def test_redeem_requires_private_chat(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	update = FakeUpdate(chat_type="group")

	run(activation_module.redeem(update, FakeContext("AAAA-BBBB")))

	assert "私聊" in update.effective_message.replies[0]
	assert service.activate_calls == []


def test_redeem_without_args_reports_missing_membership(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext()))

	text = update.effective_message.replies[0]
	assert "没有有效会员" in text
	assert "用法" in text
	assert service.activate_calls == []


def test_redeem_without_args_reports_active_membership(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	service.member = JsonDict(
		active=True, expires_at="2027-01-20T00:00:00+0000")
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext()))

	text = update.effective_message.replies[0]
	assert "会员有效期至" in text
	# 存储是 UTC，展示成 UTC+8
	assert "2027-01-20 08:00" in text


def test_redeem_success_joins_split_args(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	service.activation = ActivationResult(
		ACTIVATION_OK,
		code="AAAA-BBBB-CCCC-DDDD-EEEE",
		plan_months=3,
		expires_at=datetime(2027, 3, 20, tzinfo=timezone.utc),
	)
	update = FakeUpdate()

	run(activation_module.redeem(
		update, FakeContext("AAAA-BBBB", "CCCC-DDDD-EEEE")))

	assert service.activate_calls == [("42", "AAAA-BBBBCCCC-DDDD-EEEE")]
	text = update.effective_message.replies[0]
	assert "激活成功" in text
	assert "季卡" in text
	assert "2027-03-20 08:00" in text


def test_redeem_invalid_reply_does_not_leak_reason(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext("AAAA-BBBB")))

	assert update.effective_message.replies == ["❌ 激活码无效或已被使用"]


def test_redeem_without_args_reports_lifetime_membership(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	service.member = JsonDict(
		active=True, lifetime=True, plan_months=PLAN_LIFETIME, expires_at="")
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext()))

	assert "永久会员" in update.effective_message.replies[0]


def test_redeem_lifetime_success(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	service.activation = ActivationResult(
		ACTIVATION_OK,
		code="AAAA-BBBB-CCCC-DDDD-EEEE",
		plan_months=PLAN_LIFETIME,
	)
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext("AAAA-BBBB")))

	text = update.effective_message.replies[0]
	assert "激活成功" in text
	assert "永久" in text


def test_redeem_already_lifetime_tells_code_not_consumed(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	service.activation = ActivationResult(
		ACTIVATION_LIFETIME, code="AAAA-BBBB-CCCC-DDDD-EEEE")
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext("AAAA-BBBB")))

	text = update.effective_message.replies[0]
	assert "已经是永久会员" in text
	assert "未被消耗" in text


def test_redeem_rate_limited_reply(monkeypatch) -> None:
	service = patch_service(monkeypatch)
	service.activation = ActivationResult(
		ACTIVATION_RATE_LIMITED, retry_after=300.0)
	update = FakeUpdate()

	run(activation_module.redeem(update, FakeContext("AAAA-BBBB")))

	text = update.effective_message.replies[0]
	assert "过于频繁" in text
	assert "5 分钟" in text


# ----- 管理命令权限 -----

def test_admin_commands_require_admin(monkeypatch) -> None:
	patch_admin(monkeypatch, allowed=False)
	service = patch_service(monkeypatch)

	for handler, args in (
		(activation_module.gencode, ("1",)),
		(activation_module.revokecode, ("AAAA-BBBB",)),
		(activation_module.grant_cmd, ("123456", "1")),
	):
		update = FakeUpdate()
		run(handler(update, FakeContext(*args)))
		assert "仅中转频道管理员" in update.effective_message.replies[0]

	assert service.generate_calls == []
	assert service.revoke_calls == []
	assert service.grant_calls == []


# ----- /gencode -----

def test_gencode_without_args_shows_pool_stats(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.pool_stats = {
		1: JsonDict(unused=3, used=1, revoked=0, total=4),
	}
	update = FakeUpdate()

	run(activation_module.gencode(update, FakeContext()))

	text = update.effective_message.replies[0]
	assert "月卡" in text
	assert "未使用 3" in text
	assert "已使用 1" in text
	assert service.generate_calls == []


def test_gencode_generates_codes_one_per_line(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.generated = [
		"AAAA-BBBB-CCCC-DDDD-EEEE",
		"FFFF-GGGG-HHHH-JJJJ-KKKK",
	]
	update = FakeUpdate()

	run(activation_module.gencode(update, FakeContext("1", "2")))

	assert service.generate_calls == [(1, 2)]
	text = update.effective_message.replies[0]
	assert "已生成 2 个" in text
	# 一行一个，方便直接粘贴到爱发电码池
	assert "AAAA-BBBB-CCCC-DDDD-EEEE\nFFFF-GGGG-HHHH-JJJJ-KKKK" in text


def test_gencode_accepts_lifetime_plan(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.generated = ["AAAA-BBBB-CCCC-DDDD-EEEE"]
	update = FakeUpdate()

	run(activation_module.gencode(update, FakeContext("-1", "1")))

	assert service.generate_calls == [(-1, 1)]
	text = update.effective_message.replies[0]
	assert "永久卡" in text


def test_gencode_rejects_bad_plan_and_too_many(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)

	for plan in ("2", "-2", "0"):
		update = FakeUpdate()
		run(activation_module.gencode(update, FakeContext(plan)))
		assert "用法" in update.effective_message.replies[0]

	update = FakeUpdate()
	run(activation_module.gencode(update, FakeContext("1", "101")))
	assert "最多" in update.effective_message.replies[0]

	update = FakeUpdate()
	run(activation_module.gencode(update, FakeContext("1", "abc")))
	assert "用法" in update.effective_message.replies[0]

	assert service.generate_calls == []


# ----- /revokecode -----

def test_revokecode_reports_not_found(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	update = FakeUpdate()

	run(activation_module.revokecode(update, FakeContext("AAAA-BBBB")))

	assert service.revoke_calls == ["AAAA-BBBB"]
	assert "没有这个激活码" in update.effective_message.replies[0]


def test_revokecode_reports_already_revoked(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.revoke_result = RevokeResult(
		REVOKE_ALREADY,
		JsonDict(code="AAAA-BBBB-CCCC-DDDD-EEEE", status="revoked"))
	update = FakeUpdate()

	run(activation_module.revokecode(update, FakeContext("AAAA-BBBB")))

	assert "已经是作废状态" in update.effective_message.replies[0]


def test_revokecode_reports_unused_code_done(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.revoke_result = RevokeResult(
		REVOKE_DONE,
		JsonDict(code="AAAA-BBBB-CCCC-DDDD-EEEE", status=STATUS_UNUSED))
	update = FakeUpdate()

	run(activation_module.revokecode(update, FakeContext("AAAA-BBBB")))

	assert "已作废激活码" in update.effective_message.replies[0]


def test_revokecode_warns_when_code_was_used(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.revoke_result = RevokeResult(
		REVOKE_DONE,
		JsonDict(
			code="AAAA-BBBB-CCCC-DDDD-EEEE",
			status=STATUS_USED,
			tg_user_id="42",
			expires_at="2027-01-20T00:00:00+0000",
		))
	update = FakeUpdate()

	run(activation_module.revokecode(update, FakeContext("AAAA-BBBB")))

	text = update.effective_message.replies[0]
	assert "已被用户 42 使用" in text
	assert "2027-01-20 08:00" in text
	assert "不会自动撤销" in text


def test_revokecode_warns_when_lifetime_code_was_used(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.revoke_result = RevokeResult(
		REVOKE_DONE,
		JsonDict(
			code="AAAA-BBBB-CCCC-DDDD-EEEE",
			status=STATUS_USED,
			tg_user_id="42",
			plan_months=PLAN_LIFETIME,
			expires_at="",
		))
	update = FakeUpdate()

	run(activation_module.revokecode(update, FakeContext("AAAA-BBBB")))

	text = update.effective_message.replies[0]
	assert "已被用户 42 使用" in text
	assert "永久会员" in text


# ----- /grant -----

def test_grant_rejects_bad_arguments(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)

	for args in (
		("123456",),
		("abc", "3"),
		("123456", "0"),
		("123456", "x"),
		("123456", "601"),
		("123456", "-601"),
	):
		update = FakeUpdate()
		run(activation_module.grant_cmd(update, FakeContext(*args)))
		assert "用法" in update.effective_message.replies[0]

	assert service.grant_calls == []


def test_grant_adds_membership(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	update = FakeUpdate()

	run(activation_module.grant_cmd(update, FakeContext("123456", "3")))

	assert service.grant_calls == [("123456", 3)]
	text = update.effective_message.replies[0]
	assert "已给用户 123456 增加 3 个月（91 天）" in text
	assert "2027-01-20 08:00" in text


def test_grant_negative_reduces_membership(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.grant_result = GrantResult(
		GRANT_OK,
		expires_at=datetime(2027, 1, 20, tzinfo=timezone.utc),
		plan_months=3,
		duration_days=-30,
		active=True,
	)
	update = FakeUpdate()

	run(activation_module.grant_cmd(update, FakeContext("123456", "-1")))

	assert service.grant_calls == [("123456", -1)]
	text = update.effective_message.replies[0]
	assert "已给用户 123456 扣除 1 个月（30 天）" in text
	assert "2027-01-20 08:00" in text


def test_grant_negative_can_expire_membership(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)
	service.grant_result = GrantResult(
		GRANT_OK,
		expires_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
		plan_months=0,
		duration_days=-91,
		active=False,
	)
	update = FakeUpdate()

	run(activation_module.grant_cmd(update, FakeContext("123456", "-3")))

	text = update.effective_message.replies[0]
	assert "扣除 3 个月（91 天）" in text
	assert "会员已到期" in text


def test_grant_reports_lifetime_and_no_membership(monkeypatch) -> None:
	patch_admin(monkeypatch)
	service = patch_service(monkeypatch)

	service.grant_result = GrantResult(GRANT_LIFETIME, active=True)
	update = FakeUpdate()
	run(activation_module.grant_cmd(update, FakeContext("123456", "1")))
	assert "永久会员，无需调整时长" in update.effective_message.replies[0]

	service.grant_result = GrantResult(GRANT_NO_MEMBERSHIP)
	update = FakeUpdate()
	run(activation_module.grant_cmd(update, FakeContext("123456", "-1")))
	assert "没有有效会员" in update.effective_message.replies[0]


# ----- 帮助清单 -----

def test_help_lists_activation_commands() -> None:
	assert any(line.startswith("/redeem") for line in USER_COMMANDS)
	assert "/redeem" in help_text(is_admin=False)
	admin = help_text(is_admin=True)
	for command in ("/gencode", "/revokecode", "/grant"):
		assert any(line.startswith(command) for line in ADMIN_COMMANDS)
		assert command in admin
