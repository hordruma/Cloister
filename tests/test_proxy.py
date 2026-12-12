"""The token meter must count the same tokens the upstream reports, streamed or not."""
import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from cloister import proxy, util


def upstream_app() -> web.Application:
    async def chat(req):
        body = await req.json()
        if body.get("stream"):
            assert body["stream_options"]["include_usage"] is True
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(req)
            await resp.write(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
            await resp.write(b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7}}\n\n')
            await resp.write(b"data: [DONE]\n\n")
            return resp
        return web.json_response({"choices": [{"message": {"content": "hi"}}],
                                  "usage": {"prompt_tokens": 5, "completion_tokens": 3}})

    async def messages(req):  # Anthropic-style stream
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":20,"cache_read_input_tokens":4,"output_tokens":1}}}\n\n')
        await resp.write(b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":9}}\n\n')
        return resp

    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/messages", messages)
    return app


def test_meter(tmp_path, monkeypatch):
    monkeypatch.setattr(util, "RESULTS", tmp_path)
    monkeypatch.setattr(proxy, "RESULTS", tmp_path)

    async def go():
        up = TestServer(upstream_app())
        await up.start_server()
        roles = {"hard": {"base_url": str(up.make_url("/v1")), "model": "m-hard"}}
        client = TestClient(TestServer(proxy.make_app(roles)))
        await client.start_server()
        base = "/t/run1/some-repo__pr1/hard/v1"
        r = await client.post(base + "/chat/completions", json={"model": "x", "messages": []})
        assert (await r.json())["choices"][0]["message"]["content"] == "hi"
        r = await client.post(base + "/chat/completions", json={"model": "x", "stream": True, "messages": []})
        assert b"[DONE]" in await r.read()
        r = await client.post(base + "/messages", json={"model": "x", "stream": True, "messages": []})
        await r.read()
        r = await client.post("/t/run1/some-repo__pr1/nope/v1/chat/completions", json={})
        assert r.status == 404
        await client.close()
        await up.close()

    asyncio.run(go())
    rows = [json.loads(line) for line in (tmp_path / "run1" / "usage.jsonl").read_text().splitlines()]
    assert [(r["tokens_in"], r["tokens_out"]) for r in rows] == [(5, 3), (11, 7), (24, 9)]
    assert all(r["model"] == "m-hard" and r["role"] == "hard" for r in rows)


def test_client_hangs_up_mid_stream(tmp_path, monkeypatch):
    """OpenCode may cancel a stream; the meter must survive and still log the call."""
    monkeypatch.setattr(util, "RESULTS", tmp_path)
    monkeypatch.setattr(proxy, "RESULTS", tmp_path)

    async def slow(req):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        for i in range(50):
            await resp.write(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
            await asyncio.sleep(0.02)
        return resp

    async def go():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", slow)
        up = TestServer(app)
        await up.start_server()
        client = TestClient(TestServer(proxy.make_app({"hard": {"base_url": str(up.make_url("/v1"))}})))
        await client.start_server()
        r = await client.post("/t/run2/T__1/hard/v1/chat/completions",
                              json={"model": "x", "stream": True, "messages": []})
        await r.content.read(10)
        r.close()  # hang up
        await asyncio.sleep(1.5)
        await client.close()
        await up.close()

    asyncio.run(go())
    rows = [json.loads(line) for line in (tmp_path / "run2" / "usage.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["role"] == "hard"


def test_client_gone_before_the_answer_starts(tmp_path, monkeypatch):
    """A task can end with calls still queued at the model server: the agent is gone
    when the answer finally starts (aiohttp then refuses to write the headers, seen
    4 Dec 2026). The meter must log the call, flagged, and not raise."""
    monkeypatch.setattr(util, "RESULTS", tmp_path)
    monkeypatch.setattr(proxy, "RESULTS", tmp_path)
    real_prepare, calls = web.StreamResponse.prepare, []

    async def prepare(self, request):
        if "/t/run3/" in request.path and not calls:
            calls.append(1)
            raise ConnectionResetError("Cannot write to closing transport")
        return await real_prepare(self, request)

    monkeypatch.setattr(web.StreamResponse, "prepare", prepare)

    async def go():
        up = TestServer(upstream_app())
        await up.start_server()
        client = TestClient(TestServer(proxy.make_app({"hard": {"base_url": str(up.make_url("/v1"))}})))
        await client.start_server()
        r = await client.post("/t/run3/T__1/hard/v1/chat/completions", json={"model": "x", "messages": []})
        assert r.status != 500  # the handler did not raise
        await client.close()
        await up.close()

    asyncio.run(go())
    rows = [json.loads(line) for line in (tmp_path / "run3" / "usage.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["client_closed"] is True and rows[0]["tokens_in"] == 0


def test_meter_takes_the_runs_addresses(tmp_path, monkeypatch):
    """The run hands the meter the addresses it resolved (a lane may have fallen back),
    so the two cannot disagree."""
    import subprocess
    import sys
    from pathlib import Path

    from cloister import run

    seen = {}

    def popen(cmd, cwd=None, env=None):
        seen.update(cmd=cmd, env=env)
        raise RuntimeError("stop here")

    monkeypatch.setattr(subprocess, "Popen", popen)
    try:
        run._start_proxy(Path("setups/x.toml"), 1234, "B",
                         {"hard": {"base_url": "http://10.0.1.1:8090/v1", "model": "writer"}})
    except RuntimeError:
        pass
    assert seen["cmd"][:3] == [sys.executable, "-m", "cloister.proxy"]
    assert json.loads(seen["env"]["CLOISTER_ROLE_URLS"]) == {"hard": "http://10.0.1.1:8090/v1"}
