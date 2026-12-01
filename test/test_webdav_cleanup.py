"""临时区清理已移除：WebDAV 不再使用「待确认」目录。

归档时机见 handlers.callbacks.share.archive_official。
"""

from __future__ import annotations


def test_pending_cleanup_removed() -> None:
	"""cleanup_pending_loop / upload_pending 已从 WebDAVService 删除。"""
	import services.webdav_service as mod

	assert not hasattr(mod, "cleanup_pending_loop")
	assert not hasattr(mod.WebDAVService, "upload_pending")
	assert not hasattr(mod.WebDAVService, "promote")
	assert not hasattr(mod.WebDAVService, "discard")
	assert not hasattr(mod.WebDAVService, "cleanup_pending")
