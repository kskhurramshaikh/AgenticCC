"""Extra tools per agent:
• render_diagram (Architect, Product, PM, Documentor): renders Mermaid/PlantUML/C4/BPMN… to SVG in docs/diagrams/
  via the public Kroki service. Mermaid inside Markdown also renders natively on GitHub.
• External MCP servers: Context7 (up-to-date library docs) for technical agents; Playwright (headless browser)
  for ACC Tester and ACC Designer when Node/npx is installed.
"""
import os
import re
import shlex
import shutil
from pathlib import Path

import aiohttp
from claude_agent_sdk import create_sdk_mcp_server, tool

KROKI = os.getenv("KROKI_URL", "https://kroki.io")
DIAGRAM_TYPES = ["mermaid", "plantuml", "c4plantuml", "bpmn", "d2", "graphviz", "structurizr", "erd", "excalidraw"]
DIAGRAM_AGENTS = {"architect", "product", "pm", "documentor", "designer"}
CONTEXT7_AGENTS = {"architect", "developer", "tester", "devops", "designer"}
PLAYWRIGHT_AGENTS = {"tester", "designer"}


def make_diagram_server(agent_key: str, product_dir: Path):
    if agent_key not in DIAGRAM_AGENTS:
        return None, []

    @tool("render_diagram",
          "Render a diagram to SVG and save it under docs/diagrams/ in the product repo. Types: "
          + ", ".join(DIAGRAM_TYPES) + ". Link the SVG from Markdown docs. (For Markdown on GitHub, a ```mermaid "
          "block also renders natively, so use this when you need an image file.)",
          {"type": "object", "properties": {
              "kind": {"type": "string", "enum": DIAGRAM_TYPES},
              "source": {"type": "string", "description": "diagram source code"},
              "name": {"type": "string", "description": "file name without extension, e.g. call-flow-inbound"}},
           "required": ["kind", "source", "name"]})
    async def render_diagram(args):
        name = re.sub(r"[^a-z0-9-]+", "-", args["name"].lower()).strip("-") or "diagram"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(f"{KROKI}/{args['kind']}/svg", data=args["source"].encode("utf-8"),
                                  headers={"Content-Type": "text/plain"}, timeout=aiohttp.ClientTimeout(total=60)) as r:
                    body = await r.read()
                    if r.status != 200:
                        return {"content": [{"type": "text", "text": f"Render failed ({r.status}): {body[:500].decode(errors='replace')}"}],
                                "is_error": True}
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Render failed: {e}"}], "is_error": True}
        out = product_dir / "docs" / "diagrams" / f"{name}.svg"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(body)
        src = out.with_suffix(f".{args['kind']}")
        src.write_text(args["source"], encoding="utf-8")  # keep the editable source next to the image
        return {"content": [{"type": "text", "text": f"Saved docs/diagrams/{name}.svg (source: docs/diagrams/{src.name})"}]}

    return (create_sdk_mcp_server(name="diagrams", version="1.0.0", tools=[render_diagram]),
            ["mcp__diagrams__render_diagram"])


def external_servers(agent_key: str) -> tuple[dict, list[str]]:
    """External MCP servers (config dicts) and the tool-name prefixes to auto-allow."""
    servers, allowed = {}, []
    if agent_key in CONTEXT7_AGENTS and os.getenv("CONTEXT7_ENABLED", "1") == "1":
        cfg = {"type": "http", "url": "https://mcp.context7.com/mcp"}
        if os.getenv("CONTEXT7_API_KEY"):
            cfg["headers"] = {"CONTEXT7_API_KEY": os.environ["CONTEXT7_API_KEY"]}
        servers["context7"] = cfg
        allowed.append("mcp__context7")
    pw_cmd = os.getenv("PLAYWRIGHT_MCP_CMD")  # e.g. "playwright-mcp" (pinned, in the Render image); default: npx
    if agent_key in PLAYWRIGHT_AGENTS and os.getenv("PLAYWRIGHT_ENABLED", "1") == "1" and (pw_cmd or shutil.which("npx")):
        command, args = (pw_cmd, []) if pw_cmd else ("npx", ["-y", "@playwright/mcp@latest"])
        args += ["--headless", "--isolated"] + shlex.split(os.getenv("PLAYWRIGHT_EXTRA_ARGS", ""))
        if agent_key == "designer":  # desktop-sized screenshots of mockups, saved where share_image can post them
            args += ["--viewport-size", "1440x900", "--output-dir", "design/screenshots"]
        servers["playwright"] = {"type": "stdio", "command": command, "args": args}
        allowed.append("mcp__playwright")
    return servers, allowed
