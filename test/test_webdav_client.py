"""infra.webdav：路径、PROPFIND 解析与本地假 WebDAV 的读写闭环。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_webdav_client.py -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import pytest
from aiohttp import web

from infra.webdav import (
	WebDAVClient,
	WebDAVConfig,
	WebDAVStatusError,
	join_path,
	parse_entries,
)


def _range_start(header: str) -> int | None:
	"""测试端解析 ``bytes=N-``；只处理单区间。"""
	if not header.startswith("bytes="):
		return None
	value = header[len("bytes="):].split("-", 1)[0]
	return int(value) if value.isdigit() else None


def test_join_path_collapses_slashes_and_blocks_parent() -> None:
	assert join_path("兽人小说", "", "小说", "/2026/11/", "a.txt") == (
		"兽人小说/小说/2026/11/a.txt")
	assert join_path("", None, "/") == ""
	assert join_path("兽人小说\\小说") == "兽人小说/小说"
	assert join_path("兽人小说", "..", "../etc") == "兽人小说/etc"


def test_parse_entries_skips_self_and_handles_absolute_href() -> None:
	body = b"""<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:">
  <D:response>
    <D:href>https://dav.example.com/dav/%E5%85%BD%E4%BA%BA%E5%B0%8F%E8%AF%B4/</D:href>
    <D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat>
  </D:response>
  <D:response>
    <D:href>/dav/%E5%85%BD%E4%BA%BA%E5%B0%8F%E8%AF%B4/%E5%B0%8F%E8%AF%B4/</D:href>
    <D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat>
  </D:response>
  <D:response>
    <D:href>/dav/%E5%85%BD%E4%BA%BA%E5%B0%8F%E8%AF%B4/a.txt</D:href>
    <D:propstat><D:prop><D:resourcetype/></D:prop></D:propstat>
  </D:response>
</D:multistatus>"""

	entries = parse_entries(body, href_prefix="/dav", base_path="兽人小说")

	assert [(entry.path, entry.is_dir) for entry in entries] == [
		("兽人小说/小说", True),
		("兽人小说/a.txt", False),
	]


class FakeDAV:
	"""内存版 WebDAV：只实现客户端用到的方法。"""

	def __init__(self) -> None:
		self.files: dict[str, bytes] = {}
		self.dirs: set[str] = {"/dav"}
		# 路径 → 最后修改时间（PROPFIND 的 getlastmodified）
		self.mtimes: dict[str, datetime] = {}
		self.redirect_uploads = False
		# 记录 GET 的 Range 头；fail_gets 用来模拟 5xx
		self.get_ranges: list[str] = []
		self.fail_gets = False

	async def handler(self, request: web.Request) -> web.StreamResponse:
		# 客户端会给目录请求补尾斜杠，这里统一去掉
		path = unquote(request.path).rstrip("/") or "/"
		if request.method == "PROPFIND":
			return self._propfind(request, path)
		if request.method == "MKCOL":
			if path in self.dirs:
				return web.Response(status=405)
			if self._parent(path) not in self.dirs:
				return web.Response(status=409)
			self.dirs.add(path)
			return web.Response(status=201)
		if request.method == "PUT":
			if self.redirect_uploads:
				return web.Response(
					status=302, headers={"Location": "/dav/elsewhere"})
			self.files[path] = await request.read()
			self.mtimes[path] = datetime.now(timezone.utc)
			return web.Response(status=201)
		if request.method == "MOVE":
			destination = unquote(urlsplit(request.headers["Destination"]).path).rstrip("/")
			if path not in self.files:
				return web.Response(status=404)
			if destination in self.files and request.headers.get("Overwrite", "T") == "F":
				return web.Response(status=412)
			self.files[destination] = self.files.pop(path)
			self.mtimes[destination] = self.mtimes.pop(
				path, datetime.now(timezone.utc))
			return web.Response(status=201)
		if request.method == "DELETE":
			if path not in self.files:
				return web.Response(status=404)
			del self.files[path]
			self.mtimes.pop(path, None)
			return web.Response(status=204)
		if request.method == "GET":
			if self.fail_gets:
				return web.Response(status=500)
			if path not in self.files:
				return web.Response(status=404)
			body = self.files[path]
			range_header = request.headers.get("Range", "")
			self.get_ranges.append(range_header)
			start = _range_start(range_header)
			if start is None:
				return web.Response(body=body)
			if start >= len(body):
				return web.Response(
					status=416,
					headers={"Content-Range": f"bytes */{len(body)}"})
			return web.Response(
				body=body[start:], status=206,
				headers={
					"Content-Range":
						f"bytes {start}-{len(body) - 1}/{len(body)}"})
		return web.Response(status=405)

	@staticmethod
	def _parent(path: str) -> str:
		return path.rsplit("/", 1)[0] or "/"

	def _propfind(self, request: web.Request, path: str) -> web.Response:
		if path not in self.files and path not in self.dirs:
			return web.Response(status=404)
		paths = [path]
		if request.headers.get("Depth", "0") != "0":
			prefix = path.rstrip("/") + "/"
			for child in sorted(self.files) + sorted(self.dirs):
				rest = child[len(prefix):] if child.startswith(prefix) else ""
				if rest and "/" not in rest.rstrip("/"):
					paths.append(child)

		parts: list[str] = []
		for item in paths:
			is_dir = item in self.dirs
			kind = (
				"<d:resourcetype><d:collection/></d:resourcetype>"
				if is_dir else "<d:resourcetype/>")
			modified = self.mtimes.get(item)
			if modified is not None:
				kind += (
					"<d:getlastmodified>"
					f"{format_datetime(modified, usegmt=True)}"
					"</d:getlastmodified>")
			if item in self.files:
				kind += (
					"<d:getcontentlength>"
					f"{len(self.files[item])}"
					"</d:getcontentlength>")
			parts.append(
				f"<d:response><d:href>{quote(item)}</d:href><d:propstat><d:prop>"
				f"{kind}"
				"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
			)
		body = (
			'<?xml version="1.0" encoding="utf-8"?>'
			'<d:multistatus xmlns:d="DAV:">' + "".join(parts) + "</d:multistatus>"
		)
		return web.Response(
			body=body.encode("utf-8"), status=207,
			content_type="application/xml")


def test_client_roundtrip_against_fake_server(tmp_path: Path) -> None:
	"""上传逐级建目录、列表解析中文路径、下载落盘、302 不假成功。"""
	async def run() -> None:
		fake = FakeDAV()
		app = web.Application()
		app.router.add_route("*", "/dav{tail:.*}", fake.handler)
		runner = web.AppRunner(app)
		await runner.setup()
		site = web.TCPSite(runner, "127.0.0.1", 0)
		await site.start()
		port = runner.addresses[0][1]
		config = WebDAVConfig(
			base_url=f"http://127.0.0.1:{port}/dav/", root="兽人小说")
		client = WebDAVClient(config, timeout=5)
		try:
			source = tmp_path / "a.txt"
			source.write_text("正文", encoding="utf-8")
			remote = "兽人小说/小说/2026/11/a.txt"
			assert await client.upload(source, remote) == len("正文".encode())
			assert fake.files["/dav/" + remote] == "正文".encode()

			entries = await client.list("兽人小说/小说/2026/11")
			assert [entry.path for entry in entries] == [remote]
			assert entries[0].is_dir is False
			assert entries[0].size == len("正文".encode())

			target = tmp_path / "out.txt"
			await client.download(remote, target)
			assert target.read_text(encoding="utf-8") == "正文"

			with pytest.raises(WebDAVStatusError):
				await client.download("兽人小说/missing.txt", tmp_path / "x.txt")

			# 302 必须报错：跟随重定向会把 PUT 改成 GET 并假成功
			fake.redirect_uploads = True
			with pytest.raises(WebDAVStatusError):
				await client.upload(source, "兽人小说/redirected.txt")
			assert "/dav/兽人小说/redirected.txt" not in fake.files
		finally:
			await client.close()
			await runner.cleanup()

	asyncio.run(run())


def test_client_move_delete_and_modified(tmp_path: Path) -> None:
	"""MOVE 不重传字节、DELETE 幂等，list 能拿到 getlastmodified。"""
	async def run() -> None:
		fake = FakeDAV()
		app = web.Application()
		app.router.add_route("*", "/dav{tail:.*}", fake.handler)
		runner = web.AppRunner(app)
		await runner.setup()
		site = web.TCPSite(runner, "127.0.0.1", 0)
		await site.start()
		port = runner.addresses[0][1]
		config = WebDAVConfig(
			base_url=f"http://127.0.0.1:{port}/dav/", root="兽人小说")
		client = WebDAVClient(config, timeout=5)
		try:
			source = tmp_path / "a.txt"
			source.write_text("正文", encoding="utf-8")
			before = "兽人小说/迁移/2026/11/a.txt"
			after = "兽人小说/小说/2026/11/a.txt"
			await client.upload(source, before)

			entries = await client.list("兽人小说/迁移/2026/11")
			assert [entry.path for entry in entries] == [before]
			assert entries[0].modified is not None
			assert await client.exists(before) is True
			assert await client.exists(
				"兽人小说/迁移/2026/11/missing.txt") is False

			await client.move(before, after)
			assert before not in fake.files
			assert fake.files["/dav/" + after] == "正文".encode()
			assert await client.exists(before) is False
			assert await client.exists(after) is True

			assert await client.delete(after) is True
			assert await client.delete(after) is False  # 已经不存在
			assert await client.exists(after) is False
		finally:
			await client.close()
			await runner.cleanup()

	asyncio.run(run())


def test_download_resumes_from_partial(tmp_path: Path) -> None:
	"""残留 .part 时带 Range 续传，只补缺失部分。"""
	async def run() -> None:
		fake = FakeDAV()
		app = web.Application()
		app.router.add_route("*", "/dav{tail:.*}", fake.handler)
		runner = web.AppRunner(app)
		await runner.setup()
		site = web.TCPSite(runner, "127.0.0.1", 0)
		await site.start()
		port = runner.addresses[0][1]
		config = WebDAVConfig(
			base_url=f"http://127.0.0.1:{port}/dav/", root="兽人小说")
		client = WebDAVClient(config, timeout=5)
		try:
			payload = b"0123456789"
			remote = "兽人小说/a.bin"
			fake.files["/dav/" + remote] = payload
			target = tmp_path / "a.bin"
			partial = target.with_name(target.name + ".part")
			partial.write_bytes(payload[:4])

			await client.download(remote, target)

			assert target.read_bytes() == payload
			assert not partial.exists()
			assert fake.get_ranges == ["bytes=4-"]
		finally:
			await client.close()
			await runner.cleanup()

	asyncio.run(run())


def test_download_finishes_when_partial_already_complete(
	tmp_path: Path,
) -> None:
	""".part 已完整时服务端回 416，直接改名，不重复下载。"""
	async def run() -> None:
		fake = FakeDAV()
		app = web.Application()
		app.router.add_route("*", "/dav{tail:.*}", fake.handler)
		runner = web.AppRunner(app)
		await runner.setup()
		site = web.TCPSite(runner, "127.0.0.1", 0)
		await site.start()
		port = runner.addresses[0][1]
		config = WebDAVConfig(
			base_url=f"http://127.0.0.1:{port}/dav/", root="兽人小说")
		client = WebDAVClient(config, timeout=5)
		try:
			payload = b"0123456789"
			remote = "兽人小说/a.bin"
			fake.files["/dav/" + remote] = payload
			target = tmp_path / "a.bin"
			partial = target.with_name(target.name + ".part")
			partial.write_bytes(payload)

			await client.download(remote, target)

			assert target.read_bytes() == payload
			assert not partial.exists()
			assert fake.get_ranges == ["bytes=10-"]
		finally:
			await client.close()
			await runner.cleanup()

	asyncio.run(run())


def test_download_keeps_partial_when_server_fails(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""可重试状态码耗尽后抛错，但本地 .part 进度必须保留。"""
	import infra.webdav as webdav

	monkeypatch.setattr(webdav, "RETRY_DELAY", 0)

	async def run() -> None:
		fake = FakeDAV()
		app = web.Application()
		app.router.add_route("*", "/dav{tail:.*}", fake.handler)
		runner = web.AppRunner(app)
		await runner.setup()
		site = web.TCPSite(runner, "127.0.0.1", 0)
		await site.start()
		port = runner.addresses[0][1]
		config = WebDAVConfig(
			base_url=f"http://127.0.0.1:{port}/dav/", root="兽人小说")
		client = WebDAVClient(config, timeout=5)
		try:
			payload = b"0123456789"
			remote = "兽人小说/a.bin"
			fake.files["/dav/" + remote] = payload
			fake.fail_gets = True
			target = tmp_path / "a.bin"
			partial = target.with_name(target.name + ".part")
			partial.write_bytes(payload[:4])

			with pytest.raises(WebDAVStatusError):
				await client.download(remote, target)

			assert not target.exists()
			assert partial.read_bytes() == payload[:4]
		finally:
			await client.close()
			await runner.cleanup()

	asyncio.run(run())

