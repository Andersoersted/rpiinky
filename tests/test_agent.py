"""Loopback tests run the real Rust process and Python worker with fake panel I/O."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sys

from aiohttp import ClientSession, FormData, web
from PIL import Image
import pytest


ROOT = Path(__file__).resolve().parents[1]
AGENT = Path(os.environ.get("INKY_TEST_AGENT", ROOT / "target/debug/rpiinky"))
LOCAL_KEY = "local-test-key-123"
PAIR = "pair_" + "x" * 43


def photo(size=(800, 480), colour="red"):
    buf = BytesIO()
    Image.new("RGB", size, colour).save(buf, "JPEG")
    return buf.getvalue()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def offer(identity, payload, force=False, profile="colour"):
    return {"type": "offer", "id": identity, "size": len(payload), "sha256": digest(payload),
            "resolution": [800, 480], "force": force, "profile": profile}


@asynccontextmanager
async def agent(tmp, **overrides):
    if not AGENT.is_file():
        pytest.fail("Build the Rust agent first with cargo build --locked")
    mode = tmp / "mode"
    mode.touch(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("INKY_")}
    env.update(INKY_STATE_DIR=str(tmp), INKY_BIND="127.0.0.1:0", INKY_PYTHON=sys.executable,
               INKY_WORKER=str(ROOT / "tests/fake_panel.py"), INKY_FAKE_LOG=str(tmp / "calls"),
               INKY_FAKE_MODE_FILE=str(mode), INKY_LOCAL_TOKEN=LOCAL_KEY,
               INKY_REFRESH_TIMEOUT_SECS="1", **overrides)
    process = await asyncio.create_subprocess_exec(str(AGENT), env=env, stderr=asyncio.subprocess.PIPE)
    try:
        line = (await asyncio.wait_for(process.stderr.readline(), timeout=8)).decode()
        assert line.startswith("rpiinky ready on 127.0.0.1:"), line
        async with ClientSession(base_url="http://" + line.split()[-1]) as client:
            yield client
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), timeout=5)
        stderr = (await process.stderr.read()).decode()
        assert PAIR not in stderr and LOCAL_KEY not in stderr


def test_managed_without_config_stays_read_only(tmp_path):
    async def run():
        async with agent(tmp_path) as client:
            assert (await (await client.get("/health")).json())["resolution"] == [800, 480]
            info = await (await client.get("/api/v1/info")).json()
            assert info["managed"] and "hub_url" not in info
            assert "Send photo" not in await (await client.get("/")).text()
            assert (await client.get("/api/v1/preview")).status == 404
            for path in ("/api/v1/display/image", "/api/v1/display/clear", "/backup", "/update"):
                assert (await client.post(path, headers={"X-Inky-Key": LOCAL_KEY})).status == 403
    asyncio.run(run())


@pytest.mark.parametrize("lifetime", ["warm", "idle", "on-demand"])
def test_standalone_worker_lifecycle_and_exclusion(tmp_path, lifetime):
    async def run():
        async with agent(tmp_path, INKY_MODE="standalone", INKY_WORKER_MODE=lifetime, INKY_WORKER_IDLE_SECS="1",
                         INKY_FAKE_DELAY="0.15", INKY_HUB_URL="http://127.0.0.1:1",
                         INKY_PAIRING_TOKEN=PAIR) as client:
            assert "Send photo" in await (await client.get("/")).text()
            assert "hub_url" not in await (await client.get("/api/v1/info")).json()
            assert not (tmp_path / "device.key").exists()
            assert (await client.post("/api/v1/display/clear")).status == 401
            headers = {"X-Inky-Key": LOCAL_KEY}
            upload = FormData()
            upload.add_field("file", photo((480, 800)), filename="local.jpg")
            request = asyncio.ensure_future(client.post("/api/v1/display/image?portrait=true",
                                                        headers=headers, data=upload))
            for _ in range(100):
                if (tmp_path / "refreshing").exists():
                    break
                await asyncio.sleep(.01)
            assert (await client.post("/api/v1/display/clear", headers=headers)).status == 409
            assert (await request).status == 200
            assert (await (await client.get("/api/v1/info")).json())["status"]["orientation"] == "portrait"
            assert Image.open(BytesIO(await (await client.get("/api/v1/preview")).read())).size == (800,480)
            if lifetime == "idle":
                await asyncio.sleep(2.2)
            assert (await client.post("/api/v1/display/clear", headers=headers)).status == 200
            assert (await (await client.get("/api/v1/info")).json())["status"]["orientation"] == "landscape"
            assert len((tmp_path / "calls").read_text().splitlines()) == 2
            assert len(list(tmp_path.glob("frame-*.jpg"))) == 1
            assert len((tmp_path / "probes").read_text().splitlines()) == {"warm": 1, "idle": 2, "on-demand": 3}[lifetime]
    asyncio.run(run())


@asynccontextmanager
async def gateway(tmp):
    """Emulate an invitation whose successful reply was lost, then a real socket."""
    sessions = asyncio.Queue()
    seen = []

    async def pair(req):
        assert req.headers["X-Inky-Key"] == PAIR
        public = (await req.json())["device_hash"]
        assert public == digest((tmp / "device.key").read_text().splitlines()[1].encode())
        seen.append(public)
        return web.json_response({}, status=401)

    async def connect(req):
        assert digest(req.headers["X-Inky-Key"].encode()) == seen[0]
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        done = asyncio.Event()
        await sessions.put((ws, done))
        await done.wait()
        return ws

    app = web.Application()
    app.router.add_post("/device/v1/pair", pair)
    app.router.add_get("/device/v1/connect", connect)
    runner = web.AppRunner(app, shutdown_timeout=.2)
    await runner.setup()
    site = web.TCPSite(runner, host="127.0.0.1", port=0)
    await site.start()

    @asynccontextmanager
    async def stream(last):
        ws, done = await asyncio.wait_for(sessions.get(), 6)
        try:
            hello = await ws.receive_json(timeout=3)
            assert hello["type"] == "hello" and hello["shown"] == last
            await ws.send_json({"type": "ready", "orientation": "landscape"})
            yield ws
        finally:
            done.set()

    try:
        yield dict(INKY_HUB_URL=f"http://127.0.0.1:{runner.addresses[0][1]}", INKY_PAIRING_TOKEN=PAIR), stream
        assert len(seen) == 1
    finally:
        await runner.cleanup()


async def send(ws, message, data):
    await ws.send_json(message)
    assert await ws.receive_json(timeout=3) == {"type": "need", "id": message["id"]}
    await ws.send_bytes(data)
    return await ws.receive_json(timeout=8)


def test_durable_receipts_bypass_pixels_on_restart(tmp_path):
    async def run():
        data = photo()
        async with gateway(tmp_path) as (config, stream):
            async with agent(tmp_path, **config) as client, stream(None) as ws:
                info = await (await client.get("/api/v1/info")).json()
                assert info["hub_url"] == config["INKY_HUB_URL"] + "/"
                assert PAIR not in json.dumps(info)
                result = await send(ws, offer("one", data, True), data)
                assert result == {"type": "ack", "sha256": digest(data), "matched": False, "id": "one"}
                preview = await client.get("/api/v1/preview")
                assert preview.content_type == "image/jpeg" and await preview.read() == data
                assert (tmp_path / "device.key").stat().st_mode & 0o777 == 0o600
                before = json.loads((tmp_path / "current.json").read_text())["shown_at"]
            async with agent(tmp_path, **config), stream("one") as ws:
                await ws.send_json(offer("one", data, True))
                assert await ws.receive_json(timeout=3) == result
                await ws.send_json(offer("two", data))
                assert (await ws.receive_json(timeout=3))["matched"] is True
                assert json.loads((tmp_path / "current.json").read_text())["shown_at"] == before
                assert (await send(ws, offer("three", data, profile="new"), data))["matched"] is False
                assert (await send(ws, offer("four", data, True, "new"), data))["matched"] is False
                assert len((tmp_path / "calls").read_text().splitlines()) == 3
    asyncio.run(run())


def test_bad_delivery_timeout_recovery_and_uncertain_repaint(tmp_path):
    async def run():
        data = photo()
        async with gateway(tmp_path) as (config, stream):
            async with agent(tmp_path, **config) as client, stream(None) as ws:
                assert (await send(ws, offer("one", data), data))["type"] == "ack"
                await ws.send_json({**offer("bad", data), "resolution": [400, 300]})
                assert (await ws.receive_json(timeout=2))["type"] == "failed"
                assert (await send(ws, offer("corrupt", data, True), data[:-1]))["reason"] == "digest_mismatch"
                for fault in ("timeout", "crash", "fail"):
                    (tmp_path / "mode").write_text(fault)
                    assert (await send(ws, offer(fault, data, True), data))["type"] == "failed"
                    assert await (await client.get("/api/v1/preview")).read() == data
                    assert (tmp_path / "refreshing").exists()
                (tmp_path / "mode").write_text("")
            async with agent(tmp_path, **config), stream(None) as ws:
                assert (await send(ws, offer("retry", data), data))["type"] == "ack"
                assert len((tmp_path / "calls").read_text().splitlines()) == 2
                assert not (tmp_path / "refreshing").exists()
    asyncio.run(run())


def test_disconnect_mid_refresh_reconciles_before_next_offer(tmp_path):
    async def run():
        data = photo()
        async with gateway(tmp_path) as (config, stream), agent(tmp_path, INKY_FAKE_DELAY="0.35", **config):
            async with stream(None) as ws:
                await ws.send_json(offer("sent", data, True))
                assert await ws.receive_json(timeout=3) == {"type": "need", "id": "sent"}
                await ws.send_bytes(data)
                for _ in range(100):
                    if (tmp_path / "refreshing").exists():
                        break
                    await asyncio.sleep(.01)
                assert (tmp_path / "refreshing").exists()
                await ws.close()
            async with stream("sent") as ws:
                await ws.send_json(offer("same", data))
                assert (await ws.receive_json(timeout=3))["matched"] is True
                assert len((tmp_path / "calls").read_text().splitlines()) == 1
                await ws.send_json({"type": "reboot", "id": "unsafe"})
                assert await ws.receive_json(timeout=3) == {"type": "result", "id": "unsafe", "status": "error"}
                assert not (tmp_path / "maintenance.request").exists()
    asyncio.run(run())


def test_indexed_frame_preview_restart_and_format_switch(tmp_path):
    from display_worker import INDEXED_FORMAT
    from test_display import indexed_frame

    async def run():
        data = indexed_frame(5)
        async with gateway(tmp_path) as (config, stream):
            config["INKY_FAKE_INDEXED"] = "1"
            async with agent(tmp_path, **config) as client, stream(None) as ws:
                info = await (await client.get("/api/v1/info")).json()
                assert info["indexed_format"] == INDEXED_FORMAT
                assert (await send(ws, offer("one", data), data))["type"] == "ack"
                preview = await client.get("/api/v1/preview")
                assert preview.content_type == "image/png" and await preview.read() == data
                assert (tmp_path / "calls").read_text().strip() == digest(bytes([5]) * 800 * 480)
            async with agent(tmp_path, **config) as client, stream("one") as ws:
                assert await (await client.get("/api/v1/preview")).read() == data
                await ws.send_json(offer("two", data))
                assert (await ws.receive_json(timeout=3))["matched"] is True
                bad = indexed_frame(7)
                assert (await send(ws, offer("bad", bad), bad))["type"] == "failed"
                assert await (await client.get("/api/v1/preview")).read() == data
                assert (await send(ws, offer("three", photo()), photo()))["type"] == "ack"
                assert not list(tmp_path.glob("frame-*.png"))
                assert len(list(tmp_path.glob("frame-*.jpg"))) == 1
    asyncio.run(run())
