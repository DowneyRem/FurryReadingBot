"""数据同步脚本（跨平台，一份替代原 sync_data.sh / sync_data.ps1）。

把 `<repo>/data` 的运营数据与私有仓库双向同步：只处理 `data/*.json` 的提交，
固定按「提交 → `git pull --rebase` → push」执行。即使本地没有 `*.json` 变动
也会 pull，把远端更新（如本地推的 `tags.toml`）带回工作区——文件 mtime 变了，
Bot 的 JsonStore / 标签词表会自动热加载，不需要重启。内部用
`data/.git/sync.lock` 互斥（POSIX `flock` / Windows `msvcrt` 字节锁）。
只用标准库，不 import 项目模块。

用法（任意目录）：

	.venv/bin/python script/sync_data.py              # Linux / macOS（systemd、部署脚本同）
	.venv\\Scripts\\python.exe script\\sync_data.py   # Windows（Bot 的 /sync 自动选它）

退出码（与旧 .sh/.ps1 契约一致，`script/sync_linpx.py` 会透传）：

	0  成功（只拉取到远端更新 / 没有数据变动也算成功）
	1  环境问题（data 目录 / .git / 锁文件打不开）
	2  等待其他同步任务超时
	3  git 操作失败（分支不是 data / 无法确定分支 / status / add / commit）
	4  拉取远端失败（无本地提交时直接失败；有本地提交时已 rebase --abort 并保留）
	5  推送到私有仓库失败
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SYNC_BRANCH = "data"
LOCK_FILE_NAME = "sync.lock"
LOCK_TIMEOUT_SECONDS = 60.0
LOCK_RETRY_INTERVAL = 0.2

# 提交与 rebase 身份只用于本次命令（-c 临时传，不写进仓库配置）。
# rebase 重放本地提交时也需要 committer 身份，CI / 新服务器可能没有全局 git 配置。
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
BOT_IDENTITY = ("-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}")
# 与 services/sync_service.py 的 SKIPPED_HINTS 对应：文案不要随意改
SKIPPED_MESSAGE = "没有发现数据变动，跳过同步。"
# 只拉取到远端更新时的文案；不能包含 SKIPPED_HINTS 里的子串
PULLED_MESSAGE = "已拉取远端数据更新。"


def _configure_stdio() -> None:
	"""stdout / stderr 统一 UTF-8：Windows 管道默认按系统代码页会乱码。"""
	for stream in (sys.stdout, sys.stderr):
		try:
			stream.reconfigure(encoding="utf-8", errors="replace")
		except (AttributeError, ValueError, OSError):
			# 被替换成不支持 reconfigure 的流（如测试捕获）时保持原样
			pass


def _say(text: str) -> None:
	"""立即 flush：父进程超时杀脚本时也要能拿到已经产生的输出。"""
	print(text, flush=True)


def _git_env() -> dict[str, str]:
	env = os.environ.copy()
	env["GIT_TERMINAL_PROMPT"] = "0"
	env["GCM_INTERACTIVE"] = "never"
	return env


def _run_git(args: list[str], *, capture: bool = False):
	"""在 data 目录执行 git。

	capture=True 用于需要读输出的命令（status / log / rev-parse）；
	capture=False 时输出直接透传（commit / pull / push 的过程日志照旧进 journal）。
	"""
	command = ["git", *args]
	if not capture:
		return subprocess.run(
			command, cwd=str(DATA_DIR), env=_git_env(), check=False)
	return subprocess.run(
		command,
		cwd=str(DATA_DIR),
		env=_git_env(),
		capture_output=True,
		text=True,
		encoding="utf-8",
		errors="replace",
		check=False,
	)


class SyncLock:
	"""`data/.git/sync.lock` 的跨进程互斥锁（等锁最多 `LOCK_TIMEOUT_SECONDS` 秒）。"""

	def __init__(self, path: Path, *, timeout: float | None = None) -> None:
		self.path = Path(path)
		self.timeout = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
		self._fd = -1

	def acquire(self) -> bool:
		"""拿到锁返回 True；超时返回 False；打不开锁文件抛 OSError。"""
		self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
		deadline = time.monotonic() + self.timeout
		while True:
			try:
				self._try_lock()
				return True
			except OSError:
				if time.monotonic() >= deadline:
					return False
				time.sleep(LOCK_RETRY_INTERVAL)

	def _try_lock(self) -> None:
		fd = self._fd
		if os.name == "nt":
			import msvcrt

			# msvcrt 的字节范围锁要求文件至少 1 字节
			if os.fstat(fd).st_size == 0:
				os.write(fd, b"\0")
			os.lseek(fd, 0, os.SEEK_SET)
			msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
			return
		import fcntl

		fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

	def release(self) -> None:
		fd, self._fd = self._fd, -1
		if fd < 0:
			return
		try:
			if os.name == "nt":
				import msvcrt

				try:
					os.lseek(fd, 0, os.SEEK_SET)
					msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
				except OSError:
					pass
			else:
				import fcntl

				try:
					fcntl.flock(fd, fcntl.LOCK_UN)
				except OSError:
					pass
		finally:
			try:
				os.close(fd)
			except OSError:
				pass


def _check_branch() -> int:
	"""检查 data 目录与当前分支；0 表示通过，否则直接返回退出码。"""
	if not DATA_DIR.is_dir():
		_say(f"数据目录不存在：{DATA_DIR}")
		return 1
	if not (DATA_DIR / ".git").is_dir():
		_say(f"数据目录不是 git 仓库，无法同步：{DATA_DIR}")
		return 1
	result = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], capture=True)
	branch = (result.stdout or "").strip()
	if result.returncode != 0 or not branch:
		_say("无法确定数据仓库当前分支，已放弃同步。")
		return 3
	if branch != SYNC_BRANCH:
		_say(f"数据仓库当前分支是 {branch}，不是 {SYNC_BRANCH}，已放弃同步。")
		return 3
	return 0


def _current_head() -> str:
	"""当前 HEAD 提交号；读不出来返回空串（只用来判断 pull 是否带来变化）。"""
	result = _run_git(["rev-parse", "HEAD"], capture=True)
	if result.returncode != 0:
		return ""
	return (result.stdout or "").strip()


def _has_unpushed_commits() -> bool:
	"""origin/data 之后是否还有本地提交（在 pull 之后调用，远端引用已刷新）。"""
	unpushed = _run_git(
		["log", "--oneline", f"origin/{SYNC_BRANCH}..HEAD"], capture=True)
	return unpushed.returncode == 0 and bool((unpushed.stdout or "").strip())


def _sync_locked() -> int:
	"""持锁执行「提交 *.json → pull --rebase → push」，返回退出码。

	顺序固定：先提交本地 *.json（工作区干净），再 pull --rebase（把远端更新
	带回来并重放本地提交），最后只在有本地提交要推时 push。没有本地变更时
	也要 pull，才能拿到远端更新（如本地推的 tags.toml）；两边都没变才跳过。
	"""
	status = _run_git(["status", "-s", "--", ":(glob)*.json"], capture=True)
	if (status.stderr or "").strip():
		print(status.stderr.rstrip(), file=sys.stderr, flush=True)
	if status.returncode != 0:
		_say("读取仓库状态失败。")
		return 3

	local_committed = False
	if (status.stdout or "").strip():
		_say("检测到本地有新的数据，正在提交...")
		add = _run_git(["add", "--", ":(glob)*.json"])
		if add.returncode != 0:
			return 3
		message = f"同步数据：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
		commit = _run_git([
			*BOT_IDENTITY,
			"commit", "-m", message,
		])
		if commit.returncode != 0:
			return 3
		local_committed = True

	# 无论有没有本地提交都要 pull：本地提交先落成 commit，工作区是干净的，
	# 不依赖 rebase.autoStash（stash 会把运行期 JSON 暂时收走）。
	head_before = _current_head()
	pull = _run_git([*BOT_IDENTITY, "pull", "origin", SYNC_BRANCH, "--rebase"])
	if pull.returncode != 0:
		if local_committed:
			_say("拉取远端数据失败，本次同步已放弃（本地提交仍然保留）。")
		else:
			_say("拉取远端数据失败，本次同步已放弃。")
		# 别把半截 rebase 留在仓库里；失败与否都不影响退出码
		_run_git(["rebase", "--abort"], capture=True)
		return 4
	head_after = _current_head()
	# 没有本地提交时 HEAD 变了，说明这次 pull 从远端带回了新提交。
	remote_pulled = (
		not local_committed
		and bool(head_before)
		and head_after != head_before)

	needs_push = _has_unpushed_commits()
	if not needs_push:
		if remote_pulled:
			_say(PULLED_MESSAGE)
			return 0
		if local_committed:
			# 本地提交经 rebase 后已与远端一致（如补丁已被远端包含）
			_say("数据同步到私有仓库成功！")
			return 0
		_say(SKIPPED_MESSAGE)
		return 0

	if not local_committed and not remote_pulled:
		_say("没有新的数据变动，但本地有未推送的提交，继续推送。")
	if remote_pulled:
		_say(PULLED_MESSAGE)

	push = _run_git(["push", "origin", SYNC_BRANCH])
	if push.returncode != 0:
		_say("推送到私有仓库失败，请检查网络或凭据配置。")
		return 5

	_say("数据同步到私有仓库成功！")
	return 0


def main() -> int:
	"""脚本入口（不接受参数）。"""
	_configure_stdio()
	code = _check_branch()
	if code != 0:
		return code

	lock = SyncLock(DATA_DIR / ".git" / LOCK_FILE_NAME)
	try:
		try:
			acquired = lock.acquire()
		except OSError as exc:
			_say(f"无法打开同步锁文件：{exc}")
			return 1
		if not acquired:
			_say("等待其他同步任务超时，本次跳过。")
			return 2
		return _sync_locked()
	finally:
		lock.release()


if __name__ == "__main__":
	raise SystemExit(main())
