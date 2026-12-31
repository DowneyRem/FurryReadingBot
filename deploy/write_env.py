#!/usr/bin/env python3
"""从环境变量生成项目根目录 .env（供 GitHub Actions 远端部署调用）。

- 每个 KEY 只写一行，避免 dotenv 解析跨行值失败。
- PIXIV_TOKENS、PIXIV_COOKIE：把换行 / 已有 || 统一成 ``a || b``。
- PIXIV_API 空着时写成 app。app 必须有 PIXIV_TOKENS，web 必须有 PIXIV_COOKIE。
- SHARE_MODE 空着时写成 prod。只能是 test / prod。
- 值用双引号包裹，内部反斜杠与双引号转义。

用法（远端工作目录为仓库根）::

	export BOT_TOKEN=... PIXIV_COOKIE=...  # 由 ssh-action envs 注入
	python3 deploy/write_env.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


KEYS = (
	"BOT_TOKEN",
	"PIXIV_TOKENS",
	"PIXIV_COOKIE",
	"PIXIV_API",
	"SHARE_MODE",
	"FURRY_READING",
	"FURRY_NOVELS",
	"TEST_CHANNEL",
	"TRANSIT_CHANNEL",
	"FURRY_READING_NEW_GROUP",
	"TEST_GROUP",
	"WEBDAV_BASEURL",
	"WEBDAV_USERNAME",
	"WEBDAV_PASSWORD",
	"WEBDAV_TEST_ROOT",
)

ALWAYS_REQUIRED = (
	"BOT_TOKEN",
	"FURRY_READING",
	"FURRY_NOVELS",
	"TEST_CHANNEL",
)


def one_line_cookie(value: str) -> str:
	parts: list[str] = []
	for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
		for piece in line.split("||"):
			s = piece.strip()
			if s:
				parts.append(s)
	seen: set[str] = set()
	out: list[str] = []
	for p in parts:
		if p not in seen:
			seen.add(p)
			out.append(p)
	return " || ".join(out)


def quote_env(value: str) -> str:
	return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def main() -> int:
	root = Path.cwd()
	lines: list[str] = []
	mode = ((os.environ.get("PIXIV_API") or "app").strip().lower() or "app")
	share_mode = ((os.environ.get("SHARE_MODE") or "prod").strip().lower() or "prod")
	for key in KEYS:
		raw = os.environ.get(key, "") or ""
		if key in {"PIXIV_COOKIE", "PIXIV_TOKENS"}:
			raw = one_line_cookie(raw)
		elif key == "PIXIV_API":
			raw = mode
		elif key == "SHARE_MODE":
			raw = share_mode
		lines.append(f"{key}={quote_env(raw)}")
	path = root / ".env"
	path.write_text("\n".join(lines) + "\n", encoding="utf-8")

	missing: list[str] = []
	for k in ALWAYS_REQUIRED:
		if not (os.environ.get(k) or "").strip():
			missing.append(k)
	tokens = one_line_cookie(os.environ.get("PIXIV_TOKENS", "") or "")
	cookie = one_line_cookie(os.environ.get("PIXIV_COOKIE", "") or "")
	if mode == "app" and not tokens:
		missing.append("PIXIV_TOKENS")
	elif mode == "web" and not cookie:
		missing.append("PIXIV_COOKIE")
	elif mode == "auto" and not tokens and not cookie:
		missing.extend(["PIXIV_TOKENS", "PIXIV_COOKIE"])
	elif mode not in {"app", "web", "auto"}:
		missing.append("PIXIV_API")
	if share_mode not in {"test", "prod"}:
		missing.append(f"SHARE_MODE={share_mode!r}")
	if missing:
		print(".env 已写入，但以下项不合格: " + ", ".join(missing), file=sys.stderr)
		return 1
	print(f"wrote {path} ({len(lines)} keys)", file=sys.stderr)
	return 0


if __name__ == "__main__":
	raise SystemExit(main())
