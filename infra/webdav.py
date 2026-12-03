"""WebDAV 异步客户端（单网盘）：PROPFIND / MKCOL / PUT / GET / MOVE / DELETE。

本项目使用两条链路：

  - Bot 归档：确认进入正式频道后 ``upload()`` 直传长期区（**无临时区、不 MOVE**）；
  - 本地导出年度/半年度合集：``list()`` + ``download()``（支持并发与断点续传）。

``move()`` / ``delete()`` / ``exists()`` 作为通用能力保留，当前归档链路不依赖它们。

请求细节：
  - 连接失败、429、5xx 自动退避重试；
  - 目录请求补尾斜杠，避免 301 被 aiohttp 改成 GET；
  - 上传禁止跟随重定向，避免 PUT 变 GET 造成「假成功」；
  - ``join_path()`` 过滤 ``.`` / ``..``，防止跳出业务根目录。

本模块不 import 上层，也不包含 Telegram / 归档策略。
"""

from __future__ import annotations

import asyncio
import logging
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

import aiofiles
import aiohttp


logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60
CONNECT_TIMEOUT = 15
# 最低传输速度（字节/秒），用来给大文件算总超时
MIN_SPEED = 20 * 1024
RETRY_ATTEMPTS = 3
RETRY_DELAY = 1.0
# 服务器忙 / 暂时不可用；PUT 幂等，可安全重试
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

PROPFIND_BODY = (
	'<?xml version="1.0" encoding="utf-8"?>'
	'<d:propfind xmlns:d="DAV:"><d:prop>'
	"<d:resourcetype/>"
	"<d:getlastmodified/>"
	"<d:getcontentlength/>"
	"</d:prop></d:propfind>"
).encode("utf-8")


class WebDAVError(Exception):
	"""WebDAV 操作失败的基类；``status`` 为 None 表示没拿到响应。"""

	def __init__(
		self, message: str, *, path: str = "", status: int | None = None
	) -> None:
		self.path = path
		self.status = status
		super().__init__(message)


class WebDAVStatusError(WebDAVError):
	"""服务器返回了非预期状态码。"""

	def __init__(
		self, method: str, path: str, status: int, body: bytes | str = ""
	) -> None:
		detail = _brief(body)
		super().__init__(
			f"WebDAV {method} {path or '/'} 返回 {status}{detail}",
			path=path,
			status=status,
		)


class WebDAVConnectionError(WebDAVError):
	"""连接失败 / 超时，服务端没有给出可用响应。"""

	def __init__(self, method: str, path: str, error: object | None = None) -> None:
		super().__init__(
			f"WebDAV {method} {path or '/'} 连接失败：{error or '无响应'}",
			path=path,
		)


def _brief(body: bytes | str, limit: int = 200) -> str:
	"""把响应体压成一行短文本塞进异常消息；没有内容就不加尾巴。"""
	text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
	text = " ".join(text.split())
	return f"：{text[:limit]}" if text else ""


@dataclass(frozen=True)
class WebDAVConfig:
	"""单个 WebDAV 服务；``root`` 是网盘内的业务根目录。

	``root`` 必填：业务根目录的唯一来源是 ``config.WEBDAV_ROOT``，
	infra 不硬编码「兽人小说」这类业务名。
	"""

	base_url: str
	root: str
	username: str = ""
	password: str = ""

	def remote(self, *parts: str, category: str) -> str:
		"""业务路径：``root/category/年/月/文件名``，空段自动跳过。

		``category`` 必须由调用方给出（如长期区目录），infra 不硬编码业务目录名。
		"""
		return join_path(self.root, category, *parts)


@dataclass(frozen=True)
class WebDAVEntry:
	"""目录列表里的一项。"""

	path: str
	is_dir: bool = False
	# PROPFIND 的 getlastmodified（解析失败 / 缺失为 None）
	modified: datetime | None = None
	# 导出跳过已完整文件要用：getcontentlength（解析失败 / 缺失为 None）
	size: int | None = None


def join_path(*parts: str | None) -> str:
	"""拼接远端路径：合并斜杠、去掉首尾斜杠，空段自动跳过。"""
	segments: list[str] = []
	for part in parts:
		if not part:
			continue
		for piece in str(part).replace("\\", "/").split("/"):
			piece = piece.strip()
			# 拒绝 . / .. 段：命令直接吃用户输入，不能让它跳出业务根目录
			if piece and piece not in (".", ".."):
				segments.append(piece)
	return "/".join(segments)


def _quote_path(path: str) -> str:
	"""路径转 URL：保留 ``/`` 分段与已编码的 ``%``。"""
	return quote(path, safe="/%")


def _local(tag: str) -> str:
	"""XML 标签的本地名（去掉命名空间），兼容各家网盘的前缀差异。"""
	return tag.rsplit("}", 1)[-1].lower()


def _child_text(node: ET.Element, name: str) -> str:
	"""递归取第一个同名子节点文本：PROPFIND 的 prop 在 propstat 里面。"""
	for child in node.iter():
		if _local(child.tag) == name:
			return (child.text or "").strip()
	return ""


def _is_collection(response: ET.Element) -> bool:
	for node in response.iter():
		if _local(node.tag) != "resourcetype":
			continue
		return any(_local(child.tag) == "collection" for child in node)
	return False


def _parse_modified(text: str) -> datetime | None:
	"""RFC 1123 的 ``getlastmodified`` → 带时区 datetime；缺失 / 非法返回 None。"""
	if not text:
		return None
	try:
		return parsedate_to_datetime(text)
	except (TypeError, ValueError):
		return None


def _parse_size(text: str) -> int | None:
	"""PROPFIND 的 ``getcontentlength`` → 字节数；缺失 / 非法返回 None。"""
	value = text.strip()
	if not value.isdigit():
		return None
	return int(value)


def _range_start(header: str) -> int | None:
	"""``Content-Range: bytes 100-999/1000`` → 100；``bytes */*`` 或非法 → None。"""
	value = header.strip()
	if not value.lower().startswith("bytes"):
		return None
	spec = value[len("bytes"):].strip()
	if not spec or spec.startswith("*"):
		return None
	start = spec.partition("-")[0]
	if not start.isdigit():
		return None
	return int(start)


def _range_total(header: str) -> int | None:
	"""``Content-Range: bytes 100-999/1000`` / ``bytes */1000`` → 1000；无总数 → None。"""
	if "/" not in header:
		return None
	total = header.rsplit("/", 1)[1].strip()
	if not total.isdigit():
		return None
	return int(total)


def _resume_mode(status: int, content_range: str, existing: int) -> str | None:
	"""断点续传的写入方式：``ab`` 续写、``wb`` 从头、``None`` 丢弃本地重来。"""
	if status == 200:
		# 服务端没按 Range 返回（不支持或忽略），只能从头覆盖
		return "wb"
	start = _range_start(content_range)
	if start is None or start != existing:
		# 206 但区间起点和本地进度对不上，说明本地 ``.part`` 不可信
		return None
	return "ab"


def parse_entries(
	body: bytes, *, href_prefix: str = "", base_path: str = ""
) -> list[WebDAVEntry]:
	"""解析 PROPFIND 的 207 响应，返回相对 baseurl 的目录项。

	``href_prefix`` 是 baseurl 自带的路径（如坚果云 ``/dav``）；
	``base_path`` 是本次查询的目录（用于剔除「自身」这一项）。
	"""
	try:
		root = ET.fromstring(body)
	except ET.ParseError as error:
		raise WebDAVError(f"无法解析 PROPFIND 响应：{error}") from error

	prefix = "/" + href_prefix.strip("/") if href_prefix.strip("/") else ""
	base = join_path(base_path)
	entries: list[WebDAVEntry] = []

	for response in root.iter():
		if _local(response.tag) != "response":
			continue
		href = _child_text(response, "href")
		if not href:
			continue
		# href 可能是绝对 URL，也可能只是路径；统一解成「相对 baseurl 的路径」
		path = unquote(urlsplit(href).path) if "://" in href else unquote(href)
		if prefix and path.startswith(prefix):
			path = path[len(prefix):]
		relative = join_path(path)
		if not relative or relative == base:
			continue
		entries.append(WebDAVEntry(
			path=relative,
			is_dir=_is_collection(response),
			modified=_parse_modified(_child_text(response, "getlastmodified")),
			size=_parse_size(_child_text(response, "getcontentlength")),
		))

	entries.sort(key=lambda entry: (not entry.is_dir, entry.path.casefold()))
	return entries


class WebDAVClient:
	"""单个 WebDAV 服务的异步客户端；实例内复用 aiohttp 会话。

	远端路径一律传「相对 baseurl 的路径」，
	例如 ``兽人小说/小说/2026/11/a.txt``。
	"""

	def __init__(
		self,
		config: WebDAVConfig,
		*,
		timeout: float = DEFAULT_TIMEOUT,
	) -> None:
		self.config = config
		self._base = config.base_url.rstrip("/")
		self._prefix = urlsplit(self._base).path
		self._timeout = timeout
		self._session: aiohttp.ClientSession | None = None

	def _url(self, path: str = "", *, directory: bool = False) -> str:
		"""拼完整 URL；目录补尾斜杠，避免 301 把 PROPFIND 改成 GET。"""
		target = join_path(path)
		url = f"{self._base}/{_quote_path(target)}" if target else self._base + "/"
		if directory and not url.endswith("/"):
			url += "/"
		return url

	def _session_or_create(self) -> aiohttp.ClientSession:
		if self._session is None or self._session.closed:
			auth = (
				aiohttp.BasicAuth(self.config.username, self.config.password)
				if self.config.username else None
			)
			self._session = aiohttp.ClientSession(
				auth=auth,
				timeout=aiohttp.ClientTimeout(
					total=self._timeout, sock_connect=CONNECT_TIMEOUT),
				headers={"User-Agent": "FurryReadingBot-WebDAV/1.0"},
			)
		return self._session

	def _body_timeout(self, size: int = 0) -> aiohttp.ClientTimeout:
		"""按体积放宽总超时；未知大小时只限制「多久没数据」。"""
		total = self._timeout + size / MIN_SPEED if size else None
		return aiohttp.ClientTimeout(
			total=total, sock_connect=CONNECT_TIMEOUT, sock_read=self._timeout)

	async def close(self) -> None:
		"""关闭会话。"""
		if self._session is not None and not self._session.closed:
			await self._session.close()
		self._session = None

	async def _request(
		self,
		method: str,
		path: str,
		*,
		headers: dict[str, str] | None = None,
		data: bytes | None = None,
		directory: bool = False,
	) -> tuple[int, bytes]:
		"""PROPFIND / MKCOL 小请求；返回 (状态码, 响应体)。"""
		target = join_path(path)
		status: int | None = None
		for attempt in range(1, RETRY_ATTEMPTS + 1):
			try:
				# 不跟随重定向：aiohttp 会把 301/302 的 PROPFIND 改成 GET
				async with self._session_or_create().request(
					method, self._url(target, directory=directory),
					headers=headers, data=data, allow_redirects=False,
				) as response:
					body = await response.read()
					status = response.status
					if status in (200, 201, 204, 207):
						return status, body
					if status not in RETRY_STATUSES or attempt == RETRY_ATTEMPTS:
						raise WebDAVStatusError(method, target, status, body)
					logger.warning(
						"WebDAV %s %s 返回 %s（第 %d 次），准备重试",
						method, target, status, attempt,
					)
			except WebDAVError:
				raise
			except (aiohttp.ClientError, asyncio.TimeoutError) as error:
				status = None
				logger.warning(
					"WebDAV %s %s 失败（第 %d 次）：%s",
					method, target, attempt, error,
				)
			if attempt < RETRY_ATTEMPTS:
				await asyncio.sleep(RETRY_DELAY * attempt)
		raise WebDAVConnectionError(method, target, status)

	async def mkdir(self, path: str) -> None:
		"""创建单层目录；已存在（405）视为成功。"""
		target = join_path(path)
		if not target:
			return
		try:
			await self._request("MKCOL", target)
		except WebDAVStatusError as error:
			if error.status != 405:
				raise

	async def makedirs(self, path: str) -> None:
		"""逐级创建目录。"""
		target = join_path(path)
		if not target:
			return
		current = ""
		for part in target.split("/"):
			current = f"{current}/{part}" if current else part
			await self.mkdir(current)

	async def upload(self, local: str | Path, remote: str) -> int:
		"""PUT 本地文件到远端（自动建父目录），返回字节数。"""
		source = Path(local)
		if not source.is_file():
			raise FileNotFoundError(source)
		size = source.stat().st_size
		target = join_path(remote)
		parent = PurePosixPath(target).parent.as_posix()
		await self.makedirs(parent if parent != "." else "")

		timeout = self._body_timeout(size)
		status: int | None = None
		for attempt in range(1, RETRY_ATTEMPTS + 1):
			try:
				# 同步文件对象：aiohttp 会带 Content-Length 并在线程池读文件；
				# 同时禁止跟随重定向，避免 301/302 把 PUT 改成 GET 后假成功。
				with source.open("rb") as handle:
					async with self._session_or_create().put(
						self._url(target), data=handle, timeout=timeout,
						allow_redirects=False,
					) as response:
						body = await response.read()
						status = response.status
						if status in (200, 201, 204):
							logger.info(
								"WebDAV 上传完成：%s → %s（%d 字节）",
								source.name, target, size,
							)
							return size
						if status not in RETRY_STATUSES or attempt == RETRY_ATTEMPTS:
							raise WebDAVStatusError("PUT", target, status, body)
						logger.warning(
							"WebDAV PUT %s 返回 %s（第 %d 次），准备重试",
							target, status, attempt,
						)
			except WebDAVError:
				raise
			except (aiohttp.ClientError, asyncio.TimeoutError) as error:
				status = None
				logger.warning(
					"WebDAV PUT %s 失败（第 %d 次）：%s", target, attempt, error)
			if attempt < RETRY_ATTEMPTS:
				await asyncio.sleep(RETRY_DELAY * attempt)
		raise WebDAVConnectionError("PUT", target, status)

	async def download(self, remote: str, local: str | Path) -> Path:
		"""GET 远端文件到本地；失败保留 ``.part``，下次调用按文件续传。

		- 本地已有 ``.part`` 时发 ``Range: bytes=<已下载>-``，服务端返回 206 则追加；
		- 服务端忽略 Range 返回 200 时从头重写；
		- 416 且本地大小正好等于远端总大小时，直接改名视为完成；
		- 任何失败都不删除 ``.part``，进度留给下一次调用。
		"""
		target = join_path(remote)
		destination = Path(local)
		destination.parent.mkdir(parents=True, exist_ok=True)
		partial = destination.with_name(destination.name + ".part")
		status: int | None = None
		for attempt in range(1, RETRY_ATTEMPTS + 1):
			# 每轮重新读进度：上一轮可能已经写入了一部分
			existing = partial.stat().st_size if partial.exists() else 0
			headers = {"Range": f"bytes={existing}-"} if existing else None
			try:
				# 下载允许重定向：部分网盘 302 到对象存储签名地址，仍是 GET
				async with self._session_or_create().get(
					self._url(target), timeout=self._body_timeout(0),
					allow_redirects=True, headers=headers,
				) as response:
					status = response.status
					if status == 416:
						total = _range_total(
							response.headers.get("Content-Range", ""))
						if total is not None and existing == total:
							os.replace(partial, destination)
							logger.info(
								"WebDAV 下载完成：%s → %s", target, destination)
							return destination
						# 本地进度比远端文件还大，丢弃后从头再来
						partial.unlink(missing_ok=True)
					elif status not in (200, 206):
						body = await response.read()
						if status not in RETRY_STATUSES or attempt == RETRY_ATTEMPTS:
							raise WebDAVStatusError("GET", target, status, body)
					else:
						mode = _resume_mode(
							status, response.headers.get("Content-Range", ""),
							existing)
						if mode is None:
							# 服务端区间与本地进度不符，丢弃本地后重来
							partial.unlink(missing_ok=True)
						else:
							async with aiofiles.open(partial, mode) as handle:
								async for chunk in response.content.iter_chunked(64 * 1024):
									await handle.write(chunk)
							os.replace(partial, destination)
							logger.info(
								"WebDAV 下载完成：%s → %s", target, destination)
							return destination
			except WebDAVError:
				raise
			except (aiohttp.ClientError, asyncio.TimeoutError) as error:
				status = None
				logger.warning(
					"WebDAV GET %s 失败（第 %d 次）：%s", target, attempt, error)
			if attempt < RETRY_ATTEMPTS:
				await asyncio.sleep(RETRY_DELAY * attempt)
		raise WebDAVConnectionError("GET", target, status)

	async def move(self, remote: str, destination: str) -> None:
		"""服务端 MOVE（不重传字节）；源或目标为空直接拒绝。

		固定 ``Overwrite: T``：同名文件直接覆盖，避免重复分享时 412。
		调用方应先用 ``exists()`` 探测源文件，避免无意义的 404。
		"""
		target = join_path(remote)
		dest = join_path(destination)
		if not target or not dest:
			raise ValueError("MOVE 需要源路径与目标路径")
		await self._request(
			"MOVE", target,
			headers={"Destination": self._url(dest), "Overwrite": "T"},
		)

	async def exists(self, remote: str) -> bool:
		"""远端文件是否存在：PROPFIND Depth 0，404 视为不存在。"""
		target = join_path(remote)
		if not target:
			return False
		try:
			await self._request(
				"PROPFIND", target,
				headers={"Depth": "0", "Content-Type": "application/xml"},
				data=PROPFIND_BODY,
			)
		except WebDAVStatusError as error:
			if error.status == 404:
				return False
			raise
		return True

	async def delete(self, remote: str) -> bool:
		"""删除远端文件；404 视为已经不存在，返回 False，不抛异常。

		调用方应先用 ``exists()`` 探测，避免把一次注定 404 的 DELETE 发出去。
		"""
		target = join_path(remote)
		if not target:
			return False
		try:
			await self._request("DELETE", target)
		except WebDAVStatusError as error:
			if error.status == 404:
				return False
			raise
		return True

	async def list(self, path: str = "") -> list[WebDAVEntry]:
		"""列目录（Depth 1）；目录不存在返回空列表。"""
		target = join_path(path)
		try:
			_, body = await self._request(
				"PROPFIND", target, directory=True,
				headers={"Depth": "1", "Content-Type": "application/xml"},
				data=PROPFIND_BODY,
			)
		except WebDAVStatusError as error:
			if error.status == 404:
				return []
			raise
		return parse_entries(
			body, href_prefix=self._prefix, base_path=target)


