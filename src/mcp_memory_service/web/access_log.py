"""WOPR access log (rsilvers129 fork): who used the shared memory, and when.

rsilvers 2026-12-03: "maybe the system should keep a log of who accessed and when?"
One JSON line per request to /mcp or /api/* in the file named by MCP_ACCESS_LOG (unset -> off):
  time (UTC and EST), client address, X-Agent-ID, HTTP method + path, MCP method and tool (for /mcp),
  the search query or stored text's first 120 characters, HTTP status and duration.
Raw ASGI middleware, so the request body is read once and replayed to the app unchanged.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

EST = timezone(timedelta(hours=-5))
_MAX_BODY = 1_000_000  # only parse bodies up to 1 MB for the summary; larger ones are logged without detail


def _summary(path: str, body: bytes) -> dict:
    if not body or len(body) > _MAX_BODY:
        return {}
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    if path.endswith("/mcp"):
        out["rpc"] = data.get("method")
        params = data.get("params") or {}
        if isinstance(params, dict):
            if params.get("name"):
                out["tool"] = params.get("name")
            args = params.get("arguments") or {}
            if isinstance(args, dict):
                text = args.get("query") or args.get("content")
                if isinstance(text, str):
                    out["text"] = text[:120]
                if args.get("tags"):
                    out["tags"] = args.get("tags")
    else:
        text = data.get("query") or data.get("content")
        if isinstance(text, str):
            out["text"] = text[:120]
        if data.get("tags"):
            out["tags"] = data.get("tags")
    return out


class AccessLogMiddleware:
    def __init__(self, app):
        self.app = app
        self.path = os.getenv("MCP_ACCESS_LOG")

    async def __call__(self, scope, receive, send):
        url_path = scope.get("path", "")
        if (not self.path or scope.get("type") != "http" or url_path == "/api/health"
                or not (url_path.startswith("/mcp") or url_path.startswith("/api/"))):
            return await self.app(scope, receive, send)

        chunks = []
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        status = {"code": None}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message.get("status")
            await send(message)

        t0 = time.time()
        try:
            await self.app(scope, replay, send_wrapper)
        finally:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            now = datetime.now(timezone.utc)
            entry = {
                "utc": now.isoformat(timespec="seconds"),
                "est": now.astimezone(EST).strftime("%Y-%m-%d %H:%M:%S"),
                "client": (scope.get("client") or [None])[0],
                "agent": headers.get("x-agent-id"),
                "http": f'{scope.get("method")} {url_path}',
                "status": status["code"],
                "ms": round((time.time() - t0) * 1000),
            }
            entry.update(_summary(url_path, body))
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
