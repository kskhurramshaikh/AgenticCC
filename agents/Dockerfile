# AgenticCC agent team, 24/7 on Render (background worker). Same tools as the local runtime:
# Python Agent SDK + Claude Code CLI, git, Playwright MCP with Chromium (Tester, Designer), Context7, Kroki,
# GitHub / Google / Render / Slack tools (in-process Python).
FROM node:22-bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv git ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# Browsers live outside $HOME, because the start script points $HOME at the persistent disk.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
ARG PLAYWRIGHT_MCP_VERSION=0.0.86
RUN npm install -g @anthropic-ai/claude-code "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" \
 && cd "$(npm root -g)/@playwright/mcp" \
 && npx --no-install playwright install --with-deps chromium \
 && npm cache clean --force

COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_MCP_CMD=playwright-mcp \
    PLAYWRIGHT_EXTRA_ARGS="--browser chromium --no-sandbox"

COPY render_start.sh /app/render_start.sh
CMD ["bash", "/app/render_start.sh"]
