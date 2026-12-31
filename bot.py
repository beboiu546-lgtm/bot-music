import asyncio
import json
import os
import re
import traceback
from collections import deque

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

load_dotenv()
BOT_TOKEN = os.getenv("DISCORD_TOKEN")
COMMAND_PREFIX = "!"
EMBED_COLOR = 0x1DB954

# === CHỈ ĐỔI DÒNG NÀY ===
BOT_STATUS = "/bé bo"

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": False,
    # Playlists are only listed here; each track is loaded right before it plays
    "extract_flat": "in_playlist",
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "retries": 5,
    "fragment_retries": 5,
    "skip_unavailable_fragments": True,
}

FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 "
        "-reconnect_streamed 1 "
        "-reconnect_delay_max 5 "
        "-hide_banner "
        "-loglevel error"
    ),
    "options": "-vn -bufsize 512k",
}


ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)


SPOTIFY_LINK = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[\w-]+/)?(track|album|playlist)/([A-Za-z0-9]+)"
)

# Discord's own "Watch Together" activity
WATCH_TOGETHER_APP_ID = 880218394199220334
YOUTUBE_LINK = re.compile(r"https?://(?:(?:www\.|m\.|music\.)?youtube\.com|youtu\.be)/\S+")


async def spotify_tracks(kind, spotify_id):
    """Read song names from Spotify's public embed page (no API key needed).

    Spotify audio is DRM protected, so each song is played from YouTube.
    Spotify lists at most 100 songs of a playlist on this page.
    """
    page_url = f"https://open.spotify.com/embed/{kind}/{spotify_id}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get(page_url) as response:
            page = await response.text()
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    try:
        entity = json.loads(match[1])["props"]["pageProps"]["state"]["data"]["entity"]
    except (TypeError, KeyError, ValueError):
        raise ValueError("Khong doc duoc link Spotify (playlist rieng tu hoac link sai).")

    if kind == "track":
        songs = [(entity, ", ".join(a["name"] for a in entity.get("artists", [])))]
    else:
        songs = [(t, t.get("subtitle", "")) for t in entity.get("trackList", [])]

    tracks = []
    for song, artists in songs:
        title, artists = song["title"], artists.replace("\xa0", " ")
        track = Track({
            "title": f"{title} - {artists}",
            "webpage_url": "https://open.spotify.com/track/" + song["uri"].split(":")[-1],
            "duration": (song.get("duration") or 0) / 1000,
            "uploader": artists,
        })
        track.search = f"ytsearch1:{artists} {title}"
        tracks.append(track)
    if not tracks:
        raise ValueError("Playlist trong.")
    return tracks


class Track:
    """A queued song. The audio stream is only opened when it is its turn."""

    def __init__(self, data):
        self.title = data.get("title") or "Unknown"
        self.url = data.get("webpage_url") or data.get("url", "")
        self.duration = data.get("duration") or 0
        thumbnails = data.get("thumbnails") or [{}]
        self.thumbnail = data.get("thumbnail") or thumbnails[-1].get("url", "")
        self.uploader = data.get("uploader") or data.get("channel") or "Unknown"
        self.search = None  # YouTube search, for songs that come from Spotify

    @classmethod
    async def from_query(cls, query, *, loop):
        spotify = SPOTIFY_LINK.match(query)
        if spotify:
            return await spotify_tracks(*spotify.groups())
        data = await loop.run_in_executor(
            None, lambda: ytdl.extract_info(query, download=False)
        )
        if data is None:
            raise ValueError("Khong the lay thong tin bai hat.")
        if "entries" in data:
            tracks = [
                cls(e) for e in data["entries"]
                if e and e.get("title") not in ("[Private video]", "[Deleted video]")
            ]
            if not tracks:
                raise ValueError("Playlist trong.")
            return tracks
        return [cls(data)]

    async def open(self, *, loop, volume):
        # Stream links expire, so fetch a fresh one every time the track plays
        def extract():
            url = self.url
            if self.search:
                url = ytdl.extract_info(self.search, download=False)["entries"][0]["url"]
            return ytdl.extract_info(url, download=False)

        data = await loop.run_in_executor(None, extract)
        return discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(data["url"], **FFMPEG_OPTIONS), volume
        )

    @staticmethod
    def fmt_dur(sec):
        if not sec:
            return "Live"
        m, s = divmod(int(sec), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class MusicPlayer:
    def __init__(self, guild_id):
        self.guild_id = guild_id
        self.queue = deque()
        self.current = None
        self.loop = False
        self.loop_queue = False
        self.volume = 0.5
        self.lock = asyncio.Lock()

    def add(self, tracks):
        self.queue.extend(tracks)

    def next(self):
        if self.loop and self.current:
            return self.current
        if self.loop_queue and self.current:
            self.queue.append(self.current)
        if self.queue:
            self.current = self.queue.popleft()
            return self.current
        self.current = None
        return None

    def clear(self):
        self.queue.clear()
        self.current = None


class MusicCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.players = {}

    def get_player(self, guild_id):
        if guild_id not in self.players:
            self.players[guild_id] = MusicPlayer(guild_id)
        return self.players[guild_id]

    async def play_next(self, guild):
        """Start the next track unless one is already playing. Skips broken tracks."""
        player = self.get_player(guild.id)
        async with player.lock:
            while True:
                vc = guild.voice_client
                if not vc or not vc.is_connected() or vc.is_playing() or vc.is_paused():
                    return None
                track = player.next()
                if not track:
                    return None
                try:
                    source = await track.open(loop=self.bot.loop, volume=player.volume)
                except Exception as e:
                    print(f"[ERROR] Skipping {track.url}: {e}")
                    player.current = None
                    continue
                # /stop or /leave may have run while the track was loading
                if player.current is not track or not vc.is_connected():
                    source.cleanup()
                    return None
                vc.play(source, after=lambda e: self._after(guild, e))
                return track

    def _after(self, guild, error=None):
        # Called from the audio thread, so hand over to the event loop
        if error:
            print(f"[ERROR] {error}")
        asyncio.run_coroutine_threadsafe(self.play_next(guild), self.bot.loop)

    @app_commands.command(name="play", description="Phat nhac tu link YouTube/Spotify hoac ten bai")
    @app_commands.describe(query="Link YouTube, link Spotify hoac ten bai hat")
    async def play(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(thinking=True)

        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.followup.send(
                embed=discord.Embed(description="Ban can vao kenh thoai truoc!", color=0xFF4444)
            )

        vc_channel = interaction.user.voice.channel
        guild = interaction.guild
        vc = guild.voice_client

        try:
            if vc is None:
                vc = await vc_channel.connect(timeout=15, reconnect=True)
            elif vc.channel != vc_channel:
                await vc.move_to(vc_channel)
        except Exception as e:
            return await interaction.followup.send(
                embed=discord.Embed(description=f"Loi ket noi: {e}", color=0xFF4444)
            )

        player = self.get_player(guild.id)

        if not re.match(r"https?://", query):
            query = f"ytsearch:{query}"

        try:
            tracks = await Track.from_query(query, loop=self.bot.loop)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)
            if "403" in msg:
                tip = "Loi 403: YouTube chan. Thu dung link khac hoac them cookies.txt."
            elif "Private" in msg:
                tip = "Video nay bi dat che do rieng tu."
            else:
                tip = f"Khong tai duoc: {msg[:200]}"
            return await interaction.followup.send(
                embed=discord.Embed(description=tip, color=0xFF4444)
            )
        except Exception as e:
            return await interaction.followup.send(
                embed=discord.Embed(description=f"Loi: {e}", color=0xFF4444)
            )

        player.add(tracks)

        source = await self.play_next(guild)
        if source:
            embed = discord.Embed(
                title="Now Playing",
                description=f"[{source.title}]({source.url})",
                color=EMBED_COLOR,
            )
            embed.add_field(name="Duration", value=Track.fmt_dur(source.duration))
            embed.add_field(name="Channel", value=source.uploader)
            if len(tracks) > 1:
                embed.add_field(name="Playlist", value=f"Added {len(tracks)} tracks", inline=False)
            if source.thumbnail:
                embed.set_thumbnail(url=source.thumbnail)
            embed.set_footer(text=f"Requested by {interaction.user.display_name}")
            return await interaction.followup.send(embed=embed)

        if not vc.is_playing() and not vc.is_paused() and not player.queue:
            return await interaction.followup.send(
                embed=discord.Embed(description="YouTube khong cho tai bai nay. Thu lai sau.", color=0xFF4444)
            )

        added = tracks[0]
        embed = discord.Embed(
            title="Added to Queue",
            description=f"[{added.title}]({added.url})",
            color=EMBED_COLOR,
        )
        embed.add_field(name="Duration", value=Track.fmt_dur(added.duration))
        embed.add_field(name="Position", value=f"#{len(player.queue)}")
        if len(tracks) > 1:
            embed.add_field(name="Playlist", value=f"Added {len(tracks)} tracks", inline=False)
        if added.thumbnail:
            embed.set_thumbnail(url=added.thumbnail)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="playstream", description="Xem YouTube/phim cùng nhau trong kênh thoại")
    @app_commands.describe(link="Link YouTube muốn xem (không bắt buộc)")
    async def playstream(self, interaction: discord.Interaction, link: str = None):
        async def fail(text):
            await interaction.response.send_message(
                embed=discord.Embed(description=text, color=0xFF4444), ephemeral=True
            )

        if not interaction.user.voice or not interaction.user.voice.channel:
            return await fail("Bạn cần vào kênh thoại trước!")
        link = link.strip() if link else None
        if link and not YOUTUBE_LINK.fullmatch(link):
            return await fail("Chỉ nhận link YouTube. Phim từ nguồn khác: dùng Chia sẻ màn hình của Discord.")

        channel = interaction.user.voice.channel
        try:
            invite = await channel.create_invite(
                max_age=86400,
                target_type=discord.InviteTarget.embedded_application,
                target_application_id=WATCH_TOGETHER_APP_ID,
            )
        except discord.Forbidden:
            return await fail("Bot thiếu quyền **Tạo lời mời** (Create Invite) ở kênh thoại này.")
        except discord.HTTPException as e:
            return await fail(f"Không mở được Watch Together: {e.text}")

        steps = [f"**1.** Bấm **Xem cùng nhau** để mở Watch Together trong {channel.mention}."]
        if link:
            steps.append(f"**2.** Dán link này vào ô tìm kiếm:\n```{link}```")
        else:
            steps.append("**2.** Tìm video hoặc dán link YouTube vào ô tìm kiếm.")

        # The bot's music would play over the video
        vc = interaction.guild.voice_client
        if vc and vc.channel == channel and vc.is_playing():
            vc.pause()
            steps.append("Đã tạm dừng nhạc. Dùng `/resume` để phát tiếp.")
        steps.append("Phim không có trên YouTube: dùng **Chia sẻ màn hình** của Discord.")

        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Xem cùng nhau", url=invite.url))
        await interaction.response.send_message(
            embed=discord.Embed(title="📺 Watch Together", description="\n".join(steps), color=EMBED_COLOR),
            view=view,
        )

    @app_commands.command(name="join", description="Bot tham gia kênh thoại của bạn")
    async def join(self, interaction: discord.Interaction):
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.response.send_message(
                embed=discord.Embed(description="Bạn cần vào kênh thoại trước!", color=0xFF4444), ephemeral=True
            )

        vc_channel = interaction.user.voice.channel
        guild = interaction.guild
        vc = guild.voice_client

        try:
            if vc is None:
                await vc_channel.connect(timeout=15, reconnect=True)
                await interaction.response.send_message(
                    embed=discord.Embed(description="✅ Bot đã tham gia kênh thoại!", color=EMBED_COLOR)
                )
            elif vc.channel != vc_channel:
                await vc.move_to(vc_channel)
                await interaction.response.send_message(
                    embed=discord.Embed(description="✅ Bot đã chuyển sang kênh của bạn!", color=EMBED_COLOR)
                )
            else:
                await interaction.response.send_message(
                    embed=discord.Embed(description="Bot đã ở trong kênh thoại của bạn rồi.", color=EMBED_COLOR), ephemeral=True
                )
        except Exception as e:
            await interaction.response.send_message(
                embed=discord.Embed(description=f"Lỗi khi join: {e}", color=0xFF4444), ephemeral=True
            )

    @app_commands.command(name="loop", description="Bật/tắt lặp lại bài hiện tại (treo)")
    async def loop(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        player.loop = not player.loop
        if player.loop:
            player.loop_queue = False
        status = "✅ Đã bật **TREO** bài hiện tại" if player.loop else "❌ Đã tắt treo bài"
        await interaction.response.send_message(
            embed=discord.Embed(description=status, color=EMBED_COLOR)
        )

    @app_commands.command(name="loopqueue", description="Bật/tắt lặp lại toàn bộ hàng chờ")
    async def loopqueue(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        player.loop_queue = not player.loop_queue
        if player.loop_queue:
            player.loop = False
        status = "✅ Đã bật **TREO HÀNG CHỜ**" if player.loop_queue else "❌ Đã tắt treo hàng chờ"
        await interaction.response.send_message(
            embed=discord.Embed(description=status, color=EMBED_COLOR)
        )

    @app_commands.command(name="skip", description="Bỏ qua bài hiện tại")
    async def skip(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if not vc or not vc.is_playing():
            return await interaction.response.send_message(
                embed=discord.Embed(description="Khong co bai nao dang phat.", color=0xFF4444), ephemeral=True
            )
        player = self.get_player(interaction.guild.id)
        if player.loop:
            player.current = None  # skip past the looped track
        vc.stop()
        await interaction.response.send_message(
            embed=discord.Embed(description="Skipped!", color=EMBED_COLOR)
        )

    @app_commands.command(name="stop", description="Dung nhac va roi kenh")
    async def stop(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        player.clear()
        vc = interaction.guild.voice_client
        if vc:
            vc.stop()
            await vc.disconnect()
        await interaction.response.send_message(
            embed=discord.Embed(description="Stopped and left voice channel.", color=EMBED_COLOR)
        )

    @app_commands.command(name="pause", description="Tam dung nhac")
    async def pause(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if vc and vc.is_playing():
            vc.pause()
            await interaction.response.send_message(
                embed=discord.Embed(description="Paused.", color=EMBED_COLOR)
            )
        else:
            await interaction.response.send_message(
                embed=discord.Embed(description="Khong co gi dang phat.", color=0xFF4444), ephemeral=True
            )

    @app_commands.command(name="resume", description="Tiep tuc phat nhac")
    async def resume(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if vc and vc.is_paused():
            vc.resume()
            await interaction.response.send_message(
                embed=discord.Embed(description="Resumed!", color=EMBED_COLOR)
            )
        else:
            await interaction.response.send_message(
                embed=discord.Embed(description="Bot khong dang tam dung.", color=0xFF4444), ephemeral=True
            )

    @app_commands.command(name="queue", description="Xem hang cho")
    async def queue_cmd(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        embed = discord.Embed(title="Queue", color=EMBED_COLOR)
        if player.current:
            loop_status = ""
            if player.loop:
                loop_status = " | 🔁 Treo bài"
            elif player.loop_queue:
                loop_status = " | 🔁 Treo hàng chờ"
            embed.add_field(
                name="Now Playing",
                value=f"[{player.current.title}]({player.current.url}) `{Track.fmt_dur(player.current.duration)}`{loop_status}",
                inline=False,
            )
        if player.queue:
            lines = []
            for i, s in enumerate(list(player.queue)[:15], 1):
                line = f"`{i}.` [{s.title[:60]}]({s.url}) `{Track.fmt_dur(s.duration)}`"
                if len("\n".join(lines + [line])) > 980:
                    break
                lines.append(line)
            if len(player.queue) > len(lines):
                lines.append(f"...and {len(player.queue) - len(lines)} more")
            embed.add_field(name="Up Next", value="\n".join(lines), inline=False)
        if not player.current and not player.queue:
            embed.description = "Queue is empty."
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="volume", description="Dieu chinh am luong (0-200)")
    @app_commands.describe(level="Am luong tu 0 den 200")
    async def volume(self, interaction: discord.Interaction, level: int):
        if not (0 <= level <= 200):
            return await interaction.response.send_message(
                embed=discord.Embed(description="Am luong phai tu 0 den 200.", color=0xFF4444), ephemeral=True
            )
        player = self.get_player(interaction.guild.id)
        player.volume = level / 100
        vc = interaction.guild.voice_client
        if vc and vc.source:
            vc.source.volume = player.volume
        await interaction.response.send_message(
            embed=discord.Embed(description=f"Volume set to {level}%", color=EMBED_COLOR)
        )

    @app_commands.command(name="nowplaying", description="Xem bai dang phat")
    async def nowplaying(self, interaction: discord.Interaction):
        player = self.get_player(interaction.guild.id)
        if not player.current:
            return await interaction.response.send_message(
                embed=discord.Embed(description="Khong co bai nao dang phat.", color=0xFF4444), ephemeral=True
            )
        s = player.current
        embed = discord.Embed(title="Now Playing", description=f"[{s.title}]({s.url})", color=EMBED_COLOR)
        embed.add_field(name="Duration", value=Track.fmt_dur(s.duration))
        embed.add_field(name="Channel", value=s.uploader)
        
        loop_status = ""
        if player.loop:
            loop_status = "🔁 **Treo bài hiện tại**"
        elif player.loop_queue:
            loop_status = "🔁 **Treo toàn bộ hàng chờ**"
        if loop_status:
            embed.add_field(name="Loop", value=loop_status, inline=False)
            
        if s.thumbnail:
            embed.set_thumbnail(url=s.thumbnail)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="leave", description="Bot roi kenh thoai")
    async def leave(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if vc:
            self.get_player(interaction.guild.id).clear()
            await vc.disconnect()
        await interaction.response.send_message(
            embed=discord.Embed(description="Left voice channel.", color=EMBED_COLOR)
        )


intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix=COMMAND_PREFIX, intents=intents)


@bot.event
async def on_ready():
    print(f"[OK] Bot online: {bot.user}")
    try:
        await bot.add_cog(MusicCog(bot))
        synced = await bot.tree.sync()
        print(f"[OK] Synced {len(synced)} commands.")
    except Exception as e:
        print(f"[ERROR] Sync failed: {e}")
        traceback.print_exc()

    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.listening, name=BOT_STATUS)
    )


if __name__ == "__main__":
    if not BOT_TOKEN:
        print("[ERROR] Dien DISCORD_TOKEN vao file .env truoc!")
        exit(1)
    bot.run(BOT_TOKEN)