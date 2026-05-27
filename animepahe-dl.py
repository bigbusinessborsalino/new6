#!/usr/bin/env python3
"""
animepahe-dl.py — anime downloader using animepahe-dl-tmux==1.3.5
Uses the package only for search + kwik bypass, then hands off to FFmpeg
for a single-pass HLS download (no segment loop, no temp files, less RAM).
Base URL: animepahe.pw
"""

import argparse
import os
import re
import shutil
import subprocess
import sys

from animepahe_tmux.utils import constants

constants.set_base_url("https://animepahe.pw")

from animepahe_tmux.api.client import AnimePaheAPI
from bs4 import BeautifulSoup

MAX_SIZE_MB = 350
KWIK_REFERER = "https://kwik.cx/"


def _title_score(query: str, candidate: str) -> float:
    def _norm(s):
        return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    q, c = _norm(query), _norm(candidate)
    if not q or not c:
        return 0.0
    qt, ct = set(q.split()), set(c.split())
    if not qt:
        return 0.0
    score = len(qt & ct) / len(qt)
    if q == c:
        score += 1.0
    elif c.startswith(q):
        score += 0.5
    score -= 0.05 * max(0, len(ct - qt) - 2)
    return score


def main():
    parser = argparse.ArgumentParser(description="AnimePahe downloader (animepahe.pw)")
    parser.add_argument("-a", dest="anime", required=True, help="Anime name")
    parser.add_argument("-e", dest="episode", type=int, required=True, help="Episode number")
    parser.add_argument("-r", dest="resolution", default="720", help="Resolution: 360/720/1080/best")
    parser.add_argument("-t", dest="threads", type=int, default=1, help="Unused (kept for compat)")
    parser.add_argument("-d", dest="debug", action="store_true", help="Verbose ffmpeg output")
    parser.add_argument("-s", dest="slug", default=None, help="Anime slug (skip search)")
    parser.add_argument("-o", dest="audio", default="jpn", help="Audio language: jpn/eng")
    args = parser.parse_args()

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("[ERROR] ffmpeg not found — install with: apt install ffmpeg", file=sys.stderr)
        sys.exit(1)

    api = AnimePaheAPI()

    # --- Find anime ---
    if args.slug:
        anime_slug = args.slug
        anime_title = args.anime
    else:
        print(f"[INFO] Searching for '{args.anime}'...", file=sys.stderr)
        results = api.search(args.anime)
        if not results:
            print(f"[ERROR] No results found for '{args.anime}'", file=sys.stderr)
            sys.exit(1)
        best = sorted(
            results,
            key=lambda r: _title_score(args.anime, r.get("title", "")),
            reverse=True,
        )[0]
        anime_slug = best.get("session") or best.get("slug", "")
        anime_title = best.get("title", args.anime)
        print(f"[INFO] Matched: {anime_title} (slug={anime_slug})", file=sys.stderr)

    # --- Fetch episode list ---
    print(f"[INFO] Fetching episode list...", file=sys.stderr)
    episodes = api.fetch_episode_data(anime_title, anime_slug)
    if not episodes:
        print(f"[ERROR] No episodes found for '{anime_title}'", file=sys.stderr)
        sys.exit(1)

    ep_data = next(
        (ep for ep in episodes if int(float(ep.get("episode", -1))) == args.episode),
        None,
    )
    if not ep_data:
        print(f"[WARNING] Episode {args.episode} not found!", file=sys.stderr)
        sys.exit(1)

    ep_session = ep_data["session"]
    print(f"[INFO] Found episode {args.episode} (session={ep_session})", file=sys.stderr)

    # --- Size check (parse button text from play page) ---
    play_url = f"{constants.get_base_url()}/play/{anime_slug}/{ep_session}"
    resp = api._request(play_url)
    if resp:
        soup = BeautifulSoup(resp.data, "html.parser")
        buttons = soup.find_all("button", attrs={"data-src": True, "data-av1": "0"})
        for btn in buttons:
            if btn.get("data-resolution") == args.resolution or args.resolution == "best":
                m = re.search(r"\(([0-9.]+)(MB|GB)\)", btn.get_text())
                if m:
                    sv, su = float(m.group(1)), m.group(2)
                    if su == "GB" or (su == "MB" and sv > MAX_SIZE_MB):
                        print(
                            f"[WARNING] SKIPPING: {sv}{su} exceeds {MAX_SIZE_MB}MB limit.",
                            file=sys.stderr,
                        )
                        sys.exit(2)
                    print(f"[INFO] Size check passed: {sv}{su}", file=sys.stderr)
                break

    # --- Get stream URL ---
    print(f"[INFO] Getting stream URL ({args.resolution}p, {args.audio})...", file=sys.stderr)
    stream_url = api.get_stream_url(anime_slug, ep_session, args.resolution, args.audio)
    if not stream_url:
        other = "eng" if args.audio == "jpn" else "jpn"
        print(f"[WARNING] Audio '{args.audio}' not found, trying '{other}'...", file=sys.stderr)
        stream_url = api.get_stream_url(anime_slug, ep_session, args.resolution, other)
    if not stream_url:
        print(f"[ERROR] No stream URL found for ep {args.episode} at {args.resolution}p", file=sys.stderr)
        sys.exit(1)

    # --- Resolve m3u8 playlist URL (kwik bypass via package) ---
    print(f"[INFO] Resolving playlist URL...", file=sys.stderr)
    playlist_url = api.get_playlist_url(stream_url)
    if not playlist_url:
        print(f"[ERROR] Could not get playlist URL from {stream_url}", file=sys.stderr)
        sys.exit(1)

    print(f"[INFO] Playlist: {playlist_url}", file=sys.stderr)

    # --- Single-pass FFmpeg download (no segment loop, no temp files) ---
    safe_title = re.sub(r"[^\w ,\-\+\(\)]", "_", anime_title)
    out_dir = os.path.join(os.getcwd(), safe_title)
    os.makedirs(out_dir, exist_ok=True)
    output_path = os.path.join(out_dir, f"{args.episode}.mp4")

    print(f"[INFO] Downloading with FFmpeg -> {output_path}", file=sys.stderr)

    # allowed_extensions: explicit list so this works on FFmpeg 4.x AND 6.x+
    # (kwik CDN disguises .ts segments as .jpg — must whitelist jpg)
    ffmpeg_cmd = [
        ffmpeg, "-y",
        "-headers", f"Referer: {KWIK_REFERER}\r\n",
        "-allowed_extensions", "ts,aac,mp4,m4s,jpg,m4a,vtt,webvtt,key,m3u8",
        "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
        "-i", playlist_url,
        "-c", "copy",
        "-v", "info" if args.debug else "error",
        output_path,
    ]

    result = subprocess.run(ffmpeg_cmd)
    if result.returncode != 0:
        print(f"[ERROR] FFmpeg failed (exit code {result.returncode})", file=sys.stderr)
        sys.exit(1)

    print(f"[INFO] Done: {output_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
