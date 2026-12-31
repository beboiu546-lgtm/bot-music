"""Watch-together web page served by the bot: everyone in a room sees the same moment."""

import asyncio
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from aiohttp import WSMsgType, web

PAGE = Path(__file__).with_name("watch.html")
HOME = Path(__file__).with_name("home.html")
MAX_ROOMS = 200
YOUTUBE_ID = re.compile(r"[\w-]{11}")
VIDEO_FILES = (".mp4", ".webm", ".m3u8")

rooms = {}


def parse_video(link):
    """Return what the page needs to play a link, or None if it can't be played."""
    link = link.strip()
    if len(link) > 2000:
        return None
    try:
        url = urlparse(link)
        host = (url.hostname or "").lower()
    except ValueError:
        return None
    if url.scheme not in ("http", "https"):
        return None
    host = re.sub(r"^(www|m|music)\.", "", host)
    if host in ("youtube.com", "youtu.be"):
        parts = url.path.strip("/").split("/")
        if host == "youtu.be":
            video_id = parts[0]
        elif parts[0] in ("shorts", "live", "embed") and len(parts) > 1:
            video_id = parts[1]
        else:
            video_id = parse_qs(url.query).get("v", [""])[0]
        return {"kind": "youtube", "src": video_id} if YOUTUBE_ID.fullmatch(video_id) else None
    # The page is HTTPS, so browsers refuse plain HTTP video files
    if url.scheme == "https" and url.path.lower().endswith(VIDEO_FILES):
        return {"kind": "file", "src": link}
    return None


class Room:
    def __init__(self, video=None):
        self.clients = set()
        self.load(video)

    def load(self, video):
        self.video = video
        self.playing = False
        self.position = 0.0
        self.updated = time.monotonic()

    def set(self, playing, position):
        self.playing = playing
        self.position = position
        self.updated = time.monotonic()

    def state(self):
        position = self.position
        if self.playing:
            position += time.monotonic() - self.updated
        return {
            "video": self.video,
            "playing": self.playing,
            "time": position,
            "viewers": len(self.clients),
        }

    async def broadcast(self):
        state = self.state()
        await asyncio.gather(
            *(client.send_json(state) for client in list(self.clients)),
            return_exceptions=True,
        )


def create_room(video=None):
    if len(rooms) >= MAX_ROOMS:
        # Drop the oldest empty room, or the oldest one if all are in use
        empty = next((k for k, r in rooms.items() if not r.clients), next(iter(rooms)))
        del rooms[empty]
    room_id = secrets.token_urlsafe(9)
    rooms[room_id] = Room(video)
    return room_id


def public_url():
    url = os.getenv("PUBLIC_URL")
    if not url and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
        url = "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN")
    return url.rstrip("/") if url else None


async def page(request):
    if request.match_info["room"] not in rooms:
        return web.Response(status=404, text="Phòng đã hết hạn. Mở trang chủ hoặc gõ /playstream để tạo phòng mới.")
    return web.FileResponse(PAGE)


async def socket(request):
    room = rooms.get(request.match_info["room"])
    if not room:
        raise web.HTTPNotFound()
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=4096)
    await ws.prepare(request)
    room.clients.add(ws)
    try:
        await room.broadcast()
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(message.data)
                if data["type"] == "load":
                    video = parse_video(data["link"])
                    if not video:
                        await ws.send_json({"error": "Link không phát được. Dùng link YouTube hoặc link .mp4/.webm/.m3u8 (https)."})
                        continue
                    room.load(video)
                elif data["type"] in ("play", "pause", "seek"):
                    position = float(data["time"])
                    if not 0 <= position < 1e6:
                        continue
                    playing = room.playing if data["type"] == "seek" else data["type"] == "play"
                    room.set(playing, position)
                elif data["type"] != "sync":
                    continue
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if data["type"] == "sync":
                await ws.send_json(room.state())
            else:
                await room.broadcast()
    finally:
        room.clients.discard(ws)
        await room.broadcast()
    return ws


async def home(request):
    return web.FileResponse(HOME)


async def open_room(request):
    link = (await request.post()).get("link")
    video = parse_video(link) if isinstance(link, str) else None
    if not video:
        error = '<p id="error">Link không phát được. Dùng link YouTube hoặc link .mp4/.webm/.m3u8 (https).</p>'
        page = HOME.read_text(encoding="utf-8").replace("<!--error-->", error)
        return web.Response(status=400, text=page, content_type="text/html")
    raise web.HTTPSeeOther(f"/w/{create_room(video)}")


async def start_server():
    app = web.Application(client_max_size=4096)
    app.add_routes([
        web.get("/", home),
        web.post("/", open_room),
        web.get("/w/{room}", page),
        web.get("/ws/{room}", socket),
    ])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f"[OK] Watch page on port {port}")
