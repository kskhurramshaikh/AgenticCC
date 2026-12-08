"""GitHub tools that run inside this Python process, so tokens never reach an agent's shell.

• Every agent with a GitHub token configured can READ issues and milestones.
• ACC PM can create and update issues, milestones and comments (PM_GITHUB_TOKEN: Issues read/write).
• ACC Developer can push the repo (DEVELOPER_GITHUB_TOKEN: Contents + Workflows read/write, Pull requests
  read/write, Actions read-only). Every push asks a human to Approve first.
• ACC DevOps, Developer and Tester can read GitHub Actions (CI) runs and their failed steps.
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


CI_AGENTS = {"devops", "developer", "tester"}  # read GitHub Actions results (Developer token: Actions read-only)


def _ci_tools(token: str) -> list:
    """Read-only GitHub Actions tools. Workflow files themselves change via git (human-approved push)."""

    @tool("gh_list_workflow_runs", "List recent GitHub Actions (CI) runs: workflow, branch, commit, status and result.",
          _schema({"branch": {"type": "string"}, "workflow": {"type": "string", "description": "file name, e.g. ci.yml"},
                   "limit": {"type": "integer", "description": "default 10, max 30"}}, []))
    async def gh_list_workflow_runs(args):
        path = f"/repos/{_repo()}/actions/workflows/{args['workflow']}/runs" if args.get("workflow") \
            else f"/repos/{_repo()}/actions/runs"
        params = {"per_page": str(min(int(args.get("limit") or 10), 30))}
        if args.get("branch"):
            params["branch"] = args["branch"]
        try:
            d = await _gh("GET", path, token, params=params)
        except Exception as e:
            return _err(str(e))
        rows = [f"run {r['id']} | {r['name']} | {r['head_branch']} {r['head_sha'][:7]} | {r['status']}"
                f"/{r.get('conclusion') or '-'} | {r['created_at']} | {r['html_url']}" for r in d.get("workflow_runs", [])]
        return _ok("\n".join(rows) or "No workflow runs yet.")

    @tool("gh_get_workflow_run", "Show one CI run's jobs and steps, flagging which failed. Use after gh_list_workflow_runs.",
          _schema({"run_id": {"type": "integer"}}, ["run_id"]))
    async def gh_get_workflow_run(args):
        try:
            d = await _gh("GET", f"/repos/{_repo()}/actions/runs/{args['run_id']}/jobs", token)
        except Exception as e:
            return _err(str(e))
        out = []
        for j in d.get("jobs", []):
            out.append(f"job {j['name']}: {j['status']}/{j.get('conclusion') or '-'} {j['html_url']}")
            for st in j.get("steps", []):
                mark = "FAILED " if st.get("conclusion") == "failure" else ""
                out.append(f"  - {mark}{st['name']}: {st.get('conclusion') or st['status']}")
        return _ok("\n".join(out) or "No jobs.")

    return [gh_list_workflow_runs, gh_get_workflow_run]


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

    if agent_key == "pm" and tokens.get("pm_projects"):
        tools += _project_tools(tokens["pm_projects"], repo_root)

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

    if agent_key in CI_AGENTS and tokens.get("developer"):
        tools += _ci_tools(tokens["developer"])

    if not tools:
        return None, []
    return (create_sdk_mcp_server(name="github", version="1.0.0", tools=tools),
            [f"mcp__github__{t.name}" for t in tools])


# ---------------- GitHub Projects (v2) board for ACC PM ----------------
# Needs a classic token with the "project" scope (PM_PROJECTS_GITHUB_TOKEN); fine-grained tokens can't
# manage user-owned Projects.
GQL = "https://api.github.com/graphql"
BOARD_FIELDS = {
    "Owner": ["Product", "Architect", "PM", "Documentor", "Developer", "Tester", "DevOps", "Human"],
    "Phase": ["1 Discovery", "2 Architecture", "3 Kickoff", "4 Build"],
    "Priority": ["P0", "P1", "P2", "P3"],
}
COLORS = ["BLUE", "GREEN", "YELLOW", "ORANGE", "RED", "PINK", "PURPLE", "GRAY"]


async def _gql(token: str, query: str, variables: dict | None = None) -> dict:
    async with aiohttp.ClientSession() as s:
        async with s.post(GQL, json={"query": query, "variables": variables or {}},
                          headers={"Authorization": f"Bearer {token}"}) as r:
            body = await r.json(content_type=None)
    if body.get("errors"):
        raise RuntimeError("; ".join(e.get("message", "") for e in body["errors"]))
    return body["data"]


def _project_tools(token: str, repo_root: Path) -> list:
    import json as _json
    state_file = repo_root / "agents" / "state" / "pm_project.json"

    def load() -> dict:
        try:
            return _json.loads(state_file.read_text())
        except Exception:
            return {}

    def save(d: dict) -> None:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(_json.dumps(d, indent=1))

    async def fields(project_id: str) -> dict:
        d = await _gql(token, """query($id:ID!){ node(id:$id){ ... on ProjectV2 { fields(first:50){ nodes{
            ... on ProjectV2FieldCommon { id name dataType }
            ... on ProjectV2SingleSelectField { id name options { id name } } } } } } }""", {"id": project_id})
        return {f["name"]: f for f in d["node"]["fields"]["nodes"] if f}

    async def project_id() -> str:
        pid = load().get("id")
        if not pid:
            raise RuntimeError("Board not set up yet. Call gh_project_setup first.")
        return pid

    async def item_for_issue(pid: str, number: int) -> tuple[str, str]:
        owner, name = _repo().split("/")
        d = await _gql(token, """query($o:String!,$n:String!,$num:Int!){ repository(owner:$o,name:$n){
            issue(number:$num){ id projectItems(first:20){ nodes{ id project{ id } } } } } }""",
                       {"o": owner, "n": name, "num": number})
        issue = d["repository"]["issue"]
        if not issue:
            raise RuntimeError(f"Issue #{number} not found")
        for it in issue["projectItems"]["nodes"]:
            if it["project"]["id"] == pid:
                return issue["id"], it["id"]
        return issue["id"], ""

    @tool("gh_project_setup", "Create (once) the 'AgenticCC Board' GitHub Project, with fields "
          "Status, Owner, Phase, Priority, Target date. Safe to call again; returns the board URL.",
          _schema({"title": {"type": "string"}}, []))
    async def gh_project_setup(args):
        title = args.get("title") or "AgenticCC Board"
        try:
            st = load()
            if not st.get("id"):
                owner, name = _repo().split("/")
                d = await _gql(token, """query($o:String!,$n:String!){ viewer{ id projectsV2(first:50){ nodes{ id number title url } } }
                    repository(owner:$o,name:$n){ id } }""", {"o": owner, "n": name})
                existing = [p for p in d["viewer"]["projectsV2"]["nodes"] if p["title"] == title]
                if existing:
                    proj = existing[0]
                else:
                    proj = (await _gql(token, """mutation($o:ID!,$t:String!){ createProjectV2(input:{ownerId:$o,title:$t}){
                        projectV2{ id number title url } } }""", {"o": d["viewer"]["id"], "t": title}))["createProjectV2"]["projectV2"]
                st = {"id": proj["id"], "number": proj["number"], "url": proj["url"], "title": proj["title"]}
                save(st)
            have = await fields(st["id"])
            created = []
            for fname, opts in BOARD_FIELDS.items():
                if fname not in have:
                    await _gql(token, """mutation($p:ID!,$n:String!,$o:[ProjectV2SingleSelectFieldOptionInput!]!){
                        createProjectV2Field(input:{projectId:$p,dataType:SINGLE_SELECT,name:$n,singleSelectOptions:$o}){ clientMutationId } }""",
                               {"p": st["id"], "n": fname,
                                "o": [{"name": o, "color": COLORS[i % len(COLORS)], "description": ""} for i, o in enumerate(opts)]})
                    created.append(fname)
            if "Target date" not in have:
                await _gql(token, """mutation($p:ID!){ createProjectV2Field(input:{projectId:$p,dataType:DATE,name:"Target date"}){ clientMutationId } }""",
                           {"p": st["id"]})
                created.append("Target date")
        except Exception as e:
            return _err(str(e))
        return _ok(f"Board ready: {st['url']}" + (f" (added fields: {', '.join(created)})" if created else ""))

    @tool("gh_project_add_issue", "Add a GitHub issue to the AgenticCC Board.",
          _schema({"number": {"type": "integer"}}, ["number"]))
    async def gh_project_add_issue(args):
        try:
            pid = await project_id()
            content_id, item = await item_for_issue(pid, args["number"])
            if not item:
                await _gql(token, """mutation($p:ID!,$c:ID!){ addProjectV2ItemById(input:{projectId:$p,contentId:$c}){ item{ id } } }""",
                           {"p": pid, "c": content_id})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Issue #{args['number']} is on the board")

    @tool("gh_project_set", "Set a board field for an issue: Status (Todo / In Progress / Done), Owner, Phase, "
          "Priority (single-select option names) or 'Target date' (YYYY-MM-DD). Adds the issue to the board if needed.",
          _schema({"number": {"type": "integer"}, "field": {"type": "string"}, "value": {"type": "string"}},
                  ["number", "field", "value"]))
    async def gh_project_set(args):
        try:
            pid = await project_id()
            content_id, item = await item_for_issue(pid, args["number"])
            if not item:
                item = (await _gql(token, """mutation($p:ID!,$c:ID!){ addProjectV2ItemById(input:{projectId:$p,contentId:$c}){ item{ id } } }""",
                                   {"p": pid, "c": content_id}))["addProjectV2ItemById"]["item"]["id"]
            fs = await fields(pid)
            f = fs.get(args["field"])
            if not f:
                return _err(f"No field '{args['field']}'. Fields: {', '.join(fs)}")
            if f.get("options") is not None:
                opt = next((o for o in f["options"] if o["name"].lower() == args["value"].lower()), None)
                if not opt:
                    return _err(f"'{args['value']}' isn't an option of {f['name']}: {', '.join(o['name'] for o in f['options'])}")
                value = {"singleSelectOptionId": opt["id"]}
            elif f.get("dataType") == "DATE":
                value = {"date": args["value"][:10]}
            elif f.get("dataType") == "NUMBER":
                value = {"number": float(args["value"])}
            else:
                value = {"text": args["value"]}
            await _gql(token, """mutation($p:ID!,$i:ID!,$f:ID!,$v:ProjectV2FieldValue!){
                updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:$v}){ clientMutationId } }""",
                       {"p": pid, "i": item, "f": f["id"], "v": value})
        except Exception as e:
            return _err(str(e))
        return _ok(f"#{args['number']}: {args['field']} = {args['value']}")

    @tool("gh_project_list", "List everything on the AgenticCC Board with its Status, Owner, Phase, Priority and Target date.",
          _schema({}, []))
    async def gh_project_list(args):
        try:
            pid = await project_id()
            d = await _gql(token, """query($id:ID!){ node(id:$id){ ... on ProjectV2 { url items(first:100){ nodes{
                content{ ... on Issue { number title state } ... on DraftIssue { title } }
                fieldValues(first:20){ nodes{
                  ... on ProjectV2ItemFieldSingleSelectValue { name field{ ... on ProjectV2FieldCommon { name } } }
                  ... on ProjectV2ItemFieldDateValue { date field{ ... on ProjectV2FieldCommon { name } } } } } } } } } }""",
                           {"id": pid})
        except Exception as e:
            return _err(str(e))
        lines = []
        for it in d["node"]["items"]["nodes"]:
            c = it["content"] or {}
            vals = {v["field"]["name"]: v.get("name") or v.get("date") for v in it["fieldValues"]["nodes"] if v and v.get("field")}
            lines.append(f"#{c.get('number', '-')} {c.get('title', '')} | " +
                         " | ".join(f"{k}: {vals.get(k, '-')}" for k in ("Status", "Owner", "Phase", "Priority", "Target date")))
        return _ok(f"{d['node']['url']}\n" + ("\n".join(lines) or "Board is empty."))

    return [gh_project_setup, gh_project_add_issue, gh_project_set, gh_project_list]
