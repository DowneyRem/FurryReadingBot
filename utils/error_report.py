"""未捕获异常的上报文案、脱敏与限流。

中转频道收到的是 ``logs/bot.log``，不是这里拼出的长消息。
这些纯函数仍供说明与测试使用：

- `error_report_text()`：抬头（时间 / 用户 / 会话 / 异常类型）+ 完整 traceback，超长保留首尾；
- `redact_secrets()`：把 Token / Cookie / 网盘密码替换成 ``***``（上传日志前也会用）；
- `ErrorReporter`：按异常签名去重 + 全局窗口上限，避免反复把同一份日志发进频道。
"""

from __future__ import annotations

import time
import traceback
from typing import Any, Callable, Iterable


# Telegram 单条消息上限 4096；留出抬头与省略标记的余量
MAX_REPORT_CHARS = 3500
OMITTED = "\n…（中间省略，完整 traceback 见 logs/bot.log）\n"
# 同一异常签名按冷却去重；全局窗口内限制上报条数
SIGNATURE_COOLDOWN_SECONDS = 600.0
GLOBAL_WINDOW_SECONDS = 3600.0
GLOBAL_MAX_REPORTS = 20


def truncate(text: str, limit: int = MAX_REPORT_CHARS) -> str:
	"""超长时保留抬头与 traceback 尾部，中间省略（根因在尾部）。"""
	if len(text) <= limit:
		return text
	keep = limit - len(OMITTED)
	if keep <= 0:
		return text[:limit]
	head = min(1500, keep // 3)
	tail = keep - head
	return text[:head] + OMITTED + text[-tail:]


def _user_line(user: Any) -> str:
	if user is None:
		return "用户：未知"
	name = f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '') or ''}".strip()
	return f"用户：{name or '未知用户'}（#u{getattr(user, 'id', '')}）"


def update_line(update: Any) -> str:
	"""一条能定位到人的「更新」描述；拿不到字段就退化成未知。"""
	if update is None:
		return "更新：无\n用户：未知"
	lines = [f"更新：{type(update).__name__}"]
	try:
		lines.append(_user_line(getattr(update, "effective_user", None)))
	except Exception:
		lines.append("用户：未知")
	try:
		chat = getattr(update, "effective_chat", None)
	except Exception:
		chat = None
	if chat is not None:
		lines.append(
			f"会话：{getattr(chat, 'type', '未知')}（#c{getattr(chat, 'id', '')}）")
	return "\n".join(lines)


def error_report_text(
		update: Any,
		error: BaseException | None,
		*,
		suppressed: int = 0,
		when: str = "") -> str:
	"""拼一条可读的错误上报：抬头 + 异常 + traceback，超长保留首尾。"""
	header = ["⚠️ Bot 未处理异常"]
	if when:
		header.append(f"时间：{when}")
	header.append(update_line(update))
	if error is not None:
		header.append(f"异常：{type(error).__name__}: {error}")
	if suppressed:
		header.append(f"另有 {suppressed} 条同类错误触发限流未单独发送")
	details = (
		"".join(traceback.format_exception(error))
		if error is not None else ""
	)
	text = "\n".join(header)
	if details:
		text += "\n\n" + details
	return truncate(text)


def error_signature(error: BaseException | None) -> str:
	"""限流签名：异常类型 + 消息前 120 字，只有同类异常才算重复。"""
	if error is None:
		return "unknown"
	return f"{type(error).__name__}: {str(error)[:120]}"


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
	"""把已知密钥替换成 ``***``；多账号 Cookie 的每一段也单独替换。"""
	values: list[str] = []
	for secret in secrets:
		if not secret:
			continue
		values.append(secret)
		values.extend(part.strip() for part in secret.split("||"))
	unique = sorted({value for value in values if value}, key=len, reverse=True)
	for value in unique:
		text = text.replace(value, "***")
	return text


class ErrorReporter:
	"""错误上报限流：同一签名冷却 + 全局窗口上限，被压掉的条数合并到下一条。

	`clock` 默认用 ``time.monotonic``，测试里注入假时钟即可。
	"""

	def __init__(
		self,
		*,
		signature_cooldown: float = SIGNATURE_COOLDOWN_SECONDS,
		window: float = GLOBAL_WINDOW_SECONDS,
		max_reports: int = GLOBAL_MAX_REPORTS,
		clock: Callable[[], float] = time.monotonic,
	) -> None:
		self.signature_cooldown = max(0.0, float(signature_cooldown))
		self.window = max(0.0, float(window))
		self.max_reports = max(1, int(max_reports))
		self._clock = clock
		self._sent: list[float] = []
		self._last_by_signature: dict[str, float] = {}
		self._suppressed = 0

	def should_send(self, signature: str) -> bool:
		"""可以上报返回 True；否则只累计被压掉的条数。"""
		now = self._clock()
		self._prune(now)
		last = self._last_by_signature.get(signature)
		if len(self._sent) >= self.max_reports or (
			last is not None and now - last < self.signature_cooldown
		):
			self._suppressed += 1
			return False
		self._sent.append(now)
		self._last_by_signature[signature] = now
		return True

	def _prune(self, now: float) -> None:
		"""丢掉窗口外的时间戳，避免内存随运行时间增长。"""
		self._sent = [t for t in self._sent if now - t < self.window]
		expire = max(self.window, self.signature_cooldown)
		self._last_by_signature = {
			sig: t for sig, t in self._last_by_signature.items()
			if now - t < expire
		}

	def take_suppressed(self) -> int:
		"""取走并清零「被限流压掉」的计数，供下一条上报附带说明。"""
		count, self._suppressed = self._suppressed, 0
		return count
