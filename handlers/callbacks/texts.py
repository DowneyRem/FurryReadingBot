"""下载 / 分享回调共用的提示文案。

两个回调都要给同一句「作者当前不能下载 / 分享」提示；放在这里，
`share.py` 与 `download.py` 各自 import 它，不会互相成环。
"""

from __future__ import annotations


def forbidden_text(status: str, author_name: str) -> str:
	"""作者当前不能下载 / 分享时的提示；`status` 来自 `policy.author` 的判定。"""
	if status == "blacklisted":
		return f"作者 {author_name} 已禁止通过本 Bot 下载与分享"
	return f"作者 {author_name} 不在兽人作者名单中，暂不能下载与分享"