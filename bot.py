import os
import glob
import asyncio
import logging
import sys
import io
import aiohttp
import re
import urllib.parse
from PIL import Image
from pyrogram import Client, filters
from pyrogram.types import Message
from dotenv import load_dotenv
from aiohttp import web
from pyrogram import idle

load_dotenv()

# --- CONFIGURATION ---
def get_env_list(var_name, default=[]):
    val = os.getenv(var_name)
    if val:
        return [int(x.strip()) for x in val.split(",") if x.strip().lstrip("-").isdigit()]
    return default

def get_env_int(var_name, default=None):
    val = os.getenv(var_name)
    if val and val.strip().lstrip("-").isdigit():
        return int(val)
    return default

API_ID = get_env_int("API_ID")
API_HASH = os.getenv("API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")
PORT = get_env_int("PORT", 8000)

ADMIN_IDS = get_env_list("ADMIN_IDS")
MAIN_CHANNEL = get_env_int("MAIN_CHANNEL")
DB_CHANNEL = get_env_int("DB_CHANNEL")
STICKER_ID = "CAACAgUAAxkBAAEQJ6hpV0JDpDDOI68yH7lV879XbIWiFwACGAADQ3PJEs4sW1y9vZX3OAQ"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

app = Client("anime_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)


async def is_admin(message: Message):
    if not ADMIN_IDS:
        return True
    if message.from_user.id not in ADMIN_IDS:
        return False
    return True


def _build_caption(title, genres, status):
    hashtag = "".join(x for x in title if x.isalnum())
    return f"**{title}**\n\n\u279c **Genres:** {genres}\n\u279c **Status:** {status}\n\n#{hashtag}"


async def _mirror_to_db(sent_message):
    """Copy a sent message to DB_CHANNEL as a clean mirror."""
    if not DB_CHANNEL or not sent_message:
        return
    try:
        if MAIN_CHANNEL == DB_CHANNEL:
            return
        await app.copy_message(
            chat_id=DB_CHANNEL,
            from_chat_id=MAIN_CHANNEL,
            message_id=sent_message.id,
        )
    except Exception as e:
        logger.warning(f"DB_CHANNEL mirror failed for msg {getattr(sent_message, 'id', '?')}: {e}")


def _best_title_score(query: str, candidate_titles: list[str]) -> float:
    """Return the highest title similarity score across all title variants."""
    import re as _re

    def _norm(s: str) -> str:
        return _re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()

    def _score(q: str, c: str) -> float:
        qn = _norm(q)
        cn = _norm(c)
        if not qn or not cn:
            return 0.0
        qt = set(qn.split())
        ct = set(cn.split())
        if not qt:
            return 0.0
        overlap = len(qt & ct) / len(qt)
        score = overlap
        if qn == cn:
            score += 1.0
        elif cn.startswith(qn):
            score += 0.5
        score -= 0.05 * max(0, len(ct - qt) - 2)
        return score

    best = 0.0
    for t in candidate_titles:
        if t:
            best = max(best, _score(query, t))
    return best


async def _get_from_jikan(session: aiohttp.ClientSession, anime_name: str):
    """Jikan (MAL). Returns (caption, image_url, score, mal_id, trailer_url)."""
    try:
        url = f"https://api.jikan.moe/v4/anime?q={anime_name}&limit=8"
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                data = await resp.json()
                results = data.get("data") or []
                if not results:
                    return None, None, 0.0, None, None

                def _ct(a):
                    titles = [a.get("title_english"), a.get("title"), a.get("title_japanese")]
                    titles += [s.get("title", "") for s in (a.get("titles") or [])]
                    titles += a.get("title_synonyms") or []
                    return [t for t in titles if t]

                scored = sorted(
                    results,
                    key=lambda a: _best_title_score(anime_name, _ct(a)),
                    reverse=True,
                )
                best = scored[0]
                score = _best_title_score(anime_name, _ct(best))
                title = best.get("title_english") or best.get("title")
                genres = ", ".join([g["name"] for g in best.get("genres", [])])
                status = best.get("status", "Unknown")
                image_url = best["images"]["jpg"]["large_image_url"]
                mal_id = best.get("mal_id")
                trailer_url = (best.get("trailer") or {}).get("url")
                logger.info(
                    "Jikan best match: '%s' (score=%.2f) for '%s'", title, score, anime_name
                )
                if title and image_url:
                    return _build_caption(title, genres, status), image_url, score, mal_id, trailer_url
    except Exception as e:
        logger.warning(f"Jikan failed: {e}")
    return None, None, 0.0, None, None


async def _get_from_anilist(session: aiohttp.ClientSession, anime_name: str):
    """AniList (GraphQL). Returns (caption, image_url, score, anilist_id)."""
    try:
        query = """
        query ($search: String) {
          Page(perPage: 5) {
            media(search: $search, type: ANIME) {
              id
              title { english romaji native }
              genres
              status
              coverImage { extraLarge }
            }
          }
        }
        """
        async with session.post(
            "https://graphql.anilist.co",
            json={"query": query, "variables": {"search": anime_name}},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                results = (
                    ((data.get("data") or {}).get("Page") or {}).get("media") or []
                )
                if not results:
                    return None, None, 0.0, None

                def _al_titles(m):
                    t = m.get("title") or {}
                    return [v for v in [t.get("english"), t.get("romaji"), t.get("native")] if v]

                scored = sorted(
                    results,
                    key=lambda m: _best_title_score(anime_name, _al_titles(m)),
                    reverse=True,
                )
                best = scored[0]
                titles = _al_titles(best)
                score = _best_title_score(anime_name, titles)
                title = (best.get("title") or {}).get("english") or (best.get("title") or {}).get("romaji")
                genres = ", ".join(best.get("genres") or [])
                status = (best.get("status") or "Unknown").replace("_", " ").title()
                image_url = (best.get("coverImage") or {}).get("extraLarge")
                anilist_id = best.get("id")
                logger.info(
                    "AniList best match: '%s' (score=%.2f) for '%s'",
                    titles[0] if titles else "?",
                    score,
                    anime_name,
                )
                if title and image_url:
                    return _build_caption(title, genres, status), image_url, score, anilist_id
    except Exception as e:
        logger.warning(f"AniList failed: {e}")
    return None, None, 0.0, None


async def _get_from_kitsu(session: aiohttp.ClientSession, anime_name: str):
    """Kitsu API. Returns (caption, image_url, score)."""
    try:
        encoded = urllib.parse.quote(anime_name)
        url = f"https://kitsu.io/api/edge/anime?filter[text]={encoded}&page[limit]=5"
        async with session.get(
            url,
            headers={"Accept": "application/vnd.api+json"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                items = data.get("data") or []
                if not items:
                    return None, None, 0.0

                def _kt(item):
                    attrs = item.get("attributes") or {}
                    t = attrs.get("titles") or {}
                    return [
                        v
                        for v in [
                            t.get("en"), t.get("en_jp"), t.get("ja_jp"),
                            attrs.get("canonicalTitle"),
                        ]
                        if v
                    ]

                scored = sorted(
                    items,
                    key=lambda i: _best_title_score(anime_name, _kt(i)),
                    reverse=True,
                )
                best = scored[0]
                attrs = best.get("attributes") or {}
                titles = _kt(best)
                score = _best_title_score(anime_name, titles)
                t = attrs.get("titles") or {}
                title = t.get("en") or t.get("en_jp") or attrs.get("canonicalTitle")
                status = (attrs.get("status") or "Unknown").replace("_", " ").title()
                image_url = (attrs.get("posterImage") or {}).get("large")
                logger.info(
                    "Kitsu best match: '%s' (score=%.2f) for '%s'",
                    titles[0] if titles else "?",
                    score,
                    anime_name,
                )
                if title and image_url:
                    return _build_caption(title, "", status), image_url, score
    except Exception as e:
        logger.warning(f"Kitsu failed: {e}")
    return None, None, 0.0


_MAX_PHOTO_SIDE = 2560
_MAX_PHOTO_SUM = 9500


def _resize_for_telegram(raw: bytes) -> io.BytesIO:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = img.size
    scale = 1.0
    if w > _MAX_PHOTO_SIDE or h > _MAX_PHOTO_SIDE:
        scale = min(_MAX_PHOTO_SIDE / w, _MAX_PHOTO_SIDE / h)
    if (w * scale) + (h * scale) > _MAX_PHOTO_SUM:
        scale = min(scale, _MAX_PHOTO_SUM / (w + h))
    if scale < 1.0:
        new_w = max(1, int(w * scale))
        new_h = max(1, int(h * scale))
        img = img.resize((new_w, new_h), Image.LANCZOS)
        logger.info(f"Resized image {w}x{h} to {new_w}x{new_h} for Telegram")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    buf.seek(0)
    return buf


async def _download_image_bytes(session: aiohttp.ClientSession, url: str) -> io.BytesIO | None:
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        }
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 200:
                return _resize_for_telegram(await resp.read())
    except Exception as e:
        logger.warning(f"Image download/resize failed ({url}): {e}")
    return None


async def _get_wallhaven_image(session: aiohttp.ClientSession, anime_name: str) -> str | None:
    _GENERIC_TAG_BLOCKLIST = {
        "waifu", "waifus", "anime girls", "anime girl",
        "compilation", "collage", "wallpaper", "wallpapers", "mix",
    }

    def _looks_generic(wp: dict) -> bool:
        path = (wp.get("url") or wp.get("path") or "").lower()
        return any(t in path for t in _GENERIC_TAG_BLOCKLIST)

    base_params = {"q": anime_name, "categories": "010", "purity": "100", "page": "1"}

    async def _try(extra: dict, label: str) -> str | None:
        try:
            async with session.get(
                "https://wallhaven.cc/api/v1/search",
                params={**base_params, **extra},
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
                results = data.get("data") or []
                if not results:
                    return None
                for wp in results[:10]:
                    if not _looks_generic(wp):
                        url = wp.get("path")
                        if url:
                            return url
                return results[0].get("path")
        except Exception as e:
            logger.warning(f"Wallhaven {label} failed: {e}")
        return None

    for extra, label in [
        ({"ratios": "16x9", "sorting": "relevance", "order": "desc"}, "relevance/16x9"),
        ({"ratios": "landscape", "sorting": "relevance", "order": "desc"}, "relevance/landscape"),
        ({"sorting": "relevance", "order": "desc"}, "relevance/any-ratio"),
        ({"sorting": "favorites", "order": "desc"}, "favorites/any-ratio"),
    ]:
        img = await _try(extra, label)
        if img:
            return img

    logger.info(f"Wallhaven: no image found for '{anime_name}'")
    return None


def _image_search_name(anime_name: str) -> str:
    cleaned = re.sub(
        r"\s+(season|cour|part|arc|s)\s*\d+.*$",
        "",
        anime_name,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or anime_name


async def get_anime_info(anime_name: str):
    """
    Query Jikan, AniList, and Kitsu in parallel. Pick the best match.
    Returns (caption, image_url, mal_id, trailer_url, anilist_id).
    """
    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(
            _get_from_jikan(session, anime_name),
            _get_from_anilist(session, anime_name),
            _get_from_kitsu(session, anime_name),
            return_exceptions=True,
        )

    best_caption = None
    best_image = None
    best_score = -1.0
    best_source = None
    mal_id = None
    trailer_url = None
    anilist_id = None

    for name, result in zip(["Jikan", "AniList", "Kitsu"], results):
        if isinstance(result, Exception):
            logger.warning(f"{name} raised exception: {result}")
            continue

        if name == "Jikan":
            caption, image_url, score, mid, turl = result
            if mid:
                mal_id = mid
            if turl:
                trailer_url = turl
        elif name == "AniList":
            caption, image_url, score, alid = result
            if alid:
                anilist_id = alid
        else:
            caption, image_url, score = result

        if caption and image_url and score > best_score:
            best_caption = caption
            best_image = image_url
            best_score = score
            best_source = name

    if not best_caption:
        logger.error(f"All info sources failed for '{anime_name}'")
        return None, None, None, None, None

    logger.info(
        "Selected '%s' as best source (score=%.2f) for '%s'",
        best_source,
        best_score,
        anime_name,
    )
    return best_caption, best_image, mal_id, trailer_url, anilist_id


def _extract_yt_id(url: str) -> str | None:
    """Extract YouTube video ID from various URL formats."""
    if not url:
        return None
    m = re.search(r"(?:v=|youtu\.be/|embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def get_anime_links(mal_id, trailer_url, anilist_id) -> str:
    """
    Build a links block to append to the caption.
    Returns MAL page, AniList page, and YouTube trailer (if available).
    These replace the old AnimeKAI stream links.
    """
    parts = []
    if mal_id:
        parts.append(f"[MyAnimeList](https://myanimelist.net/anime/{mal_id})")
    if anilist_id:
        parts.append(f"[AniList](https://anilist.co/anime/{anilist_id})")
    if trailer_url:
        yt_id = _extract_yt_id(trailer_url)
        link = f"https://youtu.be/{yt_id}" if yt_id else trailer_url
        parts.append(f"[Trailer]({link})")
    if not parts:
        return ""
    return "\U0001f517 **Links:** " + " | ".join(parts)


def _normalize_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _title_score(query: str, candidate: str) -> float:
    q = _normalize_title(query)
    c = _normalize_title(candidate)
    if not q or not c:
        return 0.0
    q_tokens = set(q.split())
    c_tokens = set(c.split())
    if not q_tokens:
        return 0.0
    overlap = len(q_tokens & c_tokens) / len(q_tokens)
    score = overlap
    if q == c:
        score += 1.0
    elif c.startswith(q):
        score += 0.5
    spinoff_markers = (
        "arc", "movie", "ova", "ona", "special", "specials",
        "recap", "side story", "the movie",
    )
    extra_tokens = c_tokens - q_tokens
    for marker in spinoff_markers:
        if marker in c and marker not in q:
            score -= 0.4
            break
    score -= 0.05 * max(0, len(extra_tokens) - 2)
    return score


async def _get_pahe_first_ep(anime_name: str) -> int | None:
    """
    Query AnimePahe API and return the first (lowest) episode number for the
    best-matching anime. AnimePahe uses global episode numbering across seasons
    (e.g. MHA Season 2 episode 1 = episode 14 on Pahe). This offset must be
    applied before calling animepahe-dl.sh.

    Tries multiple known domains in order in case one is down.
    Returns the first episode number (int), or None on failure.
    """
    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
    headers = {"User-Agent": UA, "cookie": "__ddg2_=replitbot"}

    for host in ("https://animepahe.pw", "https://animepahe.ru", "https://animepahe.com"):
        try:
            async with aiohttp.ClientSession(headers=headers) as s:
                q = anime_name.replace(" ", "%20")
                async with s.get(
                    f"{host}/api?m=search&q={q}",
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    if r.status != 200:
                        logger.warning(
                            "AnimePahe search HTTP %s on %s for '%s'", r.status, host, anime_name
                        )
                        continue
                    data = await r.json(content_type=None)

                results = data.get("data") or []
                if not results:
                    logger.info("AnimePahe: no results for '%s' on %s", anime_name, host)
                    continue

                scored = sorted(
                    results,
                    key=lambda x: _title_score(anime_name, x.get("title", "")),
                    reverse=True,
                )
                best = scored[0]
                slug = best.get("session") or best.get("slug")
                if not slug:
                    continue
                logger.info(
                    "AnimePahe: matched '%s' (slug=%s) on %s",
                    best.get("title"), slug, host,
                )

                async with s.get(
                    f"{host}/api?m=release&id={slug}&sort=episode_asc&page=1",
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r2:
                    if r2.status != 200:
                        continue
                    ep_data = await r2.json(content_type=None)

                episodes = ep_data.get("data") or []
                if not episodes:
                    continue

                first_ep_num = int(float(episodes[0].get("episode", 1)))
                logger.info(
                    "AnimePahe: '%s' first episode is %d (host=%s)",
                    best.get("title"), first_ep_num, host,
                )
                return first_ep_num

        except Exception as exc:
            logger.warning("AnimePahe offset lookup failed on %s: %s", host, exc)
            continue

    return None


async def web_server():
    async def handle(request):
        return web.Response(text="Bot is running!")

    server = web.Application()
    server.router.add_get("/", handle)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Web server started on port {PORT}")


async def check_channels():
    logger.info("Checking Channel Access...")

    try:
        chat = await app.get_chat(MAIN_CHANNEL)
        logger.info(f"MAIN CHANNEL Access: OK ({chat.title})")
    except Exception as e:
        logger.warning(f"Cannot access MAIN CHANNEL yet. (Error: {e})")

    try:
        chat = await app.get_chat("REIGEN_100")
        logger.info(f"Username Fetch Success! ID = {chat.id}")
    except Exception as e:
        logger.warning(f"Username fetch failed: {e}")

    if not DB_CHANNEL:
        logger.warning("DB_CHANNEL is not set in env.")
    else:
        try:
            chat = await app.get_chat(DB_CHANNEL)
            logger.info(f"DB CHANNEL Access: OK ({chat.title})")
        except Exception as e:
            logger.warning(f"Cannot access DB CHANNEL yet. (Error: {e})")


@app.on_message(filters.command("start"))
async def start(client, message):
    if not await is_admin(message):
        return
    await message.reply_text("Bot Online.")


@app.on_message(filters.command("anime"))
async def anime_download(client, message: Message):
    if not await is_admin(message):
        return
    if not MAIN_CHANNEL or not DB_CHANNEL:
        await message.reply_text("Critical: Channels not configured.")
        return

    command_text = message.text.split(" ", 1)
    if len(command_text) < 2:
        return

    args = command_text[1]
    if "-e" not in args or "-r" not in args:
        return

    parts = args.split("-e")
    anime_name = parts[0].strip()
    rest = parts[1].split("-r")
    episode = rest[0].strip()
    resolution_arg = rest[1].strip()

    resolutions = (
        ["360", "720", "1080"] if resolution_arg.lower() == "all" else [resolution_arg]
    )
    status_msg = await message.reply_text(f"Processing **{anime_name}**...")

    caption, image_url, mal_id, trailer_url, anilist_id = await get_anime_info(anime_name)
    if caption and image_url:
        links_block = get_anime_links(mal_id, trailer_url, anilist_id)
        if links_block:
            caption = f"{caption}\n\n{links_block}"

        try:
            async with aiohttp.ClientSession() as dl_session:
                img_bytes = await _download_image_bytes(dl_session, image_url)
            if img_bytes:
                sent = await app.send_photo(MAIN_CHANNEL, photo=img_bytes, caption=caption)
            else:
                sent = await app.send_photo(MAIN_CHANNEL, photo=image_url, caption=caption)
            await _mirror_to_db(sent)
            await status_msg.edit_text(f"Info posted. Starting downloads for Ep **{episode}**...")
        except Exception as e:
            logger.error(f"Post failed: {e}")
            await status_msg.edit_text(f"Info found but post failed: {e}")
    else:
        await status_msg.edit_text("Info not found, starting downloads...")

    pahe_episode = int(episode)
    logger.info("Using episode number as-is: %d", pahe_episode)

    success_count = 0
    skipped_count = 0

    for res in resolutions:
        cmd = f"python3 animepahe-dl.py -a '{anime_name}' -e {pahe_episode} -r {res} -t 1"
        logger.info(f"Executing: {cmd}")

        process = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        script_output_lines: list[str] = []
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            decoded = line.decode(errors="replace").rstrip()
            if decoded:
                logger.info("pahe[%s]: %s", res, decoded)
                script_output_lines.append(decoded)
        await process.wait()

        if process.returncode == 2:
            await message.reply_text(f"Skipped {res}p: File too large (>350MB).")
            skipped_count += 1
            continue

        if process.returncode != 0:
            # Show the last few lines of script output in Telegram so the user
            # can see exactly what failed without digging through server logs.
            tail = "\n".join(script_output_lines[-8:]) if script_output_lines else "(no output)"
            await message.reply_text(
                f"AnimePahe failed for **{res}p** (pahe ep {pahe_episode}).\n\n"
                f"`{tail}`"
            )
            continue

        files = glob.glob("**/*.mp4", recursive=True) + glob.glob("**/*.mkv", recursive=True)
        files = [f for f in files if not f.startswith("Ep_")]
        if not files:
            await message.reply_text(
                f"AnimePahe succeeded but no file found for **{res}p**."
            )
            continue

        latest_file = max(files, key=os.path.getctime)
        safe_name = anime_name.replace(" ", "_").replace(":", "").replace("/", "")
        ext = os.path.splitext(latest_file)[1] or ".mp4"
        final_filename = f"Ep_{episode}_{safe_name}_{res}p{ext}"
        os.rename(latest_file, final_filename)

        upload_ok = False
        for attempt in range(1, 4):
            try:
                await status_msg.edit_text(
                    f"Uploading **{res}p**... (attempt {attempt}/3)"
                )
                sent_doc = await app.send_document(
                    MAIN_CHANNEL,
                    document=final_filename,
                    caption=final_filename,
                    force_document=True,
                )
                await _mirror_to_db(sent_doc)
                if "1080" in res:
                    sent_sticker = await app.send_sticker(MAIN_CHANNEL, STICKER_ID)
                    await _mirror_to_db(sent_sticker)
                success_count += 1
                upload_ok = True
                break
            except Exception as e:
                logger.warning(f"Upload attempt {attempt} failed for {res}p: {e}")
                if attempt < 3:
                    await asyncio.sleep(10 * attempt)
                else:
                    await message.reply_text(
                        f"Upload failed for **{res}p** after 3 attempts: `{e}`"
                    )
        if os.path.exists(final_filename):
            os.remove(final_filename)

        try:
            parent = os.path.dirname(latest_file)
            if parent and os.path.isdir(parent):
                import shutil as _shutil
                _shutil.rmtree(parent, ignore_errors=True)
        except Exception:
            pass

        if upload_ok and res != resolutions[-1]:
            await asyncio.sleep(15)

    if success_count > 0 or skipped_count > 0:
        await status_msg.edit_text(f"**{anime_name} - Ep {episode} Uploaded!**")
    else:
        await status_msg.edit_text("Task finished, but errors occurred.")


async def main():
    await app.start()
    await check_channels()
    await web_server()
    print("Bot is fully running...")
    await idle()


if __name__ == "__main__":
    print("Bot Starting...")
    loop = asyncio.get_event_loop()
    loop.run_until_complete(main())
