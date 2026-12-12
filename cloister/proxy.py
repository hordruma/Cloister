"""Token meter: an HTTP proxy between whatever agent runs a task and the models.

Agents are pointed at  http://127.0.0.1:<port>/t/<run>/<task>/<role>/v1
and the proxy forwards to that role's upstream (from the setup file), passing
streams through untouched. It listens on 127.0.0.1 only, except in a run with
--remote: then also on this machine's cluster addresses, for the agents on the
other machines (remote.py). Every response's token usage is appended to
results/<run>/usage.jsonl, so local and cloud setups are counted the same way.

Understands usage in OpenAI chat/completions/responses and Anthropic messages
formats, streamed or not.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

from .util import RESULTS, append_jsonl

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
              "cache_read_input_tokens", "cache_creation_input_tokens", "total_tokens")
HOP = {"host", "content-length", "transfer-encoding", "connection", "accept-encoding"}


def _merge_usage(acc: dict, obj) -> None:
    if not isinstance(obj, dict):
        return
    for holder in (obj, obj.get("message") if isinstance(obj.get("message"), dict) else None,
                   obj.get("response") if isinstance(obj.get("response"), dict) else None):
        if holder and isinstance(holder.get("usage"), dict):
            for k in USAGE_KEYS:
                v = holder["usage"].get(k)
                if isinstance(v, int):
                    acc[k] = max(acc.get(k, 0), v)


def normalise(u: dict) -> dict:
    tin = u.get("prompt_tokens", u.get("input_tokens", 0)) + u.get("cache_read_input_tokens", 0) \
        + u.get("cache_creation_input_tokens", 0)
    tout = u.get("completion_tokens", u.get("output_tokens", 0))
    return {"tokens_in": tin, "tokens_out": tout, "raw": u}


def make_app(roles: dict[str, dict]) -> web.Application:
    session: dict = {}

    async def on_start(app):
        session["s"] = ClientSession(timeout=ClientTimeout(total=None, sock_read=1800))

    async def on_stop(app):
        await session["s"].close()

    async def handle(req: web.Request) -> web.StreamResponse:
        run, task, role, rest = (req.match_info[k] for k in ("run", "task", "role", "rest"))
        up = roles.get(role)
        if not up:
            return web.json_response({"error": f"unknown role {role!r}"}, status=404)
        body = await req.read()
        payload = None
        if body and req.content_type == "application/json":
            payload = json.loads(body)
            if up.get("model"):
                payload["model"] = up["model"]
            if payload.get("stream") and rest.endswith("chat/completions"):
                payload.setdefault("stream_options", {})["include_usage"] = True
            body = json.dumps(payload).encode()
        headers = {k: v for k, v in req.headers.items() if k.lower() not in HOP}
        key = os.environ.get(up["api_key_env"], "") if up.get("api_key_env") else ""
        if key:
            if up.get("auth") == "x-api-key":
                headers["x-api-key"] = key
                headers.pop("Authorization", None)
            else:
                headers["Authorization"] = f"Bearer {key}"
        url = up["base_url"].rstrip("/") + "/" + rest
        if req.query_string:
            url += "?" + req.query_string
        t0 = time.monotonic()
        usage: dict = {}
        status, client_closed = None, False
        resp = web.StreamResponse()
        try:
            async with session["s"].request(req.method, url, data=body, headers=headers) as r:
                status = r.status
                resp = web.StreamResponse(status=r.status, headers={
                    k: v for k, v in r.headers.items() if k.lower() not in HOP | {"content-encoding"}})
                try:
                    await resp.prepare(req)
                except (ConnectionResetError, ConnectionError):
                    # The agent was gone before the answer started (e.g. its task ran out
                    # of time with calls still queued). Nothing was read, so no tokens
                    # can be counted; the call is still logged, flagged client_closed.
                    client_closed = True
                    return resp
                streaming = "text/event-stream" in r.headers.get("Content-Type", "")
                buf = b""
                async for chunk in r.content.iter_any():
                    try:
                        await resp.write(chunk)
                    except (ConnectionResetError, ConnectionError):
                        # The agent hung up mid-stream (e.g. OpenCode cancelled a step).
                        # Stop here and still record what was counted so far.
                        client_closed = True
                        break
                    buf += chunk
                    if streaming:
                        *lines, buf = buf.split(b"\n")
                        for line in lines:
                            if line.startswith(b"data:"):
                                try:
                                    _merge_usage(usage, json.loads(line[5:].strip()))
                                except ValueError:
                                    pass
                if not streaming and not client_closed:
                    try:
                        _merge_usage(usage, json.loads(buf))
                    except ValueError:
                        pass
                if not client_closed:
                    try:
                        await resp.write_eof()
                    except (ConnectionResetError, ConnectionError):
                        client_closed = True
        finally:
            append_jsonl(RESULTS / run / "usage.jsonl", {
                "run": run, "task": task, "role": role, "path": rest, "status": status,
                "model": (payload or {}).get("model"), "seconds": round(time.monotonic() - t0, 3),
                "client_closed": client_closed, **normalise(usage), "ts": time.time()})
        return resp

    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    app.router.add_route("*", "/t/{run}/{task}/{role}/v1/{rest:.*}", handle)
    return app


def serve(roles: dict[str, dict], port: int, also_on: list[str] | None = None) -> None:
    # 127.0.0.1 last: the run waits for it, so it only answers once every address is bound
    web.run_app(make_app(roles), host=[*also_on, "127.0.0.1"] if also_on else "127.0.0.1",
                port=port, print=None)


if __name__ == "__main__":  # python -m cloister.proxy <setup.toml> <port> [variant] [address ...]
    import sys

    from .setups import load_setup
    variant = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else None
    roles = load_setup(Path(sys.argv[1]), variant)["roles"]
    for name, url in json.loads(os.environ.get("CLOISTER_ROLE_URLS", "{}")).items():
        if name in roles:  # the addresses the run resolved (see run._start_proxy)
            roles[name]["base_url"] = url
    serve(roles, int(sys.argv[2]), sys.argv[4:])
