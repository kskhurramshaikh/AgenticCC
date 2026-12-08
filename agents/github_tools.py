"""GitHub tools that run inside this Python process, so tokens never reach an agent's shell.

• Every agent with a GitHub token configured can READ issues and milestones.
• ACC PM can create and update issues, milestones and comments (PM_GITHUB_TOKEN: Issues read/write).
• ACC Developer can push the repo (DEVELOPER_GITHUB_TOKEN: Contents read/write). Every push asks a
  human to Approve first.
"""
import asyncio
import base64
import os
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp
from claude_agent_sdk import create_sdk_mcp_server, tool

API = "https://api.github.com"
Approve = Callable[[str, dict], Awaitable[tuple[bool, str]]]


def _repo() -> str:
    return os.getenv("GITHUB_REPO", "kskhurramshaikh/AgenticCC")


def _ok(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _schema(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}


async def _gh(method: str, path: str, token: str, payload: dict | None = None, params: dict | None = None):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    async with aiohttp.ClientSession() as s:
        async with s.request(method, API + path, headers=headers, json=payload, params=params) as r:
            body = await r.json(content_type=None) if r.status != 204 else {}
            if r.status >= 300:
                msg = body.get("message") if isinstance(body, dict) else body
                raise RuntimeError(f"GitHub {r.status}: {msg}")
            return body


def _fmt_issue(i: dict) -> str:
    labels = ", ".join(lb["name"] for lb in i.get("labels", [])) or "-"
    ms = (i.get("milestone") or {}).get("title", "-")
    return f"#{i['number']} [{i['state']}] {i['title']}  (labels: {labels}; milestone: {ms})"


def make_server(agent_key: str, approve: Approve, tokens: dict[str, str], repo_root: Path):
    """Returns (mcp_server, tool_names) for this agent, or (None, []) if it has no GitHub tools."""
    tools = []
    read_token = tokens.get("pm") or tokens.get("developer")

    if read_token:
        @tool("gh_list_issues", "List issues in the AgenticCC GitHub repo (the project task list).",
              _schema({"state": {"type": "string", "enum": ["open", "closed", "all"]},
                       "labels": {"type": "string", "description": "comma-separated label filter"},
                       "milestone": {"type": "string", "description": "milestone number, '*' or 'none'"}}, []))
        async def gh_list_issues(args):
            params = {"state": args.get("state") or "open", "per_page": 100}
            for k in ("labels", "milestone"):
                if args.get(k):
                    params[k] = args[k]
            try:
                items = await _gh("GET", f"/repos/{_repo()}/issues", read_token, params=params)
            except Exception as e:
                return _err(str(e))
            lines = [_fmt_issue(i) for i in items if "pull_request" not in i]
            return _ok("\n".join(lines) or "No issues.")

        @tool("gh_get_issue", "Read one GitHub issue with its comments.",
              _schema({"number": {"type": "integer"}}, ["number"]))
        async def gh_get_issue(args):
            n = args["number"]
            try:
                i = await _gh("GET", f"/repos/{_repo()}/issues/{n}", read_token)
                cs = await _gh("GET", f"/repos/{_repo()}/issues/{n}/comments", read_token, params={"per_page": 50})
            except Exception as e:
                return _err(str(e))
            comments = "\n".join(f"- {c['user']['login']}: {c['body']}" for c in cs) or "(no comments)"
            return _ok(f"{_fmt_issue(i)}\n\n{i.get('body') or ''}\n\nComments:\n{comments}")

        @tool("gh_list_milestones", "List milestones in the AgenticCC repo.",
              _schema({"state": {"type": "string", "enum": ["open", "closed", "all"]}}, []))
        async def gh_list_milestones(args):
            try:
                ms = await _gh("GET", f"/repos/{_repo()}/milestones", read_token,
                               params={"state": args.get("state") or "open", "per_page": 100})
            except Exception as e:
                return _err(str(e))
            return _ok("\n".join(f"#{m['number']} {m['title']} — due {m.get('due_on') or '-'}; "
                                 f"open {m['open_issues']}, closed {m['closed_issues']}" for m in ms) or "No milestones.")

        @tool("gh_list_pulls", "List pull requests in the AgenticCC repo.",
              _schema({"state": {"type": "string", "enum": ["open", "closed", "all"]}}, []))
        async def gh_list_pulls(args):
            try:
                prs = await _gh("GET", f"/repos/{_repo()}/pulls", read_token,
                                params={"state": args.get("state") or "open", "per_page": 50})
            except Exception as e:
                return _err(str(e))
            return _ok("\n".join(f"PR #{p['number']} [{p['state']}] {p['title']} ({p['head']['ref']} → {p['base']['ref']}) "
                                 f"{p['html_url']}" for p in prs) or "No pull requests.")

        @tool("gh_get_pull", "Read a pull request: description, changed files, reviews and comments.",
              _schema({"number": {"type": "integer"}}, ["number"]))
        async def gh_get_pull(args):
            n = args["number"]
            try:
                p = await _gh("GET", f"/repos/{_repo()}/pulls/{n}", read_token)
                files = await _gh("GET", f"/repos/{_repo()}/pulls/{n}/files", read_token, params={"per_page": 100})
                reviews = await _gh("GET", f"/repos/{_repo()}/pulls/{n}/reviews", read_token)
                comments = await _gh("GET", f"/repos/{_repo()}/issues/{n}/comments", read_token)
            except Exception as e:
                return _err(str(e))
            f = "\n".join(f"- {x['filename']} (+{x['additions']}/-{x['deletions']})" for x in files)
            r = "\n".join(f"- {x['user']['login']}: {x['state']} {x.get('body') or ''}" for x in reviews) or "(none)"
            c = "\n".join(f"- {x['user']['login']}: {x['body']}" for x in comments) or "(none)"
            return _ok(f"PR #{n} [{p['state']}] {p['title']}\n{p.get('body') or ''}\n\nFiles:\n{f}\n\nReviews:\n{r}\n\nComments:\n{c}")

        @tool("gh_search_code", "Search code in the AgenticCC repo on GitHub (default branch).",
              _schema({"query": {"type": "string"}}, ["query"]))
        async def gh_search_code(args):
            try:
                res = await _gh("GET", "/search/code", read_token, params={"q": f"{args['query']} repo:{_repo()}", "per_page": 30})
            except Exception as e:
                return _err(str(e))
            return _ok("\n".join(i["path"] for i in res.get("items", [])) or "No matches.")

        tools += [gh_list_issues, gh_get_issue, gh_list_milestones, gh_list_pulls, gh_get_pull, gh_search_code]

    if agent_key == "pm" and tokens.get("pm"):
        pm = tokens["pm"]

        @tool("gh_create_issue", "Create a task/issue. Use labels for owner (owner:developer, owner:tester, ...), "
              "type (feature, bug, docs, infra) and phase.",
              _schema({"title": {"type": "string"}, "body": {"type": "string"},
                       "labels": {"type": "array", "items": {"type": "string"}},
                       "milestone": {"type": "integer"}}, ["title", "body"]))
        async def gh_create_issue(args):
            payload = {k: args[k] for k in ("title", "body", "labels", "milestone") if args.get(k) is not None}
            try:
                i = await _gh("POST", f"/repos/{_repo()}/issues", pm, payload)
            except Exception as e:
                return _err(str(e))
            return _ok(f"Created {_fmt_issue(i)} {i['html_url']}")

        @tool("gh_update_issue", "Update an issue: state (open/closed), title, body, labels (replaces all) or milestone.",
              _schema({"number": {"type": "integer"}, "state": {"type": "string", "enum": ["open", "closed"]},
                       "title": {"type": "string"}, "body": {"type": "string"},
                       "labels": {"type": "array", "items": {"type": "string"}},
                       "milestone": {"type": "integer"}}, ["number"]))
        async def gh_update_issue(args):
            payload = {k: args[k] for k in ("state", "title", "body", "labels", "milestone") if args.get(k) is not None}
            try:
                i = await _gh("PATCH", f"/repos/{_repo()}/issues/{args['number']}", pm, payload)
            except Exception as e:
                return _err(str(e))
            return _ok(f"Updated {_fmt_issue(i)}")

        @tool("gh_comment_issue", "Add a comment to an issue (status updates, decisions, links).",
              _schema({"number": {"type": "integer"}, "body": {"type": "string"}}, ["number", "body"]))
        async def gh_comment_issue(args):
            try:
                c = await _gh("POST", f"/repos/{_repo()}/issues/{args['number']}/comments", pm, {"body": args["body"]})
            except Exception as e:
                return _err(str(e))
            return _ok(f"Commented: {c['html_url']}")

        @tool("gh_create_milestone", "Create a milestone (phase or release). due_on is ISO date YYYY-MM-DD.",
              _schema({"title": {"type": "string"}, "description": {"type": "string"},
                       "due_on": {"type": "string"}}, ["title"]))
        async def gh_create_milestone(args):
            payload = {"title": args["title"]}
            if args.get("description"):
                payload["description"] = args["description"]
            if args.get("due_on"):
                payload["due_on"] = args["due_on"][:10] + "T23:59:59Z"
            try:
                m = await _gh("POST", f"/repos/{_repo()}/milestones", pm, payload)
            except Exception as e:
                return _err(str(e))
            return _ok(f"Created milestone #{m['number']} {m['title']}")

        @tool("gh_create_label", "Create a label (e.g. owner:developer, priority:p1, phase:2). color is hex without #.",
              _schema({"name": {"type": "string"}, "color": {"type": "string"}, "description": {"type": "string"}}, ["name"]))
        async def gh_create_label(args):
            payload = {"name": args["name"], "color": args.get("color") or "ededed"}
            if args.get("description"):
                payload["description"] = args["description"]
            try:
                await _gh("POST", f"/repos/{_repo()}/labels", pm, payload)
            except Exception as e:
                return _err(str(e))
            return _ok(f"Created label {args['name']}")

        tools += [gh_create_issue, gh_update_issue, gh_comment_issue, gh_create_milestone, gh_create_label]

    if agent_key == "developer" and tokens.get("developer"):
        dev = tokens["developer"]

        async def _git(*args: str, env: dict | None = None) -> tuple[int, str]:
            p = await asyncio.create_subprocess_exec("git", *args, cwd=str(repo_root), env=env,
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await p.communicate()
            return p.returncode, out.decode(errors="replace").replace(dev, "***")

        @tool("git_push", "Push committed work on the current branch to GitHub (origin). A human must Approve "
              "each push. Commit first with `git add` / `git commit`.", _schema({}, []))
        async def git_push(args):
            _, branch = await _git("rev-parse", "--abbrev-ref", "HEAD")
            branch = branch.strip()
            code, log = await _git("log", "--oneline", f"origin/{branch}..HEAD")
            if code != 0:
                _, log = await _git("log", "--oneline", "-10")
            approved, note = await approve("git push", {"command": f"git push origin {branch}",
                                                        "repo": _repo(), "commits": log.strip() or "(none)"})
            if not approved:
                return _err(f"Push not approved ({note}). Don't retry; ask in the thread.")
            basic = base64.b64encode(f"x-access-token:{dev}".encode()).decode()
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
                   "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                   "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}
            code, out = await _git("push", "origin", f"HEAD:{branch}", env=env)
            return (_ok if code == 0 else _err)(f"git push exit {code}\n{out[-3000:]}")

        @tool("gh_create_pull_request", "Open a pull request from a pushed branch into main (or another base). "
              "Reference issues in the body (e.g. 'Closes #12').",
              _schema({"title": {"type": "string"}, "head": {"type": "string"}, "base": {"type": "string"},
                       "body": {"type": "string"}, "draft": {"type": "boolean"}}, ["title", "head", "body"]))
        async def gh_create_pull_request(args):
            payload = {"title": args["title"], "head": args["head"], "base": args.get("base") or "main",
                       "body": args["body"], "draft": bool(args.get("draft"))}
            try:
                p = await _gh("POST", f"/repos/{_repo()}/pulls", dev, payload)
            except Exception as e:
                return _err(str(e))
            return _ok(f"Opened PR #{p['number']}: {p['html_url']}")

        @tool("gh_comment_pull", "Comment on a pull request (e.g. answer review feedback).",
              _schema({"number": {"type": "integer"}, "body": {"type": "string"}}, ["number", "body"]))
        async def gh_comment_pull(args):
            try:
                c = await _gh("POST", f"/repos/{_repo()}/issues/{args['number']}/comments", dev, {"body": args["body"]})
            except Exception as e:
                return _err(str(e))
            return _ok(f"Commented: {c['html_url']}")

        tools += [git_push, gh_create_pull_request, gh_comment_pull]

    if not tools:
        return None, []
    return (create_sdk_mcp_server(name="github", version="1.0.0", tools=tools),
            [f"mcp__github__{t.name}" for t in tools])
