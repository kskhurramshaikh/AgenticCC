"""Render tools for ACC DevOps, scoped to AgenticCC only.

A Render API key can reach every service in the account (NEXUS, DataOS, ...), so these tools never take
raw service IDs. They look services up by name, inside RENDER_WORKSPACE_ID only, and refuse any service
whose name doesn't start with RENDER_SERVICE_PREFIX (default "acc-").
• Read (no approval): list services, service info + recent deploys, logs, env var KEYS (values never shown)
• Change (human Approve in Slack): trigger a deploy, set an env var
Infra changes themselves go through product/render.yaml (a Blueprint with autoSync): edit it, then the
human-approved git push applies it.
"""
import os
from typing import Awaitable, Callable

import aiohttp
from claude_agent_sdk import create_sdk_mcp_server, tool

API = "https://api.render.com/v1"
RENDER_AGENTS = {"devops"}
Approve = Callable[[str, dict], Awaitable[tuple[bool, str]]]


def _ok(t):
    return {"content": [{"type": "text", "text": t}]}


def _err(t):
    return {"content": [{"type": "text", "text": t}], "is_error": True}


def _schema(props, required):
    return {"type": "object", "properties": props, "required": required}


class Render:
    def __init__(self, api_key: str, workspace_id: str, prefix: str):
        self.key, self.ws, self.prefix = api_key, workspace_id, prefix

    async def call(self, method: str, path: str, payload=None, params=None):
        async with aiohttp.ClientSession() as s:
            async with s.request(method, API + path, json=payload, params=params,
                                 headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json"},
                                 timeout=aiohttp.ClientTimeout(total=60)) as r:
                body = await r.json(content_type=None) if r.status not in (202, 204) or r.content_length else {}
                if r.status >= 300:
                    raise RuntimeError(f"Render API {r.status}: {(body or {}).get('message') if isinstance(body, dict) else body}")
                return body

    async def services(self) -> list[dict]:
        rows = await self.call("GET", "/services", params={"ownerId": self.ws, "limit": "100"})
        return [r["service"] for r in rows if r["service"]["name"].startswith(self.prefix)]

    async def service(self, name: str) -> dict:
        if not name.startswith(self.prefix):
            raise PermissionError(f"Only AgenticCC services (names starting '{self.prefix}') are allowed.")
        for s in await self.services():
            if s["name"] == name:
                return s
        raise LookupError(f"No AgenticCC service named '{name}'. Use render_list_services.")


def make_server(agent_key: str, approve: Approve, render: "Render | None"):
    if agent_key not in RENDER_AGENTS or render is None:
        return None, []
    name_prop = {"name": {"type": "string", "description": f"service name, starts with '{render.prefix}'"}}

    @tool("render_list_services", "List AgenticCC services on Render (name, type, plan, region, URL, suspended).",
          _schema({}, []))
    async def list_services(args):
        try:
            rows = await render.services()
        except Exception as e:
            return _err(str(e))
        if not rows:
            return _ok(f"No services starting with '{render.prefix}' yet. They come from product/render.yaml.")
        out = []
        for s in rows:
            d = s.get("serviceDetails") or {}
            out.append(f"- {s['name']} ({s['type']}, plan {d.get('plan', '?')}, {d.get('region', '?')}) "
                       f"{d.get('url', '')} suspended={s.get('suspended')}")
        return _ok("\n".join(out))

    @tool("render_service_info", "Show one AgenticCC service's settings and its 5 latest deploys with status.",
          _schema(name_prop, ["name"]))
    async def service_info(args):
        try:
            s = await render.service(args["name"])
            deps = await render.call("GET", f"/services/{s['id']}/deploys", params={"limit": "5"})
        except Exception as e:
            return _err(str(e))
        d = s.get("serviceDetails") or {}
        env = d.get("envSpecificDetails") or {}
        lines = [f"{s['name']} — {s['type']}, plan {d.get('plan')}, region {d.get('region')}, url {d.get('url')}",
                 f"repo {s.get('repo')} branch {s.get('branch')} rootDir {s.get('rootDir')} autoDeploy {s.get('autoDeploy')}",
                 f"build: {env.get('buildCommand')} | start: {env.get('startCommand')} | health: {d.get('healthCheckPath')}",
                 "Recent deploys:"]
        for row in deps:
            dp = row["deploy"]
            c = dp.get("commit") or {}
            lines.append(f"- {dp['status']} {dp.get('createdAt', '')[:19]} {c.get('id', '')[:7]} {(c.get('message') or '').splitlines()[0][:60] if c.get('message') else ''}")
        return _ok("\n".join(lines))

    @tool("render_logs", "Read recent logs of an AgenticCC service (newest first). Optional text filter.",
          _schema({**name_prop, "limit": {"type": "integer", "description": "max lines, default 100, max 300"},
                   "text": {"type": "string", "description": "only lines containing this text"}}, ["name"]))
    async def logs(args):
        try:
            s = await render.service(args["name"])
            params = {"ownerId": render.ws, "resource": s["id"], "direction": "backward",
                      "limit": str(min(int(args.get("limit") or 100), 300))}
            if args.get("text"):
                params["text"] = args["text"]
            d = await render.call("GET", "/logs", params=params)
        except Exception as e:
            return _err(str(e))
        rows = d.get("logs", []) if isinstance(d, dict) else []
        return _ok("\n".join(f"{r.get('timestamp', '')[:19]} {r.get('message', '')}" for r in rows) or "No logs.")

    @tool("render_env_keys", "List the environment variable NAMES set on an AgenticCC service (values are never shown).",
          _schema(name_prop, ["name"]))
    async def env_keys(args):
        try:
            s = await render.service(args["name"])
            rows = await render.call("GET", f"/services/{s['id']}/env-vars", params={"limit": "100"})
        except Exception as e:
            return _err(str(e))
        return _ok(", ".join(r["envVar"]["key"] for r in rows) or "No env vars.")

    @tool("render_deploy", "Trigger a deploy of an AgenticCC service (latest commit). Needs human Approve.",
          _schema({**name_prop, "clear_cache": {"type": "boolean"},
                   "reason": {"type": "string", "description": "why, shown to the approver"}}, ["name", "reason"]))
    async def deploy(args):
        try:
            s = await render.service(args["name"])
        except Exception as e:
            return _err(str(e))
        ok, note = await approve("Render deploy", {"service": s["name"], "clear_cache": bool(args.get("clear_cache")),
                                                   "reason": args["reason"]})
        if not ok:
            return _err(f"Deploy not approved ({note}). Don't retry; ask in the thread.")
        try:
            d = await render.call("POST", f"/services/{s['id']}/deploys",
                                  {"clearCache": "clear" if args.get("clear_cache") else "do_not_clear"})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Deploy {d.get('id', '')} started ({d.get('status', 'queued')}). Check with render_service_info.")

    @tool("render_set_env", "Set (create or update) one environment variable on an AgenticCC service. Needs human "
          "Approve. Takes effect on the next deploy. Never use for secrets you invented; ask a human for real values.",
          _schema({**name_prop, "key": {"type": "string"}, "value": {"type": "string"},
                   "reason": {"type": "string"}}, ["name", "key", "value", "reason"]))
    async def set_env(args):
        try:
            s = await render.service(args["name"])
        except Exception as e:
            return _err(str(e))
        ok, note = await approve("Render env var", {"service": s["name"], "key": args["key"],
                                                    "value": "(hidden, %d chars)" % len(args["value"]), "reason": args["reason"]})
        if not ok:
            return _err(f"Not approved ({note}).")
        try:
            await render.call("PUT", f"/services/{s['id']}/env-vars/{args['key']}", {"value": args["value"]})
        except Exception as e:
            return _err(str(e))
        return _ok(f"Set {args['key']} on {s['name']}. Run render_deploy for it to take effect.")

    tools = [list_services, service_info, logs, env_keys, deploy, set_env]
    return (create_sdk_mcp_server(name="render", version="1.0.0", tools=tools),
            [f"mcp__render__{t.name}" for t in tools])
