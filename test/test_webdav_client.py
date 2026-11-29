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
			if path not in self.files:
				return web.Response(status=404)
			return web.Response(body=self.files[path])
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
			pending = "兽人小说/待确认/2026/11/a.txt"
			official = "兽人小说/小说/2026/11/a.txt"
			await client.upload(source, pending)

			entries = await client.list("兽人小说/待确认/2026/11")
			assert [entry.path for entry in entries] == [pending]
			assert entries[0].modified is not None
			assert await client.exists(pending) is True
			assert await client.exists(
				"兽人小说/待确认/2026/11/missing.txt") is False

			await client.move(pending, official)
			assert pending not in fake.files
			assert fake.files["/dav/" + official] == "正文".encode()
			assert await client.exists(pending) is False
			assert await client.exists(official) is True

			assert await client.delete(official) is True
			assert await client.delete(official) is False  # 已经不存在
			assert await client.exists(official) is False
		finally:
			await client.close()
			await runner.cleanup()

	asyncio.run(run())
