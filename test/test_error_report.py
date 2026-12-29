"""handlers.telegram.error_report + utils.error_report：错误上报文案、脱敏与限流。

运行（在项目根目录）:
	python -m pytest test/test_error_report.py -q

说明：`error_handler` 走真实代码，只替换配置常量与假 Bot / Application，
这样「上报失败不能反过来弄崩 Bot」「后台上报」这些约束改了就会红。
"""

from __future__ import annotations

import asyncio

from telegram.error import NetworkError, TimedOut

import handlers.telegram.error_report as error_module
from utils.error_report import (
	MAX_REPORT_CHARS,
	OMITTED,
	ErrorReporter,
	error_report_text,
	error_signature,
	redact_secrets,
	truncate,
)


def run(coro):
	return asyncio.run(coro)


class FakeUser:
	id = 8592084898
	first_name = "Alice"
	last_name = "Wang"


class FakeChat:
	id = -1001234567890
	type = "private"


class FakeUpdate:
	effective_user = FakeUser()
	effective_chat = FakeChat()


class FakeBot:
	def __init__(self, *, fail: bool = False) -> None:
		self.messages: list[dict] = []
		self.documents: list[dict] = []
		self.fail = fail

	async def send_message(self, **kwargs) -> None:
		self.messages.append(kwargs)

	async def send_document(self, **kwargs) -> None:
		if self.fail:
			raise RuntimeError("Telegram 挂了")
		document = kwargs.get("document")
		payload = document.getvalue() if hasattr(document, "getvalue") else b""
		self.documents.append({**kwargs, "payload": payload})


class FakeApplication:
	"""与 PTB Application.create_task 一样，把协程挂到当前事件循环。"""

	def __init__(self) -> None:
		self.tasks: list[asyncio.Task] = []

	def create_task(self, coro) -> asyncio.Task:
		task = asyncio.get_running_loop().create_task(coro)
		self.tasks.append(task)
		return task


class FakeContext:
	def __init__(
		self, error: Exception, *, fail: bool = False, application=True) -> None:
		self.error = error
		self.bot = FakeBot(fail=fail)
		self.application = FakeApplication() if application else None


def raise_and_capture(error: Exception) -> Exception:
	try:
		raise error
	except Exception as exc:
		return exc


def run_handler(update, context) -> None:
	"""跑 error_handler，并等待它排到后台的上报任务。"""
	async def scenario() -> None:
		await error_module.error_handler(update, context)
		if context.application is not None and context.application.tasks:
			await asyncio.gather(*context.application.tasks)

	run(scenario())


def patch_reporting(monkeypatch, *, channel="@transit", cooldown=600.0, log_file=None):
	monkeypatch.setattr(error_module, "TRANSIT_CHANNEL", channel)
	monkeypatch.setattr(
		error_module, "_error_reporter",
		ErrorReporter(signature_cooldown=cooldown))
	monkeypatch.setattr(error_module, "_ERROR_SECRETS", ("SECRET",))
	if log_file is not None:
		monkeypatch.setattr(error_module, "BOT_LOG_FILE", log_file)


# ----- 文案与脱敏 -----

def test_report_has_header_and_traceback() -> None:
	error = raise_and_capture(ValueError("boom"))

	text = error_report_text(FakeUpdate(), error, when="2026-12-03 12:00:00")

	assert text.startswith("⚠️ Bot 未处理异常")
	assert "时间：2026-12-03 12:00:00" in text
	assert "用户：Alice Wang（#u8592084898）" in text
	assert "会话：private（#c-1001234567890）" in text
	assert "异常：ValueError: boom" in text
	assert "Traceback (most recent call last)" in text


def test_report_handles_missing_update() -> None:
	error = raise_and_capture(RuntimeError("no update"))

	text = error_report_text(None, error)

	assert "更新：无" in text
	assert "用户：未知" in text


def test_report_mentions_suppressed_count() -> None:
	text = error_report_text(None, None, suppressed=3)

	assert "另有 3 条同类错误" in text


def test_long_report_keeps_head_and_traceback_tail() -> None:
	"""截断要保留尾部的根因，而不是把 traceback 结尾砍掉。"""
	text = "HEAD" + "x" * (MAX_REPORT_CHARS * 2) + "TAIL"

	result = truncate(text)

	assert len(result) <= MAX_REPORT_CHARS
	assert result.startswith("HEAD")
	assert result.endswith("TAIL")
	assert OMITTED in result


def test_signature_ignores_unrelated_errors() -> None:
	assert error_signature(ValueError("boom")) == error_signature(ValueError("boom"))
	assert error_signature(ValueError("boom")) != error_signature(ValueError("other"))


def test_redact_replaces_each_cookie_account() -> None:
	text = "token=abc cookie=111_aaa/222_bbb"

	redacted = redact_secrets(text, ("abc", "111_aaa || 222_bbb"))

	assert redacted == "token=*** cookie=***/***"



# ----- 限流 -----

def test_reporter_dedupes_by_signature_only() -> None:
	now = [0.0]
	reporter = ErrorReporter(
		signature_cooldown=600, window=3600, max_reports=20,
		clock=lambda: now[0])

	assert reporter.should_send("A") is True
	now[0] = 1
	assert reporter.should_send("A") is False
	assert reporter.should_send("B") is True  # 不同异常不被连带压掉
	assert reporter.take_suppressed() == 1

	now[0] = 600
	assert reporter.should_send("A") is True


def test_reporter_hourly_cap() -> None:
	now = [0.0]
	reporter = ErrorReporter(
		signature_cooldown=0, window=3600, max_reports=2,
		clock=lambda: now[0])

	assert reporter.should_send("A") is True
	assert reporter.should_send("B") is True
	assert reporter.should_send("C") is False

	now[0] = 3600
	assert reporter.should_send("C") is True


# ----- error_handler 接线 -----

def test_error_handler_sends_redacted_log(monkeypatch, tmp_path) -> None:
	"""报错时发 bot.log，不发文字消息；上传副本里的密钥换成 ***。"""
	log_file = tmp_path / "bot.log"
	log_file.write_text("request SECRET failed\n", encoding="utf-8")
	patch_reporting(monkeypatch, log_file=log_file)
	context = FakeContext(ValueError("bad SECRET token"))

	run_handler(None, context)

	assert context.bot.messages == []
	assert len(context.bot.documents) == 1
	document = context.bot.documents[0]
	assert document["chat_id"] == "@transit"
	assert document["filename"] == "bot.log"
	assert document["caption"] == "⚠️ Bot 报错，见附件 bot.log"
	payload = document["payload"].decode("utf-8")
	assert payload == "request *** failed\n"
	assert "SECRET" not in payload
	assert log_file.read_text(encoding="utf-8") == "request SECRET failed\n"


def test_error_handler_merges_suppressed_same_signature(monkeypatch, tmp_path) -> None:
	log_file = tmp_path / "bot.log"
	log_file.write_text("log\n", encoding="utf-8")
	patch_reporting(monkeypatch, log_file=log_file)
	first = FakeContext(ValueError("boom"))
	second = FakeContext(ValueError("boom"))

	run_handler(None, first)
	run_handler(None, second)

	assert len(first.bot.documents) == 1
	assert first.bot.messages == []
	assert second.bot.documents == []
	assert second.bot.messages == []

	other = FakeContext(RuntimeError("different"))
	run_handler(None, other)

	assert len(other.bot.documents) == 1
	assert "另有 1 条同类错误" in other.bot.documents[0]["caption"]
	assert other.bot.messages == []


def test_error_handler_skips_when_channel_missing(monkeypatch, tmp_path) -> None:
	log_file = tmp_path / "bot.log"
	log_file.write_text("log\n", encoding="utf-8")
	patch_reporting(monkeypatch, channel="", log_file=log_file)
	context = FakeContext(ValueError("boom"))

	run_handler(None, context)

	assert context.bot.messages == []
	assert context.bot.documents == []


def test_error_handler_skips_when_log_missing(monkeypatch, tmp_path) -> None:
	patch_reporting(monkeypatch, log_file=tmp_path / "missing.log")
	context = FakeContext(ValueError("boom"))

	run_handler(None, context)

	assert context.bot.messages == []
	assert context.bot.documents == []


def test_error_handler_send_failure_is_swallowed(monkeypatch, tmp_path) -> None:
	"""错误上报自己也失败时只能写日志：不能再从 error_handler 里抛出去。"""
	log_file = tmp_path / "bot.log"
	log_file.write_text("log\n", encoding="utf-8")
	patch_reporting(monkeypatch, log_file=log_file)
	context = FakeContext(ValueError("boom"), fail=True)

	run_handler(None, context)

	assert context.bot.messages == []
	assert context.bot.documents == []


def test_polling_network_blip_is_not_reported(monkeypatch, tmp_path, caplog) -> None:
	"""拉更新失败没有 update，库会重试；不发中转频道，也不打整段 traceback。"""
	log_file = tmp_path / "bot.log"
	log_file.write_text("log\n", encoding="utf-8")
	patch_reporting(monkeypatch, log_file=log_file)
	gateway = FakeContext(NetworkError("Bad Gateway"))
	connect = FakeContext(NetworkError("httpx.ConnectError: "))
	timed_out = FakeContext(TimedOut("Timed out"))

	with caplog.at_level("WARNING"):
		run_handler(None, gateway)
		run_handler(None, connect)
		run_handler(None, timed_out)

	assert gateway.bot.documents == []
	assert connect.bot.documents == []
	assert timed_out.bot.documents == []
	assert "拉更新时网络中断，将自动重试: Bad Gateway" in caplog.text
	assert "拉更新时网络中断，将自动重试: httpx.ConnectError:" in caplog.text
	assert "Traceback" not in caplog.text


def test_network_error_with_update_is_still_reported(monkeypatch, tmp_path) -> None:
	"""回复用户时的网络错误有 update，更新已被确认，仍要上报。"""
	log_file = tmp_path / "bot.log"
	log_file.write_text("log\n", encoding="utf-8")
	patch_reporting(monkeypatch, log_file=log_file)
	context = FakeContext(NetworkError("httpx.ConnectError: "))

	run_handler(FakeUpdate(), context)

	assert len(context.bot.documents) == 1


def test_error_handler_without_application_is_safe(monkeypatch, tmp_path) -> None:
	log_file = tmp_path / "bot.log"
	log_file.write_text("log\n", encoding="utf-8")
	patch_reporting(monkeypatch, log_file=log_file)
	context = FakeContext(ValueError("boom"), application=False)

	run_handler(None, context)

	assert context.bot.messages == []
	assert context.bot.documents == []


if __name__ == "__main__":
	print("请使用 pytest 运行：python -m pytest test/test_error_report.py -q")

