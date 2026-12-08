"""Keeps the local AgenticCC folder and GitHub in sync, automatically.

Every GIT_SYNC_INTERVAL seconds, and after every agent turn:
1. Docs changes (product/docs/**, product/README.md: journal, PRD, ADRs, meeting notes...) are committed
   automatically as "docs: auto-sync".
2. Remote changes (merged PRs, edits made on GitHub) are pulled with rebase; uncommitted work is stashed
   and restored around the pull.
3. Local commits are pushed:
   • docs-only commits → pushed automatically (GIT_AUTO_PUSH_DOCS=1);
   • commits that touch code → a human Approves in #acc-dev first (or set GIT_AUTO_PUSH_CODE=1).
4. If a pull hits a conflict, it is aborted (nothing lost) and the humans are alerted in #acc-dev.
"""
import asyncio
import base64
import logging
import os
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("acc.git")

DOC_PREFIXES = ("product/docs/", "product/README.md")
IDENT = ["-c", "user.name=ACC Sync", "-c", "user.email=sync@agenticcc.bot"]


class GitSync:
    def __init__(self, repo_root: Path, token: str,
                 notify: Callable[[str], Awaitable[None]],
                 ask_push: Callable[[str, str], Awaitable[bool]]):
        self.root = repo_root
        self.token = token
        self.notify = notify            # post a message to #acc-dev
        self.ask_push = ask_push        # (summary, details) -> approved?
        self.lock = asyncio.Lock()
        self.auto_docs = os.getenv("GIT_AUTO_PUSH_DOCS", "1") == "1"
        self.auto_code = os.getenv("GIT_AUTO_PUSH_CODE", "0") == "1"
        self._asked_sha: str | None = None     # don't re-ask for the same unpushed HEAD
        self._approval_task: asyncio.Task | None = None
        self._last_alert: str | None = None
        self._pending = False

    # ---------- git helpers ----------
    def _auth_env(self) -> dict:
        basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}

    async def _git(self, *args: str, auth: bool = False) -> tuple[int, str]:
        p = await asyncio.create_subprocess_exec(
            "git", *IDENT, *args, cwd=str(self.root), env=self._auth_env() if auth else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await p.communicate()
        return p.returncode, out.decode(errors="replace").replace(self.token, "***").strip()

    async def _alert(self, text: str) -> None:
        if text != self._last_alert:      # don't spam the same problem every cycle
            self._last_alert = text
            await self.notify(text)

    # ---------- one sync pass ----------
    async def sync_once(self) -> str:
        async with self.lock:
            code, branch = await self._git("rev-parse", "--abbrev-ref", "HEAD")
            if code != 0 or branch == "HEAD":
                return "skip: not on a branch"
            if (self.root / ".git" / "rebase-merge").exists() or (self.root / ".git" / "rebase-apply").exists():
                await self._alert(":warning: *Git sync paused*: a rebase is in progress in the local repo. "
                                  "A human needs to finish or abort it.")
                return "skip: rebase in progress"

            # 1. auto-commit docs changes
            _, status = await self._git("status", "--porcelain", "-uall")
            doc_paths = []
            for line in status.splitlines():
                path = line[3:].split(" -> ")[-1].strip().strip('"')
                if path.startswith(DOC_PREFIXES):
                    doc_paths.append(path)
            if doc_paths:
                await self._git("add", "-A", "--", *doc_paths)
                await self._git("commit", "-m", f"docs: auto-sync ({len(doc_paths)} file(s))",
                                "--author", "ACC Documentor <documentor@agenticcc.bot>")

            # 2. pull remote changes
            code, out = await self._git("fetch", "origin", auth=True)
            if code != 0:
                await self._alert(f":warning: *Git sync*: can't reach GitHub (`git fetch` failed).\n```{out[-800:]}```")
                return "fetch failed"
            has_remote = (await self._git("rev-parse", "--verify", "--quiet", f"origin/{branch}"))[0] == 0
            if has_remote:
                behind = int((await self._git("rev-list", "--count", f"HEAD..origin/{branch}"))[1] or 0)
                if behind:
                    code, out = await self._git("pull", "--rebase", "--autostash", "origin", branch, auth=True)
                    if code != 0:
                        await self._git("rebase", "--abort")
                        await self._alert(f":rotating_light: *Git sync conflict* on `{branch}`: GitHub has {behind} new "
                                          "commit(s) that conflict with local work. I aborted the pull, so nothing is "
                                          f"lost. A human needs to resolve it.\n```{out[-1200:]}```")
                        return "conflict"
                    log.info("pulled %d commit(s) from origin/%s", behind, branch)

            # 3. push local commits
            base = f"origin/{branch}" if has_remote else None
            ahead = int((await self._git("rev-list", "--count", f"{base}..HEAD" if base else "HEAD"))[1] or 0)
            if not ahead:
                self._last_alert = None
                return "in sync"
            if base:
                _, files = await self._git("diff", "--name-only", f"{base}..HEAD")
            else:
                _, files = await self._git("ls-tree", "-r", "--name-only", "HEAD")
            files = [f for f in files.splitlines() if f]
            docs_only = all(f.startswith(DOC_PREFIXES) for f in files)
            if (docs_only and self.auto_docs) or self.auto_code:
                return await self._push(branch, ahead)

            # code changes: ask a human once per HEAD (in the background, so syncing continues)
            _, head = await self._git("rev-parse", "HEAD")
            if head != self._asked_sha and not (self._approval_task and not self._approval_task.done()):
                self._asked_sha = head
                _, log_lines = await self._git("log", "--oneline", f"{base}..HEAD" if base else "-20")
                code_files = [f for f in files if not f.startswith(DOC_PREFIXES)]
                summary = f"{ahead} local commit(s) on `{branch}` include code changes"
                details = (f"Commits:\n{log_lines}\n\nCode files ({len(code_files)}):\n" + "\n".join(code_files[:40]))
                self._approval_task = asyncio.create_task(self._approve_and_push(summary, details, branch))
            return "waiting for approval"

    async def _push(self, branch: str, n: int) -> str:
        code, out = await self._git("push", "-u", "origin", f"HEAD:{branch}", auth=True)
        if code != 0:
            await self._alert(f":warning: *Git sync*: push to `{branch}` failed.\n```{out[-1200:]}```")
            return "push failed"
        log.info("pushed %d commit(s) to origin/%s", n, branch)
        self._last_alert = None
        return f"pushed {n}"

    async def _approve_and_push(self, summary: str, details: str, branch: str) -> None:
        try:
            if await self.ask_push(summary, details):
                async with self.lock:
                    await self._git("pull", "--rebase", "--autostash", "origin", branch, auth=True)
                    ahead = int((await self._git("rev-list", "--count", f"origin/{branch}..HEAD"))[1] or 0)
                    if ahead:
                        await self._push(branch, ahead)
        except Exception:
            log.exception("approval/push failed")

    # ---------- triggers ----------
    def poke(self) -> None:
        """Call after an agent turn; coalesces bursts into one sync shortly after."""
        if not self._pending:
            self._pending = True
            asyncio.get_running_loop().call_later(5, lambda: asyncio.create_task(self._run_poked()))

    async def _run_poked(self) -> None:
        self._pending = False
        try:
            log.info("git sync: %s", await self.sync_once())
        except Exception:
            log.exception("git sync failed")

    async def run_forever(self, interval: int) -> None:
        while True:
            try:
                log.info("git sync: %s", await self.sync_once())
            except Exception:
                log.exception("git sync failed")
            await asyncio.sleep(interval)
