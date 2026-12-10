"""The whole flow against a fake Home Assistant: a real websocket + REST server speaking HA's protocol."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app import db
from app.config import Config
from app.faces import Match
from app.ha import HomeAssistant
from app.service import CoffeeService


class FakeHA:
    """Just enough of Home Assistant: auth, subscriptions, entity state, camera, notify."""

    def __init__(self):
        self.ws = None
        self.subscribed = asyncio.Event()
        self.notifications: list[tuple[str, dict]] = []
        self.stream_opens = 0
        self.stream_frames = 200
        self.spoken: list[tuple[str, str]] = []
        self.app = web.Application()
        self.app.add_routes([
            web.get("/api/websocket", self.websocket),
            web.get("/api/states/{entity}", self.state),
            web.get("/api/camera_proxy_stream/{entity}", self.camera),
            web.post("/api/services/notify/{name}", self.notify),
            web.post("/api/tts_get_url", self.tts),
        ])

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        auth = await ws.receive_json()
        if auth["access_token"] != "good":
            await ws.send_json({"type": "auth_invalid", "message": "Invalid access token"})
            return ws
        await ws.send_json({"type": "auth_ok"})
        for _ in range(2):
            sub = await ws.receive_json()
            await ws.send_json({"id": sub["id"], "type": "result", "success": True})
        self.ws = ws
        self.subscribed.set()
        async for _ in ws:
            pass
        return ws

    async def power(self, watts):
        await self.ws.send_json({"id": 1, "type": "event",
                                 "event": {"variables": {"trigger": {"to_state": {"state": str(watts)}}}}})

    async def tap(self, action):
        await self.ws.send_json({"id": 2, "type": "event",
                                 "event": {"event_type": "mobile_app_notification_action", "data": {"action": action}}})

    async def state(self, request):
        return web.json_response({"state": "0.9"})

    async def camera(self, request):
        """Like Home Assistant's MJPEG stream: frames with parts split across chunks, until we hang up."""
        stream = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=ffmpeg"})
        await stream.prepare(request)
        self.stream_opens += 1
        for i in range(self.stream_frames):
            part = b"--ffmpeg\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8frame%d\xff\xd9\r\n" % i
            await stream.write(part[:30])
            await stream.write(part[30:])
            await asyncio.sleep(0.01)
        return stream

    async def notify(self, request):
        self.notifications.append((request.match_info["name"], await request.json()))
        return web.json_response([])

    async def tts(self, request):
        body = await request.json()
        self.spoken.append((body["engine_id"], body["message"]))
        return web.json_response({"url": "http://elsewhere:8123/api/tts_proxy/said.mp3", "path": "/api/tts_proxy/said.mp3"})


class FakeFaces:
    def __init__(self, answer: Match):
        self.answer = answer
        self.references = {}
        self.frames_seen = 0

    def identify(self, frames):
        self.frames_seen += len(frames)
        return self.answer


@pytest.fixture
async def fake_ha():
    ha = FakeHA()
    server = TestServer(ha.app)
    await server.start_server()
    yield ha, f"http://{server.host}:{server.port}"
    await server.close()


async def until(check, timeout=3.0):
    for _ in range(int(timeout / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition never became true")


async def start(fake_ha, match, **cfg):
    ha_fake, url = fake_ha
    config = Config(ha_url=url, ha_token="good", window_start="00:00", window_end="23:59",
                    snapshot_count=2, snapshot_interval_s=0,
                    notify_services=["notify.mobile_app_ece", "notify.mobile_app_chris"], **cfg)
    session = aiohttp.ClientSession()
    client = HomeAssistant(config, session)
    service = CoffeeService(config, db.Log(":memory:"), FakeFaces(match), client)
    task = asyncio.create_task(client.run(service.on_power_state, service.on_notification_action))
    await asyncio.wait_for(ha_fake.subscribed.wait(), 3)

    async def stop():
        task.cancel()
        await session.close()
    return ha_fake, service, stop


async def test_recognised_face_ticks_the_log(fake_ha):
    ha, service, stop = await start(fake_ha, Match("Chris", 0.61, {"Chris": 0.61}, 1))
    await ha.power(185)
    await until(lambda: service.log.totals() == {"Chris": 1})
    brew = service.log.recent()[0]
    assert brew.source == db.FACE and brew.confidence == 0.61
    assert service.faces.frames_seen == 2
    assert ha.notifications == []
    assert service.scoreboard()["turn"] == "Ece"
    await stop()


async def test_unknown_asks_both_phones_and_answer_ticks(fake_ha):
    ha, service, stop = await start(fake_ha, Match(None, faces=0))
    await ha.power(185)
    await until(lambda: len(ha.notifications) == 2)
    brew = service.log.pending()[0]
    service_names = [n for n, _ in ha.notifications]
    assert service_names == ["mobile_app_ece", "mobile_app_chris"]
    buttons = [a["title"] for a in ha.notifications[0][1]["data"]["actions"]]
    assert buttons == ["Ece", "Chris", "Not coffee"]

    await ha.tap(f"COFFEE_{brew.id}_0")
    await until(lambda: service.log.totals() == {"Ece": 1})
    assert service.log.get(brew.id).source == db.PHONE
    await until(lambda: len(ha.notifications) == 4)  # cleared on both phones
    assert ha.notifications[-1][1] == {"message": "clear_notification", "data": {"tag": f"coffee-{brew.id}"}}
    await stop()


async def test_not_coffee_deletes(fake_ha):
    ha, service, stop = await start(fake_ha, Match(None))
    await ha.power(185)
    await until(lambda: service.log.pending())
    brew_id = service.log.pending()[0].id
    await ha.tap(f"COFFEE_{brew_id}_X")
    await until(lambda: service.log.get(brew_id) is None)
    await stop()


async def test_regrind_in_same_round_is_one_tick(fake_ha):
    ha, service, stop = await start(fake_ha, Match("Ece", 0.7, {"Ece": 0.7}, 1))
    for _ in range(3):
        await ha.power(185)
        await ha.power(0.5)
    await until(lambda: service.log.totals() == {"Ece": 1})
    await asyncio.sleep(0.1)
    assert len(service.log.recent()) == 1
    await stop()


async def test_bad_token_does_not_crash(fake_ha, caplog):
    _, url = fake_ha
    config = Config(ha_url=url, ha_token="nope")
    async with aiohttp.ClientSession() as session:
        client = HomeAssistant(config, session)
        task = asyncio.create_task(client.run(lambda *a: None, lambda *a: None))
        await until(lambda: "refused the token" in caplog.text)
        assert not client.connected
        task.cancel()


async def test_frames_come_live_from_one_stream_connection(fake_ha):
    ha_fake, url = fake_ha
    config = Config(ha_url=url, ha_token="good")
    async with aiohttp.ClientSession() as session:
        client = HomeAssistant(config, session)
        frames = await client.frames(3, 0)
        assert frames == [b"\xff\xd8frame0\xff\xd9", b"\xff\xd8frame1\xff\xd9", b"\xff\xd8frame2\xff\xd9"]
        assert ha_fake.stream_opens == 1

        spaced = await client.frames(2, 0.05)  # frames arrive every 10 ms, so this skips some
        assert spaced[0] == b"\xff\xd8frame0\xff\xd9" and spaced[1] != b"\xff\xd8frame1\xff\xd9"

        ha_fake.stream_frames = 1
        assert len(await client.frames(3, 0)) == 1  # the stream ended early: use what we got

        ha_fake.stream_frames = 0
        with pytest.raises(ConnectionError):
            await client.frames(1, 0)


async def test_camera_failure_still_asks(fake_ha):
    ha, service, stop = await start(fake_ha, Match(None))
    ha.stream_frames = 0
    await ha.power(185)
    await until(lambda: len(ha.notifications) == 2)
    assert service.faces.frames_seen == 0
    await stop()


def test_scoreboard_turn_when():
    cfg = Config(window_start="06:30", window_end="08:00")
    service = CoffeeService(cfg, db.Log(":memory:"), None, None)
    tz = ZoneInfo(cfg.timezone)
    service.now = lambda: datetime(2026, 11, 3, 7, 0, tzinfo=tz)
    assert service.scoreboard()["turn_when"] == "today"
    service.log.add(datetime(2026, 11, 3, 6, 45, tzinfo=tz), "Ece", db.FACE)
    board = service.scoreboard()
    assert board["turn_when"] == "tomorrow" and board["turn"] == "Chris"


class FakeGo2rtc:
    def __init__(self, status=200):
        self.played: list[dict] = []
        self.status = status
        self.app = web.Application()
        self.app.add_routes([web.post("/api/streams", self.streams)])

    async def streams(self, request):
        self.played.append(dict(request.query))
        return web.Response(status=self.status)


async def start_announcing(fake_ha, match, go2rtc_status=200):
    from app.announce import Announcer

    go2rtc = FakeGo2rtc(go2rtc_status)
    server = TestServer(go2rtc.app)
    await server.start_server()
    ha, service, stop = await start(
        fake_ha, match, announce_go2rtc_url=f"http://{server.host}:{server.port}", spoken_names={"Ece": "Edge-ay"}
    )
    service.announcer = Announcer(service.cfg, service.ha.session, service.ha)

    async def stop_all():
        await stop()
        await server.close()
    return ha, service, go2rtc, stop_all


async def test_camera_tick_is_announced_once_the_grinder_stops(fake_ha):
    ha, service, go2rtc, stop = await start_announcing(fake_ha, Match("Ece", 0.6, {"Ece": 0.6}, 1))
    await ha.power(185)
    await until(lambda: service.log.totals() == {"Ece": 1})
    await asyncio.sleep(0.2)
    assert go2rtc.played == [] and ha.spoken == []  # still grinding: nobody would hear it
    await ha.power(120)  # still grinding
    await ha.power("unavailable")  # a dropped reading doesn't count as stopped
    await asyncio.sleep(0.2)
    assert go2rtc.played == []
    await ha.power(0.4)
    await until(lambda: go2rtc.played)
    assert ha.spoken == [("tts.google_translate_en_com", "Edge-ay")]  # said the way it's pronounced
    play = go2rtc.played[0]
    assert play["dst"] == "kitchen_camera"
    assert play["src"] == f"ffmpeg:{service.cfg.ha_url}/api/tts_proxy/said.mp3#audio=pcma#input=file"
    assert service.log.totals() == {"Ece": 1}
    await stop()


async def test_names_without_a_spelling_are_said_as_written(fake_ha):
    ha, service, go2rtc, stop = await start_announcing(fake_ha, Match("Chris", 0.6, {"Chris": 0.6}, 1))
    await ha.power(185)
    await ha.power(0.4)  # a short grind: stopped before the camera had decided, so said right after the tick
    await until(lambda: go2rtc.played)
    assert ha.spoken == [("tts.google_translate_en_com", "Chris")]
    await stop()


async def test_announced_anyway_if_the_grinder_never_seems_to_stop(fake_ha):
    ha, service, go2rtc, stop = await start_announcing(fake_ha, Match("Ece", 0.6, {"Ece": 0.6}, 1))
    service.announce_max_wait_s = 0.2
    await ha.power(185)
    await until(lambda: go2rtc.played)
    await stop()


async def test_no_announcement_when_the_camera_cannot_tell(fake_ha):
    ha, service, go2rtc, stop = await start_announcing(fake_ha, Match(None, faces=0))
    await ha.power(185)
    await until(lambda: len(ha.notifications) == 2)  # asked instead
    await asyncio.sleep(0.1)
    assert go2rtc.played == [] and ha.spoken == []
    await stop()


async def test_a_quiet_camera_still_gets_the_tick(fake_ha, caplog):
    ha, service, go2rtc, stop = await start_announcing(fake_ha, Match("Ece", 0.6, {"Ece": 0.6}, 1), go2rtc_status=500)
    await ha.power(185)
    await ha.power(0.4)
    await until(lambda: "Couldn't announce Ece" in caplog.text)
    assert service.log.totals() == {"Ece": 1}
    await stop()
