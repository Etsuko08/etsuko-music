import os
import sys
import json
import time
import urllib.parse
import urllib.request
import threading
import socket
import requests

# Force IPv4 across all socket operations in python (urllib, requests, socket.create_connection)
# to eliminate 21-second Windows IPv6 handshake timeouts on networks without IPv6 routes
orig_getaddrinfo = socket.getaddrinfo
def getaddrinfo_ipv4(host, port, family=0, type=0, proto=0, flags=0):
    try:
        res = orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
        if res:
            return res
    except Exception:
        pass
    return orig_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = getaddrinfo_ipv4

try:
    import urllib3.util.connection
    urllib3.util.connection.allowed_gai_family = lambda: socket.AF_INET
except Exception:
    pass

# Ensure UTF-8 output on Windows consoles to prevent charmap errors
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

from bottle import Bottle, request, response, static_file, HTTPResponse, BaseRequest
from ytmusicapi import YTMusic
from . import db

# Allow up to 50MB request payloads so users can pick local image files as avatars
BaseRequest.MEMFILE_MAX = 50 * 1024 * 1024

app = Bottle()

# In-memory cache for resolved stream objects (url + required CDN headers + mime type)
CACHE_EXPIRY = 1500  # 25 mins (YouTube signed URLs expire sooner on some edges)
STREAM_CACHE = {}

APP_VERSION = "69.6"
UPDATE_BEACON_URL = "https://raw.githubusercontent.com/Etsuko08/etsuko-music/main/version.json"

DOWNLOADS_DIR = os.path.join(os.path.expanduser("~"), ".etsuko", "downloads")
os.makedirs(DOWNLOADS_DIR, exist_ok=True)

DEFAULT_STREAM_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

try:
    ytmusic = YTMusic()
except Exception as e:
    print(f"[Etsuko] Warning initializing YTMusic: {e}")
    ytmusic = None

def _detect_js_runtimes():
    import shutil
    runtimes = {}
    node_path = shutil.which('node')
    deno_path = shutil.which('deno')
    if node_path:
        runtimes['node'] = {'path': node_path}
    if deno_path:
        runtimes['deno'] = {'path': deno_path}
    return runtimes

def get_yt_dlp_opts(player_clients=None, fmt=None):
    opts = {
        'format': fmt or (
            'bestaudio[ext=m4a][protocol=https]/bestaudio[protocol=https]/'
            'bestaudio[ext=m4a][protocol^=http]/bestaudio[protocol^=http]/'
            'bestaudio[ext=m4a]/bestaudio/best'
        ),
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'extract_flat': False,
        'skip_download': True,
        'socket_timeout': 10,
        'retries': 2,
        'source_address': '0.0.0.0',
    }
    js_runtimes = _detect_js_runtimes()
    if js_runtimes:
        opts['js_runtimes'] = js_runtimes
    if player_clients:
        opts['extractor_args'] = {'youtube': {'player_client': player_clients}}
    return opts

def _pick_best_audio_format(info, exclude_format_ids=None, allow_hls=False):
    """Select the best direct HTTPS audio format, excluding failed format IDs."""
    exclude_ids = set(exclude_format_ids or ())
    formats = info.get('formats') or []
    direct_url = info.get('url')
    direct_proto = (info.get('protocol') or '').lower()
    direct_ext = (info.get('ext') or '').lower()
    direct_fid = str(info.get('format_id') or '')

    # Prefer audio-only direct HTTPS/HTTP formats (m4a 140 -> webm/opus 251 -> m4a 139)
    audio_http = [
        f for f in formats
        if f.get('url')
        and str(f.get('format_id') or '') not in exclude_ids
        and f.get('acodec') not in (None, 'none')
        and f.get('vcodec') in (None, 'none')
        and 'm3u8' not in (f.get('protocol') or '').lower()
        and 'dash' not in (f.get('protocol') or '').lower()
        and (f.get('url') or '').startswith('http')
    ]
    if audio_http:
        audio_http.sort(
            key=lambda x: (
                1 if (x.get('ext') or '').lower() == 'm4a' else 0,
                float(x.get('abr') or x.get('tbr') or 0),
            ),
            reverse=True,
        )
        chosen = audio_http[0]
        return (
            chosen.get('url'),
            chosen.get('ext') or 'm4a',
            chosen.get('http_headers') or info.get('http_headers') or {},
            str(chosen.get('format_id') or ''),
            (chosen.get('protocol') or '').lower(),
        )

    if direct_url and direct_fid not in exclude_ids and 'm3u8' not in direct_proto and direct_url.startswith('http'):
        return direct_url, direct_ext or 'm4a', info.get('http_headers') or {}, direct_fid, direct_proto

    # Fallback: muxed direct HTTP format
    muxed_http = [
        f for f in formats
        if f.get('url')
        and str(f.get('format_id') or '') not in exclude_ids
        and f.get('acodec') not in (None, 'none')
        and 'm3u8' not in (f.get('protocol') or '').lower()
        and (f.get('url') or '').startswith('http')
    ]
    if muxed_http:
        muxed_http.sort(key=lambda x: float(x.get('abr') or x.get('tbr') or 0), reverse=True)
        chosen = muxed_http[0]
        return (
            chosen.get('url'),
            chosen.get('ext') or 'mp4',
            chosen.get('http_headers') or info.get('http_headers') or {},
            str(chosen.get('format_id') or ''),
            (chosen.get('protocol') or '').lower(),
        )

    if allow_hls:
        hls_audio = [
            f for f in formats
            if f.get('url')
            and f.get('acodec') not in (None, 'none')
            and 'm3u8' in (f.get('protocol') or '').lower()
        ]
        if hls_audio:
            hls_audio.sort(key=lambda x: float(x.get('abr') or x.get('tbr') or 0), reverse=True)
            chosen = hls_audio[0]
            return (
                chosen.get('url'),
                'mp3',
                chosen.get('http_headers') or info.get('http_headers') or {},
                str(chosen.get('format_id') or ''),
                'm3u8',
            )

    return None, None, {}, '', ''

def _infer_audio_mime(ext, upstream_ct=None):
    ext_l = (ext or '').lower()
    if upstream_ct and upstream_ct.startswith('audio/'):
        return upstream_ct
    if ext_l in ('m4a', 'mp4', 'aac'):
        return 'audio/mp4'
    if ext_l == 'webm':
        return 'audio/webm'
    if ext_l in ('opus', 'ogg'):
        return 'audio/ogg'
    if ext_l == 'mp3':
        return 'audio/mpeg'
    return upstream_ct or 'audio/mp4'

def resolve_audio_stream_info(video_id, force=False, exclude_tiers=None, exclude_format_ids=None, allow_hls=False):
    """Anti-403 multi-tier yt-dlp resolver returning dict {url, ext, formatId, headers, tier, protocol}."""
    now = time.time()
    excluded_t = set(exclude_tiers or ())
    excluded_f = set(exclude_format_ids or ())

    if not force and not excluded_t and not excluded_f and video_id in STREAM_CACHE:
        entry = STREAM_CACHE[video_id]
        if isinstance(entry, dict) and now < entry.get('expires', 0) and entry.get('url'):
            return entry

    url = f"https://www.youtube.com/watch?v={video_id}"
    import yt_dlp

    tiers = [
        ('default', None, None),
        ('tv_mweb', ['tv', 'mweb'], None),
        ('android_vr_safari', ['android_vr', 'web_safari'], 'bestaudio/best'),
        ('web_fallback', ['web'], 'bestaudio/best'),
    ]

    for tier_name, clients, fmt in tiers:
        if tier_name in excluded_t:
            continue
        ydl_opts = get_yt_dlp_opts(player_clients=clients, fmt=fmt)
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    continue
                stream_url, ext, http_headers, format_id, protocol = _pick_best_audio_format(
                    info, exclude_format_ids=excluded_f, allow_hls=allow_hls
                )
                if stream_url:
                    clean_headers = dict(http_headers) if isinstance(http_headers, dict) else {}
                    if 'User-Agent' not in clean_headers:
                        clean_headers['User-Agent'] = DEFAULT_STREAM_UA
                    entry = {
                        'url': stream_url,
                        'ext': ext or 'm4a',
                        'formatId': format_id,
                        'protocol': protocol,
                        'headers': clean_headers,
                        'tier': tier_name,
                        'expires': now + CACHE_EXPIRY,
                    }
                    if not excluded_t and not excluded_f:
                        STREAM_CACHE[video_id] = entry
                    return entry
        except Exception as e:
            print(f"[Etsuko] Resolver tier '{tier_name}' failed for {video_id}: {str(e)[:180]}")
            continue

    return None

def resolve_audio_stream(video_id, force=False):
    info = resolve_audio_stream_info(video_id, force=force)
    return info['url'] if info else None

def clean_thumbnail(thumbnails, video_id=None):
    if not thumbnails:
        return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg" if video_id else "assets/default_cover.png"
    url = thumbnails[-1]['url']
    if "=" in url:
        url = url.split("=")[0] + "=w544-h544-l90-rj"
    elif "hq720.jpg" in url:
        if video_id:
            url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        else:
            url = url.replace("hq720.jpg", "hqdefault.jpg")
    return url

# Verified high-res 1:1 square hits for zero-delay startup with zero letterboxing
DEFAULT_TRENDING = [
    {"videoId": "J7p4bzqLvCw", "title": "Blinding Lights", "artist": "The Weeknd", "duration": "3:22", "thumbnail": "https://yt3.googleusercontent.com/R_cjQK3wwLPEzri1jerx-79zgzGocoKvwGU3NMONaTsaMM0Idd641pfB8r5jgfpn6I8JAoFtf9RBIcI=w544-h544-l90-rj"},
    {"videoId": "3_g2un5M350", "title": "Starboy (feat. Daft Punk)", "artist": "The Weeknd", "duration": "3:51", "thumbnail": "https://yt3.googleusercontent.com/dcxXIIlest09vnvKznWM9VWQXu1EL7lKxBzXGzwgmVjmMNBm1dEWT_0qn1xrEZYyKF_qRE1TLq8P_JY_mQ=w544-h544-l90-rj"},
    {"videoId": "xIQpLlYC8xA", "title": "Houdini", "artist": "Eminem", "duration": "3:48", "thumbnail": "https://yt3.googleusercontent.com/Xx3dX1EJDirqwpfQL05uAgmKGYpzTcFDXjjHqjNpIhgY5MWTJRLSlOjaYVtup2Ku6gBYEqXoxw5aGKC3=w544-h544-l90-rj"},
    {"videoId": "kIft-LUHHVA", "title": "Espresso", "artist": "Sabrina Carpenter", "duration": "2:56", "thumbnail": "https://yt3.googleusercontent.com/bTWlZSenrOAYgH4r6NAzyDraWQR_wLl3OuRexJ_8h3NZUVHEilRSzUmKNa9YMOFSVcF0YtOuzKdXrt2UHg=w544-h544-l90-rj"},
    {"videoId": "WKZO-CWeOVA", "title": "BIRDS OF A FEATHER", "artist": "Billie Eilish", "duration": "3:31", "thumbnail": "https://yt3.googleusercontent.com/mXJjWX4E6Gpr03CUYl18PdVXlczmoL2Tm-LEBGafIr_8smlHnl8AHniJu0_7Y80e-aeloJxcryQQx0ZJ=w544-h544-l90-rj"},
    {"videoId": "phLb_SoPBlA", "title": "Not Like Us", "artist": "Kendrick Lamar", "duration": "4:35", "thumbnail": "https://yt3.googleusercontent.com/8qk3C_zpd2FXHVN8BpMBFL6h9J5BlKlbcKOlvDMvIgBWBsAblDoTjU98RGbFH9DxtnN1X5zRzc9sSvWr=w544-h544-l90-rj"},
    {"videoId": "4EQkYVtE-28", "title": "Circles", "artist": "Post Malone", "duration": "3:36", "thumbnail": "https://yt3.googleusercontent.com/YoQ-A-GOpgeE8tgdF3Rcf5z9V8NIIKjLH6_7X3QphIQUwVHioLu7Ik2wQzU0oCkyNm1TeLDLDYvomJ8=w544-h544-l90-rj"},
    {"videoId": "OsfAnsMY21M", "title": "Levitating", "artist": "Dua Lipa", "duration": "3:24", "thumbnail": "https://yt3.googleusercontent.com/UpJ_IhBqyhQV9b2UGcDxxWDm14kRQ2eY1o9S96AGsbE7Ol8isbpbPA0Yefvg8S8ZGAX9L1g4xaj21zVJ=w544-h544-l90-rj"},
    {"videoId": "DlFXDl_ROAM", "title": "Die With A Smile", "artist": "Lady Gaga, Bruno Mars", "duration": "4:12", "thumbnail": "https://yt3.googleusercontent.com/RFK4wHeGqwI3DndbARbRJB21IC0TcmqnrlyjxYK7T-nC8wlIVbfxNaCIFKNvSpchDKmYyVLe1RN36w=w544-h544-l90-rj"},
    {"videoId": "2nR1zrNzgcY", "title": "FE!N (feat. Playboi Carti)", "artist": "Travis Scott", "duration": "3:12", "thumbnail": "https://yt3.googleusercontent.com/eBvJuWpjg0Mx8DBa5WIhCzEopXyMnxkjWSU895BDGjTpNeqrliLrv3zGqNNuCUoXL1EkEAr5VQ3cx2pW=w544-h544-l90-rj"},
    {"videoId": "aHmg0jsmNhg", "title": "vampire", "artist": "Olivia Rodrigo", "duration": "3:40", "thumbnail": "https://yt3.googleusercontent.com/F32A1XBuQEkcOnYin-1BURG2MK_q12Ebovqwe8im8KXf8BHJ_jXW_7NnK73K6QOH-1D6QZKrrZGbNrlS=w544-h544-l90-rj"},
    {"videoId": "aC9HkZW2hZk", "title": "Cruel Summer", "artist": "Taylor Swift", "duration": "2:59", "thumbnail": "https://yt3.googleusercontent.com/OhxDTHQOQzSrcdgH9hzqzp1v22GYDE-QKnkryvCeq4ddx-3K3_c8oDXN0E6NvHlMn1q4XV59aHr0oL4f=w544-h544-l90-rj"},
    {"videoId": "AdEKgwUqPKI", "title": "Kill Bill", "artist": "SZA", "duration": "2:34", "thumbnail": "https://yt3.googleusercontent.com/tw5VGXEsehs9OpwnpbubqGp_3Pq9so7QShdyJSlCpXeI2mLRvqRqLNbA7EC4zcNWrFE0_lj9HxpZ23v6=w544-h544-l90-rj"},
    {"videoId": "FrsOnNxIrg8", "title": "God's Plan", "artist": "Drake", "duration": "3:19", "thumbnail": "https://yt3.googleusercontent.com/9Oe4acEXgmAlCKgcgI6JlSXi2Tj30u6anzvfGBrunGO-fLhBTgzy-ei1ugPJpZDD5ArKFod9H4RTA5g0=w544-h544-l90-rj"},
    {"videoId": "_GWKkqNoyEA", "title": "Counting Stars", "artist": "OneRepublic", "duration": "4:18", "thumbnail": "https://yt3.googleusercontent.com/m2pZLjozMvQBj21LgvAIslVPP-T2xQlxbxCTJ98vpPN8HZ0fgR-wisJQ2IzrKS2yLTAYBjs0TpOYnIY=w544-h544-l90-rj"},
    {"videoId": "9ssQKlLxBdQ", "title": "Thunder", "artist": "Imagine Dragons", "duration": "3:08", "thumbnail": "https://yt3.googleusercontent.com/weYQWfEwWNPOuAm34geXN1LkSYPlsJay78NnQgHC3PKsyZcdvBHIsMtqoFh3rioA4XgMdHMQd3h6vH6mbA=w544-h544-l90-rj"},
    {"videoId": "BSTsnWoslP4", "title": "Bohemian Rhapsody", "artist": "Queen", "duration": "5:55", "thumbnail": "https://yt3.googleusercontent.com/nLn1gxvYiZqzXOY9HyUXVXbFtmR5nhY8sDpbvBT1aw-Ejjsz__Nz90sZoc4nZgff2sf8WjowuVRVBlBTww=w544-h544-l90-rj"},
    {"videoId": "4D7u5KF7SP8", "title": "Get Lucky (feat. Pharrell Williams and Nile Rodgers)", "artist": "Daft Punk, Pharrell Williams, Nile Rodgers", "duration": "6:10", "thumbnail": "https://yt3.googleusercontent.com/N55arCGj69gtw6thXK8JUPisxoVYiwuIEQ7I6SGlkEyNcSJ7xIWPe76Vuu1SiUqRyx5w9qvR_zV8fV3CWQ=w544-h544-l90-rj"},
    {"videoId": "2NiyrtYegso", "title": "Wake Me Up", "artist": "Avicii", "duration": "4:08", "thumbnail": "https://yt3.googleusercontent.com/XincHWEjkXhpbavoQEHWRbTcVdvHsujjr7OAw-73KUCILFgjLdevPW8vkoaRMibnwkTtGWkEDyKbuNeK=w544-h544-l90-rj"},
    {"videoId": "pqrUQrAcfo4", "title": "Do I Wanna Know?", "artist": "Arctic Monkeys", "duration": "4:33", "thumbnail": "https://yt3.googleusercontent.com/7a03Ybk8vbe8c4dl4E8l77Y4e9aEWjQvTfOAdLdXxsnjZ57gYQ8FsKra9SgXAHT-jtiwuq6lukCfbRKL=w544-h544-l90-rj"}
]

# Enable CORS for all routes
@app.hook('after_request')
def enable_cors():
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS, DELETE'
    response.headers['Access-Control-Allow-Headers'] = 'Origin, Accept, Content-Type, X-Requested-With, Range'

@app.route('/api/search', method=['GET', 'OPTIONS'])
def search_tracks():
    if request.method == 'OPTIONS':
        return {}
    query = request.query.get('q', '').strip()
    filter_type = request.query.get('filter', 'songs')
    if not query:
        return {"results": []}

    results = []
    # 1. Primary search with YTMusic
    if ytmusic:
        try:
            raw_results = ytmusic.search(query, filter=filter_type, limit=25)
            # If specific filter returned nothing, try without filter
            if not raw_results and filter_type == 'songs':
                raw_results = ytmusic.search(query, limit=25)

            seen_keys = set()
            for r in raw_results:
                result_type = r.get('resultType', filter_type)
                if filter_type == 'songs' or result_type in ('song', 'video'):
                    video_id = r.get('videoId')
                    if not video_id:
                        continue
                    title = r.get('title', 'Unknown Title')
                    artists = ", ".join([a['name'] for a in r.get('artists', [{'name': 'Unknown'}])])
                    norm_key = (title.lower().strip(), artists.lower().strip())
                    if norm_key in seen_keys:
                        continue
                    seen_keys.add(norm_key)

                    album = r.get('album', {}).get('name', '') if r.get('album') else ''
                    results.append({
                        "videoId": video_id,
                        "title": title,
                        "artist": artists,
                        "album": album,
                        "duration": r.get('duration', '3:30'),
                        "thumbnail": clean_thumbnail(r.get('thumbnails', []), video_id),
                        "isLiked": db.is_liked(video_id)
                    })
                elif filter_type == 'albums' or result_type == 'album':
                    bid = r.get('browseId')
                    if not bid or bid in seen_keys:
                        continue
                    seen_keys.add(bid)
                    results.append({
                        "type": "album",
                        "browseId": bid,
                        "title": r.get('title', 'Unknown Album'),
                        "artist": ", ".join([a['name'] for a in r.get('artists', [{'name': 'Unknown'}])]),
                        "year": r.get('year', ''),
                        "thumbnail": clean_thumbnail(r.get('thumbnails', []))
                    })
                elif filter_type == 'artists' or result_type == 'artist':
                    bid = r.get('browseId')
                    if not bid or bid in seen_keys:
                        continue
                    seen_keys.add(bid)
                    results.append({
                        "type": "artist",
                        "browseId": bid,
                        "name": r.get('artist', r.get('name', 'Unknown Artist')),
                        "subscribers": r.get('subscribers', ''),
                        "thumbnail": clean_thumbnail(r.get('thumbnails', []))
                    })
        except Exception as e:
            print(f"[Etsuko] YTMusic search error: {e}")

    # 2. Fallback to yt-dlp search if results empty and filter is songs
    if not results and filter_type == 'songs':
        try:
            import yt_dlp
            ydl_opts = {
                'format': 'bestaudio/best',
                'quiet': True,
                'no_warnings': True,
                'extract_flat': 'in_playlist',
                'skip_download': True
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch15:{query} song audio", download=False)
                for entry in info.get('entries', []):
                    vid = entry.get('id')
                    if not vid:
                        continue
                    dur_secs = entry.get('duration') or 200
                    # Ignore non-music compilations (>15 min) or sound effects (<20s)
                    if dur_secs > 900 or dur_secs < 20:
                        continue
                    m, s = divmod(dur_secs, 60)
                    thumbs = entry.get('thumbnails', [])
                    thumb_url = clean_thumbnail(thumbs, vid)
                    results.append({
                        "videoId": vid,
                        "title": entry.get('title', 'Unknown Title'),
                        "artist": entry.get('uploader', 'Unknown Artist'),
                        "album": "",
                        "duration": f"{m}:{s:02d}",
                        "thumbnail": thumb_url,
                        "isLiked": db.is_liked(vid)
                    })
        except Exception as e:
            print(f"[Etsuko] yt-dlp fallback search error: {e}")

    return {"results": results}

HOME_CACHE = {
    "trending": [],
    "because": {},
    "artist_mix": {},
    "day_key": "",
    "expires": 0,
}

def _daily_rng(salt=""):
    import random, datetime
    day_key = datetime.date.today().isoformat()
    return random.Random(f"etsuko::{day_key}::{salt}"), day_key

def _fetch_related_cached(video_id, day_key):
    cache_key = f"{day_key}:{video_id}"
    cached = HOME_CACHE["because"].get(cache_key)
    if cached and len(cached) >= 4:
        return cached
    tracks = fetch_ml_radio(video_id)
    if tracks:
        HOME_CACHE["because"][cache_key] = tracks[:14]
        return tracks[:14]
    return []

def _warm_home_caches_async(day_key, seed_vid=None, top_artist=None):
    try:
        # 1. Refresh global trending
        if ytmusic:
            raw_songs = ytmusic.search('Top 50 Global Hits', filter='songs', limit=28)
            parsed = []
            for item in raw_songs:
                vid = item.get('videoId')
                if not vid:
                    continue
                artists = ", ".join([a['name'] for a in item.get('artists', [{'name': 'Unknown'}])])
                parsed.append({
                    "videoId": vid,
                    "title": item.get('title', 'Unknown Track'),
                    "artist": artists,
                    "duration": item.get('duration', '3:30'),
                    "thumbnail": clean_thumbnail(item.get('thumbnails', []), vid),
                    "isLiked": db.is_liked(vid)
                })
            if parsed:
                HOME_CACHE["trending"] = parsed
                HOME_CACHE["day_key"] = day_key
                HOME_CACHE["expires"] = time.time() + 3600

        # 2. Warm "Because You Listened To" seed radio
        if seed_vid:
            _fetch_related_cached(seed_vid, day_key)

        # 3. Warm Top Artist daily mix
        if top_artist and ytmusic:
            ak = f"{day_key}:{top_artist.lower()}"
            if ak not in HOME_CACHE["artist_mix"]:
                raw_a = ytmusic.search(f"{top_artist} songs", filter='songs', limit=16)
                parsed_a = []
                for item in raw_a:
                    vid = item.get('videoId')
                    if not vid:
                        continue
                    artists = ", ".join([a['name'] for a in item.get('artists', [{'name': 'Unknown'}])])
                    parsed_a.append({
                        "videoId": vid,
                        "title": item.get('title', 'Unknown Track'),
                        "artist": artists,
                        "duration": item.get('duration', '3:30'),
                        "thumbnail": clean_thumbnail(item.get('thumbnails', []), vid),
                        "isLiked": db.is_liked(vid)
                    })
                if parsed_a:
                    HOME_CACHE["artist_mix"][ak] = parsed_a
    except Exception as e:
        print(f"[Etsuko] Home warm error: {e}")

@app.route('/api/home', method=['GET'])
def get_home_feed():
    import datetime
    now = time.time()
    refresh_salt = str(time.time()) if request.query.get('refresh') == '1' else ""
    rng, day_key = _daily_rng(refresh_salt)
    weekday_label = datetime.date.today().strftime('%A').upper()

    taste = db.get_taste_profile(history_limit=80)
    recent_tracks = taste.get("recentTracks", [])
    liked_tracks = taste.get("likedTracks", [])
    ranked_tracks = taste.get("rankedTracks", [])
    top_artists = taste.get("topArtists", [])

    # Trending pool (daily-rotated live hits + fallback default)
    if HOME_CACHE["trending"] and HOME_CACHE["day_key"] == day_key and now < HOME_CACHE["expires"]:
        trending_pool = list(HOME_CACHE["trending"])
    else:
        trending_pool = [{**t, "isLiked": db.is_liked(t["videoId"])} for t in DEFAULT_TRENDING]
        if now >= HOME_CACHE["expires"] or HOME_CACHE["day_key"] != day_key:
            HOME_CACHE["expires"] = now + 300
            seed_vid = recent_tracks[0]["videoId"] if recent_tracks else None
            top_a = top_artists[0]["name"] if top_artists else None
            threading.Thread(target=_warm_home_caches_async, args=(day_key, seed_vid, top_a), daemon=True).start()

    # Rotate trending subtly by day seed (keep #1-#3 recognizable or fresh on refresh=1)
    trending_tracks = list(trending_pool)
    if len(trending_tracks) > 6:
        offset = rng.randrange(0, min(6, len(trending_tracks)))
        trending_tracks = trending_tracks[offset:] + trending_tracks[:offset]

    # Hero Daily Spotlight: prefer user's real liked/recent top tracks, rotated daily
    hero_candidates = (ranked_tracks[:10] or liked_tracks[:8] or recent_tracks[:8] or trending_tracks[:8])
    hero_track = rng.choice(hero_candidates) if hero_candidates else trending_tracks[0]
    hero_is_personal = bool(ranked_tracks or liked_tracks or recent_tracks)
    hero = {
        "badge": f"{weekday_label} · {'ON REPEAT' if hero_is_personal else 'DAILY PICK'}",
        "title": hero_track.get("title", "After Hours"),
        "artist": hero_track.get("artist", "etsuko"),
        "reason": (
            f"Picked from your recent rotation · {len(liked_tracks)} liked"
            if hero_is_personal
            else "Today's featured track on etsuko music"
        ),
        "track": hero_track,
    }

    # Jump Back In: deduplicated real recent + liked tracks with real album artwork
    jump_seen = set()
    jump_back_in = []
    for t in (recent_tracks[:8] + liked_tracks[:8] + trending_tracks[:8]):
        vid = t.get("videoId")
        if not vid or vid in jump_seen:
            continue
        jump_seen.add(vid)
        jump_back_in.append(t)
        if len(jump_back_in) >= 6:
            break

    # Personalized Daily Mixes (4 tonal editorial cards backed by playable tracklists)
    daily_mixes = []
    primary_artist = top_artists[0]["name"] if top_artists else None
    secondary_artist = top_artists[1]["name"] if len(top_artists) > 1 else None

    if primary_artist:
        ak = f"{day_key}:{primary_artist.lower()}"
        mix1_tracks = list(HOME_CACHE["artist_mix"].get(ak) or [])
        if not mix1_tracks:
            mix1_tracks = [t for t in (ranked_tracks + liked_tracks + recent_tracks) if primary_artist.lower() in (t.get("artist", "") + " " + t.get("title", "")).lower()]
        if len(mix1_tracks) < 4:
            mix1_tracks = (mix1_tracks + trending_tracks[:8])[:12]
        daily_mixes.append({
            "id": "mix-artist",
            "kicker": "DAILY MIX 01",
            "title": primary_artist,
            "subtitle": f"Built around {primary_artist} & similar cuts",
            "cover": mix1_tracks[0].get("thumbnail") if mix1_tracks else hero_track.get("thumbnail"),
            "tone": "slate",
            "tracks": mix1_tracks[:12],
        })

    if liked_tracks:
        liked_shuffled = list(liked_tracks)
        rng.shuffle(liked_shuffled)
        daily_mixes.append({
            "id": "mix-liked",
            "kicker": "YOUR VAULT",
            "title": "Liked Rotation",
            "subtitle": f"{len(liked_tracks)} favorites shuffled for today",
            "cover": liked_shuffled[0].get("thumbnail"),
            "tone": "graphite",
            "tracks": liked_shuffled[:16],
        })

    if recent_tracks:
        rec_shuffled = list(recent_tracks)
        rng.shuffle(rec_shuffled)
        daily_mixes.append({
            "id": "mix-repeat",
            "kicker": "ON REPEAT",
            "title": secondary_artist or "Heavy Rotation",
            "subtitle": "Songs you keep coming back to",
            "cover": rec_shuffled[0].get("thumbnail"),
            "tone": "umber",
            "tracks": rec_shuffled[:14],
        })

    discovery_pool = [t for t in trending_tracks if t.get("videoId") not in {x.get("videoId") for x in liked_tracks}]
    if not discovery_pool:
        discovery_pool = list(trending_tracks)
    rng.shuffle(discovery_pool)
    daily_mixes.append({
        "id": "mix-discover",
        "kicker": "DAILY DISCOVERY",
        "title": "Fresh Finds",
        "subtitle": f"{weekday_label.title()} rotation outside your regulars",
        "cover": discovery_pool[0].get("thumbnail") if discovery_pool else hero_track.get("thumbnail"),
        "tone": "zinc",
        "tracks": discovery_pool[:14],
    })

    # Fill up to 4 cards if user is brand new
    while len(daily_mixes) < 4:
        alt = list(DEFAULT_TRENDING)
        rng.shuffle(alt)
        idx = len(daily_mixes) + 1
        daily_mixes.append({
            "id": f"mix-cold-{idx}",
            "kicker": f"DAILY MIX 0{idx}",
            "title": ["After Hours", "Global Pulse", "Midnight Drive", "Pure Focus"][idx - 1],
            "subtitle": "Curated daily starter mix",
            "cover": alt[0]["thumbnail"],
            "tone": ["slate", "graphite", "umber", "zinc"][idx - 1],
            "tracks": alt[:12],
        })

    # Because You Listened To [Seed]
    because_seed = (recent_tracks[0] if recent_tracks else (liked_tracks[0] if liked_tracks else None))
    because_tracks = []
    if because_seed:
        because_tracks = _fetch_related_cached(because_seed["videoId"], day_key)
        if not because_tracks:
            # Instant local cache fallback + background warm
            threading.Thread(
                target=_warm_home_caches_async,
                args=(day_key, because_seed["videoId"], primary_artist),
                daemon=True,
            ).start()
            because_tracks = [t for t in (liked_tracks + trending_tracks) if t.get("videoId") != because_seed["videoId"]][:12]

    # Featured Artists: real top artists first, then curated global artists
    default_artists = [
        {"name": "The Weeknd", "role": "R&B & Synthwave", "query": "The Weeknd", "img": "https://yt3.googleusercontent.com/R_cjQK3wwLPEzri1jerx-79zgzGocoKvwGU3NMONaTsaMM0Idd641pfB8r5jgfpn6I8JAoFtf9RBIcI=w544-h544-l90-rj"},
        {"name": "Sabrina Carpenter", "role": "Pop", "query": "Sabrina Carpenter", "img": "https://yt3.googleusercontent.com/bTWlZSenrOAYgH4r6NAzyDraWQR_wLl3OuRexJ_8h3NZUVHEilRSzUmKNa9YMOFSVcF0YtOuzKdXrt2UHg=w544-h544-l90-rj"},
        {"name": "Billie Eilish", "role": "Alternative", "query": "Billie Eilish", "img": "https://yt3.googleusercontent.com/mXJjWX4E6Gpr03CUYl18PdVXlczmoL2Tm-LEBGafIr_8smlHnl8AHniJu0_7Y80e-aeloJxcryQQx0ZJ=w544-h544-l90-rj"},
        {"name": "Kendrick Lamar", "role": "Hip-Hop", "query": "Kendrick Lamar", "img": "https://yt3.googleusercontent.com/8qk3C_zpd2FXHVN8BpMBFL6h9J5BlKlbcKOlvDMvIgBWBsAblDoTjU98RGbFH9DxtnN1X5zRzc9sSvWr=w544-h544-l90-rj"},
        {"name": "Eminem", "role": "Rap", "query": "Eminem", "img": "https://yt3.googleusercontent.com/Xx3dX1EJDirqwpfQL05uAgmKGYpzTcFDXjjHqjNpIhgY5MWTJRLSlOjaYVtup2Ku6gBYEqXoxw5aGKC3=w544-h544-l90-rj"},
        {"name": "SZA", "role": "Contemporary R&B", "query": "SZA", "img": "https://yt3.googleusercontent.com/tw5VGXEsehs9OpwnpbubqGp_3Pq9so7QShdyJSlCpXeI2mLRvqRqLNbA7EC4zcNWrFE0_lj9HxpZ23v6=w544-h544-l90-rj"},
        {"name": "Drake", "role": "Hip-Hop", "query": "Drake", "img": "https://yt3.googleusercontent.com/9Oe4acEXgmAlCKgcgI6JlSXi2Tj30u6anzvfGBrunGO-fLhBTgzy-ei1ugPJpZDD5ArKFod9H4RTA5g0=w544-h544-l90-rj"},
        {"name": "Travis Scott", "role": "Trap", "query": "Travis Scott", "img": "https://yt3.googleusercontent.com/eBvJuWpjg0Mx8DBa5WIhCzEopXyMnxkjWSU895BDGjTpNeqrliLrv3zGqNNuCUoXL1EkEAr5VQ3cx2pW=w544-h544-l90-rj"},
    ]
    featured_artists = []
    seen_a = set()
    for a in top_artists[:5]:
        key = a["name"].lower()
        if key in seen_a:
            continue
        seen_a.add(key)
        featured_artists.append({
            "name": a["name"],
            "role": "In Your Rotation",
            "query": f"{a['name']} songs",
            "img": a.get("thumbnail") or "assets/default_cover.png",
        })
    for a in default_artists:
        if len(featured_artists) >= 8:
            break
        key = a["name"].lower()
        if key in seen_a:
            continue
        seen_a.add(key)
        featured_artists.append(a)

    # Apple Music Tonal Editorial Genre Tiles (zero pitch-black / cyberpunk JPGs)
    categories = [
        {"id": "pop", "name": "Pop", "query": "Pop Hits", "sub": "Global Charts", "tone": "graphite", "motif": "disc"},
        {"id": "hiphop", "name": "Hip-Hop & Rap", "query": "Hip Hop Hits", "sub": "Bars & Beats", "tone": "slate", "motif": "bars"},
        {"id": "hindi", "name": "Desi & Indie", "query": "Hindi Indie Atif Aslam Arijit Singh", "sub": "Soul & Unplugged", "tone": "umber", "motif": "arc"},
        {"id": "lofi", "name": "Lo-Fi", "query": "Lo-Fi Chill Beats", "sub": "Chill & Study", "tone": "ash", "motif": "wave"},
        {"id": "rock", "name": "Rock", "query": "Rock Classics", "sub": "Classics & Anthems", "tone": "iron", "motif": "pulse"},
        {"id": "electronic", "name": "Electronic", "query": "EDM Dance Hits", "sub": "Synths & Club", "tone": "indigo-muted", "motif": "grid"},
        {"id": "anime", "name": "Anime & J-Pop", "query": "Anime Openings", "sub": "OSTs & J-Rock", "tone": "plum-muted", "motif": "ring"},
        {"id": "rnb", "name": "R&B & Soul", "query": "R&B Soul", "sub": "Late Night Grooves", "tone": "bronze-muted", "motif": "crescent"},
    ]

    return {
        "dayKey": day_key,
        "hero": hero,
        "jumpBackIn": jump_back_in,
        "dailyMixes": daily_mixes[:4],
        "becauseYouListened": (
            {"seed": because_seed, "tracks": because_tracks[:12]}
            if because_seed and because_tracks else None
        ),
        "trending": trending_tracks[:16],
        "featuredArtists": featured_artists[:8],
        "categories": categories,
    }

@app.route('/api/health', method=['GET'])
def health_check():
    import yt_dlp
    return {
        "status": "ok",
        "version": APP_VERSION,
        "yt_dlp": yt_dlp.version.__version__,
        "js_runtimes": list(_detect_js_runtimes().keys()),
        "cache_size": len(STREAM_CACHE),
    }

@app.route('/api/stream_url/<video_id>', method=['GET'])
def get_stream_url(video_id):
    info = resolve_audio_stream_info(video_id)
    if info:
        return {"url": info['url'], "ext": info['ext'], "tier": info.get('tier'), "proxyUrl": f"/api/proxy_stream/{video_id}"}
    return HTTPResponse(status=404, body=json.dumps({"error": "Audio stream not found"}))

def _ffmpeg_pipe_stream(hls_url, headers_dict):
    import shutil, subprocess
    ffmpeg_bin = shutil.which('ffmpeg')
    if not ffmpeg_bin:
        return None
    hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in (headers_dict or {}).items() if k.lower() in ('user-agent', 'referer', 'origin', 'accept-language'))
    cmd = [ffmpeg_bin, '-loglevel', 'error']
    if hdr_lines:
        cmd += ['-headers', hdr_lines]
    cmd += ['-i', hls_url, '-vn', '-acodec', 'libmp3lame', '-b:a', '192k', '-f', 'mp3', 'pipe:1']
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=65536)
    except Exception:
        return None

    def gen():
        try:
            while True:
                chunk = proc.stdout.read(32 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    return HTTPResponse(
        status=200,
        body=gen(),
        headers={
            'Content-Type': 'audio/mpeg',
            'Access-Control-Allow-Origin': '*',
            'Cache-Control': 'no-cache',
        },
    )

@app.route('/api/proxy_stream/<video_id>', method=['GET', 'OPTIONS'])
def proxy_audio_stream(video_id):
    if request.method == 'OPTIONS':
        return {}

    local_file = os.path.join(DOWNLOADS_DIR, f"{video_id}.m4a")
    if os.path.exists(local_file) and os.path.getsize(local_file) > 10000:
        return static_file(f"{video_id}.m4a", root=DOWNLOADS_DIR, mimetype="audio/mp4")

    force_refresh = request.query.get('retry') == '1'
    range_header = request.headers.get('Range')
    excluded_tiers = set()
    excluded_formats = set()

    def open_upstream(info_obj):
        hdrs = dict(info_obj.get('headers') or {})
        hdrs.setdefault('User-Agent', DEFAULT_STREAM_UA)
        hdrs.setdefault('Accept', '*/*')
        if range_header:
            hdrs['Range'] = range_header
        return requests.get(info_obj['url'], headers=hdrs, stream=True, timeout=(6, 15))

    # Up to 3 distinct tier/format attempts to beat HTTP 403 / expired edges
    for attempt in range(3):
        stream_info = resolve_audio_stream_info(
            video_id,
            force=(force_refresh or attempt > 0),
            exclude_tiers=excluded_tiers,
            exclude_format_ids=excluded_formats,
        )
        if not stream_info:
            break

        try:
            upstream = open_upstream(stream_info)
            if upstream.status_code < 400:
                content_type = _infer_audio_mime(stream_info.get('ext'), upstream.headers.get('Content-Type'))
                content_range = upstream.headers.get('Content-Range')
                content_length = upstream.headers.get('Content-Length')
                accept_ranges = upstream.headers.get('Accept-Ranges', 'bytes')

                headers = {
                    'Content-Type': content_type,
                    'Accept-Ranges': accept_ranges,
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Headers': 'Range',
                    'Cache-Control': 'no-cache',
                    'X-Etsuko-Tier': stream_info.get('tier', ''),
                    'X-Etsuko-Format': str(stream_info.get('formatId', '')),
                }
                if content_range:
                    headers['Content-Range'] = content_range
                if content_length:
                    headers['Content-Length'] = content_length

                def body_generator(resp_obj=upstream):
                    try:
                        for chunk in resp_obj.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                yield chunk
                    except Exception:
                        pass
                    finally:
                        try:
                            resp_obj.close()
                        except Exception:
                            pass

                return HTTPResponse(status=upstream.status_code, body=body_generator(), headers=headers)

            status_code = upstream.status_code
            try:
                upstream.close()
            except Exception:
                pass
            print(f"[Etsuko] Stream HTTP {status_code} for {video_id} (tier={stream_info.get('tier')}, fmt={stream_info.get('formatId')}), rotating...")
            STREAM_CACHE.pop(video_id, None)
            if attempt == 0 and stream_info.get('formatId'):
                # First rotation: try alternate format or client tier
                excluded_formats.add(str(stream_info.get('formatId')))
            if attempt >= 1 and stream_info.get('tier'):
                excluded_tiers.add(stream_info.get('tier'))
        except Exception as e:
            print(f"[Etsuko] Proxy attempt {attempt+1} error for {video_id}: {e}")
            STREAM_CACHE.pop(video_id, None)
            if stream_info.get('tier'):
                excluded_tiers.add(stream_info.get('tier'))

    # Final fallback: HLS m3u8 piped via local ffmpeg if installed
    hls_info = resolve_audio_stream_info(video_id, force=True, allow_hls=True)
    if hls_info and 'm3u8' in (hls_info.get('protocol') or ''):
        piped = _ffmpeg_pipe_stream(hls_info['url'], hls_info.get('headers'))
        if piped is not None:
            print(f"[Etsuko] Serving {video_id} via ffmpeg HLS fallback")
            return piped

    return HTTPResponse(status=502, body="Unable to stream track after fallback rotation")

@app.route('/api/album/<browse_id>', method=['GET'])
def get_album_details(browse_id):
    if not ytmusic:
        return HTTPResponse(status=500, body=json.dumps({"error": "YTMusic not initialized"}))
    try:
        album_data = ytmusic.get_album(browse_id)
        if not album_data:
            return HTTPResponse(status=404, body=json.dumps({"error": "Album not found"}))

        album_cover = clean_thumbnail(album_data.get('thumbnails', []))
        artists_str = ", ".join([a['name'] for a in album_data.get('artists', [{'name': 'Unknown Artist'}])])
        album_title = album_data.get('title', 'Unknown Album')
        year = album_data.get('year', '')

        tracks = []
        for t in album_data.get('tracks', []):
            vid = t.get('videoId')
            if not vid:
                continue
            track_artists = ", ".join([a['name'] for a in t.get('artists', [{'name': artists_str}])])
            track_thumb = clean_thumbnail(t.get('thumbnails', [])) if t.get('thumbnails') else album_cover
            tracks.append({
                "videoId": vid,
                "title": t.get('title', 'Unknown Track'),
                "artist": track_artists,
                "album": album_title,
                "duration": t.get('duration', '3:30'),
                "thumbnail": track_thumb,
                "isLiked": db.is_liked(vid)
            })

        return {
            "browseId": browse_id,
            "title": album_title,
            "artist": artists_str,
            "year": year,
            "thumbnail": album_cover,
            "tracks": tracks
        }
    except Exception as e:
        print(f"[Etsuko] Error fetching album {browse_id}: {e}")
        return HTTPResponse(status=500, body=json.dumps({"error": str(e)}))

def fetch_ml_radio(video_id):
    try:
        res = requests.post(
            'https://music.youtube.com/youtubei/v1/next',
            json={
                'context': {'client': {'clientName': 'WEB_REMIX', 'clientVersion': '1.20260928.01.00', 'hl': 'en'}},
                'playlistId': f'RDAMVM{video_id}',
                'videoId': video_id,
                'enablePersistentPlaylistPanel': True,
                'isAudioOnly': True
            },
            headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'},
            timeout=6
        )
        if res.status_code == 200:
            data = res.json()
            panel = data.get('contents', {}).get('singleColumnMusicWatchNextResultsRenderer', {}).get('tabbedRenderer', {}).get('watchNextTabbedResultsRenderer', {}).get('tabs', [{}])[0].get('tabRenderer', {}).get('content', {}).get('musicQueueRenderer', {}).get('content', {}).get('playlistPanelRenderer', {})
            items = panel.get('contents', [])
            tracks = []
            for item in items:
                v = item.get('playlistPanelVideoRenderer', {})
                vid = v.get('videoId')
                if not vid or vid == video_id:
                    continue
                title = v.get('title', {}).get('runs', [{}])[0].get('text', 'Unknown')
                artist = ''.join(r.get('text', '') for r in v.get('longBylineText', {}).get('runs', [])).split('•')[0].strip() or 'Unknown'
                duration = v.get('lengthText', {}).get('runs', [{}])[0].get('text', '3:30')
                thumbs = v.get('thumbnail', {}).get('thumbnails', [])
                thumb = thumbs[-1].get('url') if thumbs else f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg'
                if '=' in thumb:
                    thumb = thumb.split('=')[0] + '=w544-h544-l90-rj'
                tracks.append({
                    'videoId': vid,
                    'title': title,
                    'artist': artist,
                    'duration': duration,
                    'thumbnail': thumb,
                    'isLiked': db.is_liked(vid)
                })
            return tracks
    except Exception as e:
        print(f"[Etsuko] ML Radio fetch notice: {e}")
    return []

@app.route('/api/radio/<video_id>', method=['GET'])
def get_radio(video_id):
    # 1. Primary: YouTube ML Radio (RDAMVM) - official machine learning queue
    ml_tracks = fetch_ml_radio(video_id)
    if ml_tracks and len(ml_tracks) > 0:
        return {"tracks": ml_tracks}

    # 2. Fallback: ytmusicapi watch playlist
    try:
        if ytmusic:
            watch_playlist = ytmusic.get_watch_playlist(videoId=video_id, limit=20)
            tracks = []
            for track in watch_playlist.get('tracks', []):
                tid = track.get('videoId')
                if not tid or tid == video_id:
                    continue
                artists = ", ".join([a['name'] for a in track.get('artists', [{'name': 'Unknown'}])])
                tracks.append({
                    "videoId": tid,
                    "title": track.get('title', 'Unknown Track'),
                    "artist": artists,
                    "duration": track.get('length', '3:00'),
                    "thumbnail": clean_thumbnail(track.get('thumbnail', [])),
                    "isLiked": db.is_liked(tid)
                })
            return {"tracks": tracks}
    except Exception as e:
        print(f"[Etsuko] Radio fallback error: {e}")
    return {"tracks": []}

@app.route('/api/lyrics/<video_id>', method=['GET'])
def get_lyrics(video_id):
    title = request.query.get('title', '')
    artist = request.query.get('artist', '')

    # 1. Try LRCLIB for synced lyrics
    if title:
        try:
            params_dict = {"track_name": title}
            if artist and artist != 'Unknown Artist':
                params_dict["artist_name"] = artist
            params = urllib.parse.urlencode(params_dict)
            lrclib_url = f"https://lrclib.net/api/get?{params}"
            req = urllib.request.Request(lrclib_url, headers={'User-Agent': 'EtsukoMusicPlayer/1.0'})
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                synced = data.get('syncedLyrics')
                plain = data.get('plainLyrics')
                if synced or plain:
                    return {
                        "synced": synced,
                        "plain": plain,
                        "source": "LRCLIB"
                    }
        except Exception:
            pass

    # 2. Try YouTube Music lyrics (only when video_id looks like a real 11-char YouTube ID)
    import re
    if ytmusic and video_id and re.match(r'^[A-Za-z0-9_-]{11}$', str(video_id)):
        try:
            watch_data = ytmusic.get_watch_playlist(videoId=video_id)
            lyrics_browse_id = watch_data.get('lyrics')
            if lyrics_browse_id:
                lyrics_data = ytmusic.get_lyrics(lyrics_browse_id)
                if lyrics_data and lyrics_data.get('lyrics'):
                    return {
                        "synced": None,
                        "plain": lyrics_data.get('lyrics'),
                        "source": "YouTube Music"
                    }
        except Exception as e:
            print(f"[Etsuko] Lyrics notice ({video_id}): {e}")

    return {"synced": None, "plain": "No lyrics found for this track.", "source": "None"}

# --- Offline Downloads Subsystem ---
@app.route('/api/download/track', method=['POST', 'OPTIONS'])
def download_track():
    if request.method == 'OPTIONS':
        return {}
    data = request.json or {}
    video_id = data.get('videoId')
    if not video_id:
        return HTTPResponse(status=400, body=json.dumps({"error": "Missing videoId"}))

    local_path = os.path.join(DOWNLOADS_DIR, f"{video_id}.m4a")
    if os.path.exists(local_path) and os.path.getsize(local_path) > 10000:
        db.save_downloaded_track(data, local_path)
        return {"success": True, "alreadyDownloaded": True, "localPath": local_path}

    def do_download():
        try:
            stream_url = resolve_audio_stream(video_id)
            if not stream_url:
                print(f"[Etsuko] Download failed: could not resolve stream for {video_id}")
                return
            r = requests.get(stream_url, stream=True, timeout=25)
            if r.status_code == 200:
                tmp_path = local_path + ".tmp"
                with open(tmp_path, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=128 * 1024):
                        if chunk:
                            f.write(chunk)
                if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 10000:
                    if os.path.exists(local_path):
                        try: os.remove(local_path)
                        except: pass
                    os.rename(tmp_path, local_path)
                    db.save_downloaded_track(data, local_path)
                    print(f"[Etsuko] Successfully saved track offline: {data.get('title')}")
        except Exception as e:
            print(f"[Etsuko] Download error for {video_id}: {e}")

    threading.Thread(target=do_download, daemon=True).start()
    return {"success": True, "message": "Download initiated"}

@app.route('/api/download/tracks', method=['GET'])
def get_downloads():
    tracks = db.get_downloaded_tracks()
    return {"tracks": tracks}

@app.route('/api/download/status/<video_id>', method=['GET'])
def check_download_status(video_id):
    local_path = os.path.join(DOWNLOADS_DIR, f"{video_id}.m4a")
    downloaded = os.path.exists(local_path) and os.path.getsize(local_path) > 10000
    if downloaded and not db.is_downloaded(video_id):
        db.save_downloaded_track({"videoId": video_id}, local_path)
    return {"downloaded": downloaded, "isDownloaded": downloaded}

@app.route('/api/download/delete/<video_id>', method=['DELETE', 'POST', 'OPTIONS'])
def delete_download(video_id):
    if request.method == 'OPTIONS':
        return {}
    local_path = os.path.join(DOWNLOADS_DIR, f"{video_id}.m4a")
    if os.path.exists(local_path):
        try:
            os.remove(local_path)
        except Exception as e:
            print(f"[Etsuko] File delete error: {e}")
    db.delete_downloaded_track(video_id)
    return {"success": True}

# --- Background Stream Prefetcher ---
@app.route('/api/prefetch_stream/<video_id>', method=['GET', 'OPTIONS'])
def prefetch_audio_stream(video_id):
    if request.method == 'OPTIONS':
        return {}
    def _worker():
        try:
            resolve_audio_stream(video_id)
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "prefetching"}

# --- Native Windows System Master Volume Synchronization ---
def get_windows_system_volume():
    try:
        import ctypes
        from ctypes import wintypes, POINTER, Structure, c_void_p, c_float, byref, cast
        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        class GUID(Structure):
            _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD), ('Data4', wintypes.BYTE * 8)]
        CLSID_MMDevEnum = GUID(0xBCDE0395, 0xE52F, 0x467C, (wintypes.BYTE * 8)(0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E))
        IID_IMMDevEnum = GUID(0xA95664D2, 0x9614, 0x4F35, (wintypes.BYTE * 8)(0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6))
        IID_IAudioEndpointVolume = GUID(0x5CDF2C82, 0x841E, 0x4546, (wintypes.BYTE * 8)(0x97, 0x22, 0x0C, 0xF7, 0x40, 0x78, 0x22, 0x9A))

        enum_ptr = c_void_p()
        ole32.CoCreateInstance(byref(CLSID_MMDevEnum), None, 1, byref(IID_IMMDevEnum), byref(enum_ptr))
        vtable = cast(cast(enum_ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
        GetDefaultAudioEndpoint = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, wintypes.DWORD, wintypes.DWORD, POINTER(c_void_p))(vtable[4])
        dev_ptr = c_void_p()
        GetDefaultAudioEndpoint(enum_ptr, 0, 0, byref(dev_ptr))
        dev_vtable = cast(cast(dev_ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
        Activate = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, POINTER(GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p))(dev_vtable[3])
        vol_ptr = c_void_p()
        Activate(dev_ptr, byref(IID_IAudioEndpointVolume), 1, None, byref(vol_ptr))
        vol_vtable = cast(cast(vol_ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
        GetMasterVolumeLevelScalar = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, POINTER(c_float))(vol_vtable[9])
        GetMute = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, POINTER(wintypes.BOOL))(vol_vtable[14])
        vol = c_float()
        mute = wintypes.BOOL()
        GetMasterVolumeLevelScalar(vol_ptr, byref(vol))
        GetMute(vol_ptr, byref(mute))
        return {"volume": float(vol.value), "muted": bool(mute.value)}
    except Exception as e:
        return {"volume": 0.75, "muted": False}

def set_windows_system_volume(vol_scalar=None, mute=None):
    try:
        import ctypes
        from ctypes import wintypes, POINTER, Structure, c_void_p, c_float, byref, cast
        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        class GUID(Structure):
            _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD), ('Data4', wintypes.BYTE * 8)]
        CLSID_MMDevEnum = GUID(0xBCDE0395, 0xE52F, 0x467C, (wintypes.BYTE * 8)(0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E))
        IID_IMMDevEnum = GUID(0xA95664D2, 0x9614, 0x4F35, (wintypes.BYTE * 8)(0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6))
        IID_IAudioEndpointVolume = GUID(0x5CDF2C82, 0x841E, 0x4546, (wintypes.BYTE * 8)(0x97, 0x22, 0x0C, 0xF7, 0x40, 0x78, 0x22, 0x9A))

        enum_ptr = c_void_p()
        ole32.CoCreateInstance(byref(CLSID_MMDevEnum), None, 1, byref(IID_IMMDevEnum), byref(enum_ptr))
        vtable = cast(cast(enum_ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
        GetDefaultAudioEndpoint = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, wintypes.DWORD, wintypes.DWORD, POINTER(c_void_p))(vtable[4])
        dev_ptr = c_void_p()
        GetDefaultAudioEndpoint(enum_ptr, 0, 0, byref(dev_ptr))
        dev_vtable = cast(cast(dev_ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))
        Activate = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, POINTER(GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p))(dev_vtable[3])
        vol_ptr = c_void_p()
        Activate(dev_ptr, byref(IID_IAudioEndpointVolume), 1, None, byref(vol_ptr))
        vol_vtable = cast(cast(vol_ptr, POINTER(c_void_p)).contents, POINTER(c_void_p))

        if vol_scalar is not None:
            SetMasterVolumeLevelScalar = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, c_float, c_void_p)(vol_vtable[7])
            SetMasterVolumeLevelScalar(vol_ptr, c_float(max(0.0, min(1.0, float(vol_scalar)))), None)
        if mute is not None:
            SetMute = ctypes.WINFUNCTYPE(ctypes.c_long, c_void_p, wintypes.BOOL, c_void_p)(vol_vtable[13])
            SetMute(vol_ptr, wintypes.BOOL(bool(mute)), None)
        return True
    except Exception as e:
        return False

@app.route('/api/system/volume', method=['GET', 'POST', 'OPTIONS'])
def system_volume_endpoint():
    if request.method == 'OPTIONS':
        return {}
    if request.method == 'POST':
        data = request.json or {}
        vol = data.get('volume')
        muted = data.get('muted')
        set_windows_system_volume(vol, muted)
        return {"success": True}
    return get_windows_system_volume()

@app.route('/api/library/like', method=['POST', 'OPTIONS'])
def toggle_like():
    if request.method == 'OPTIONS':
        return {}
    track = request.json
    liked = db.toggle_like(track)
    return {"liked": liked}

@app.route('/api/library/unlike', method=['POST', 'OPTIONS'])
def unlike_track():
    if request.method == 'OPTIONS':
        return {}
    data = request.json
    video_id = data.get("videoId") or data.get("video_id")
    if video_id:
        db.remove_like(video_id)
    return {"success": True}

@app.route('/api/library/likes', method=['GET'])
def get_likes():
    return {"tracks": db.get_liked_songs()}

@app.route('/api/library/likes/clear', method=['POST', 'OPTIONS'])
def clear_all_likes():
    if request.method == 'OPTIONS':
        return {}
    db.clear_liked_songs()
    return {"success": True}

@app.route('/api/library/playlist/<playlist_id:int>/clear', method=['POST', 'OPTIONS'])
def clear_single_playlist(playlist_id):
    if request.method == 'OPTIONS':
        return {}
    db.clear_playlist_tracks(playlist_id)
    return {"success": True}

@app.route('/api/library/playlists', method=['GET', 'POST', 'OPTIONS'])
def handle_playlists():
    if request.method == 'OPTIONS':
        return {}
    if request.method == 'POST':
        data = request.json
        name = data.get('name', 'My Playlist').strip()
        desc = data.get('description', '')
        cover = data.get('cover', '')
        pid = db.create_playlist(name, desc, cover)
        return {"id": pid, "name": name, "success": pid is not None}
    return {"playlists": db.get_playlists()}

@app.route('/api/library/playlist/<playlist_id:int>', method=['GET', 'DELETE', 'OPTIONS'])
def handle_single_playlist(playlist_id):
    if request.method == 'OPTIONS':
        return {}
    if request.method == 'DELETE':
        db.delete_playlist(playlist_id)
        return {"success": True}
    tracks = db.get_playlist_tracks(playlist_id)
    return {"tracks": tracks}

@app.route('/api/library/playlist/<playlist_id:int>/add', method=['POST', 'OPTIONS'])
def add_to_playlist(playlist_id):
    if request.method == 'OPTIONS':
        return {}
    track = request.json
    added = db.add_track_to_playlist(playlist_id, track)
    return {"success": added}

@app.route('/api/library/playlist/<playlist_id:int>/track/<video_id>', method=['DELETE', 'OPTIONS'])
def remove_track_from_playlist(playlist_id, video_id):
    if request.method == 'OPTIONS':
        return {}
    db.remove_track_from_playlist(playlist_id, video_id)
    return {"success": True}

@app.route('/api/profile', method=['GET', 'POST', 'OPTIONS'])
def handle_profile():
    if request.method == 'OPTIONS':
        return {}
    if request.method == 'POST':
        data = request.json or {}
        name = data.get('name', '').strip()
        bio = data.get('bio', '').strip()
        avatar = data.get('avatar', 'assets/default_user.png')
        if not avatar or avatar == 'assets/logo.png':
            avatar = 'assets/default_user.png'
        db.update_profile(name, bio, avatar)
        return {"success": True, "profile": {"name": name, "bio": bio, "avatar": avatar}}
    return {"profile": db.get_profile()}

@app.route('/api/library/history', method=['GET', 'POST', 'OPTIONS'])
def handle_history():
    if request.method == 'OPTIONS':
        return {}
    if request.method == 'POST':
        track = request.json
        db.record_history(track)
        return {"success": True}
    return {"history": db.get_recent_unique(limit=60)}

@app.route('/api/version', method=['GET'])
def get_version():
    return {"version": APP_VERSION}

@app.route('/api/update/check', method=['GET'])
def check_for_updates():
    try:
        r = requests.get(UPDATE_BEACON_URL, headers={'User-Agent': f'Etsuko-App/{APP_VERSION}'}, timeout=8)
        r.raise_for_status()
        remote = r.json()
        remote_ver = str(remote.get('version', '')).strip()

        def parse_ver(v):
            parts = []
            for x in v.replace('v', '').split('.'):
                clean = ''.join(c for c in x if c.isdigit())
                if clean:
                    parts.append(int(clean))
            return parts

        cur_parts = parse_ver(APP_VERSION)
        rem_parts = parse_ver(remote_ver)
        is_newer = rem_parts > cur_parts

        return {
            "updateAvailable": is_newer,
            "currentVersion": APP_VERSION,
            "latestVersion": remote_ver,
            "downloadUrl": remote.get('download_url'),
            "portableUrl": remote.get('download_url_standalone') or remote.get('portable_url'),
            "changelog": remote.get('changelog', '')
        }
    except Exception as e:
        return {"updateAvailable": False, "currentVersion": APP_VERSION, "error": str(e)}

UPDATE_STATE = {
    "status": "idle",
    "percent": 0.0,
    "downloaded_bytes": 0,
    "total_bytes": 0,
    "speed_mbps": 0.0,
    "error": None
}
UPDATE_CANCEL_FLAG = False

@app.route('/api/update/status', method=['GET'])
def get_update_status():
    return UPDATE_STATE

@app.route('/api/update/cancel', method=['POST', 'OPTIONS'])
def cancel_update():
    global UPDATE_CANCEL_FLAG
    if request.method == 'OPTIONS':
        return {}
    UPDATE_CANCEL_FLAG = True
    UPDATE_STATE["status"] = "idle"
    return {"success": True}

@app.route('/api/update/install', method=['POST', 'OPTIONS'])
def perform_update():
    global UPDATE_CANCEL_FLAG
    if request.method == 'OPTIONS':
        return {}
    try:
        data = request.json or {}
        download_url = data.get('downloadUrl')
        if not download_url:
            return HTTPResponse(status=400, body=json.dumps({"error": "No download URL provided"}))

        if UPDATE_STATE["status"] == "downloading":
            return {"success": True, "message": "Already downloading"}

        UPDATE_CANCEL_FLAG = False
        UPDATE_STATE["status"] = "downloading"
        UPDATE_STATE["percent"] = 0.0
        UPDATE_STATE["downloaded_bytes"] = 0
        UPDATE_STATE["total_bytes"] = 0
        UPDATE_STATE["speed_mbps"] = 0.0
        UPDATE_STATE["error"] = None

        def download_and_install():
            global UPDATE_CANCEL_FLAG
            import tempfile, subprocess
            try:
                temp_dir = tempfile.gettempdir()
                dest_exe = os.path.join(temp_dir, "Etsuko_Update_Setup.exe")
                
                # High-speed streaming download using requests with IPv4 connection
                r = requests.get(
                    download_url,
                    stream=True,
                    timeout=20,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
                )
                r.raise_for_status()

                total_bytes = int(r.headers.get('content-length') or 0)
                UPDATE_STATE["total_bytes"] = total_bytes
                downloaded = 0
                start_time = time.time()
                last_calc_time = start_time
                last_calc_bytes = 0

                chunk_size = 128 * 1024
                with open(dest_exe, 'wb') as out_file:
                    for chunk in r.iter_content(chunk_size=chunk_size):
                        if UPDATE_CANCEL_FLAG:
                            UPDATE_STATE["status"] = "idle"
                            return
                        if chunk:
                            out_file.write(chunk)
                            downloaded += len(chunk)
                            UPDATE_STATE["downloaded_bytes"] = downloaded
                            
                            now = time.time()
                            if total_bytes > 0:
                                UPDATE_STATE["percent"] = round((downloaded / total_bytes) * 100, 1)
                            
                            if now - last_calc_time >= 0.2:
                                elapsed = now - last_calc_time
                                bytes_diff = downloaded - last_calc_bytes
                                speed_mb = (bytes_diff / (1024 * 1024)) / (elapsed if elapsed > 0 else 1)
                                UPDATE_STATE["speed_mbps"] = round(speed_mb, 2)
                                last_calc_time = now
                                last_calc_bytes = downloaded

                UPDATE_STATE["percent"] = 100.0
                UPDATE_STATE["status"] = "installing"
                time.sleep(0.5)

                installed_dir = os.path.expandvars(r"%LOCALAPPDATA%\Programs\etsuko-music")
                target_exe = os.path.join(installed_dir, "etsuko-music.exe")
                current_exe = os.path.abspath(sys.executable)
                bat_path = os.path.join(temp_dir, "etsuko_music_updater.bat")
                
                bat_content = f"""@echo off
timeout /t 1 /nobreak >nul
taskkill /F /IM etsuko-music.exe >nul 2>&1
timeout /t 1 /nobreak >nul
start "" /wait "{dest_exe}" /SILENT /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS
if exist "{current_exe}" (
    copy /y "{target_exe}" "{current_exe}" >nul 2>&1
    start "" "{current_exe}"
) else (
    start "" "{target_exe}"
)
del "%~f0"
"""
                with open(bat_path, "w", encoding="utf-8") as bf:
                    bf.write(bat_content)

                DETACHED_PROCESS = 0x00000008
                CREATE_NEW_PROCESS_GROUP = 0x00000200
                try:
                    subprocess.Popen(
                        ["cmd.exe", "/c", bat_path],
                        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                        close_fds=True
                    )
                except Exception:
                    subprocess.Popen(["cmd.exe", "/c", bat_path])

                time.sleep(1.2)
                os._exit(0)
            except Exception as e:
                print(f"[Etsuko] Update error: {e}")
                UPDATE_STATE["status"] = "error"
                UPDATE_STATE["error"] = str(e)

        threading.Thread(target=download_and_install, daemon=True).start()
        return {"success": True, "message": "Download started"}
    except Exception as e:
        UPDATE_STATE["status"] = "error"
        UPDATE_STATE["error"] = str(e)
        return HTTPResponse(status=500, body=json.dumps({"error": str(e)}))


# Serve static frontend files
if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
    FRONTEND_DIR = os.path.join(sys._MEIPASS, "frontend")
else:
    FRONTEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend"))

@app.route('/')
def serve_index():
    return static_file('index.html', root=FRONTEND_DIR)

@app.route('/<filepath:path>')
def serve_static(filepath):
    return static_file(filepath, root=FRONTEND_DIR)

from bottle import ServerAdapter
from wsgiref.simple_server import make_server, WSGIRequestHandler, WSGIServer
from socketserver import ThreadingMixIn

class ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True

class QuietWSGIRequestHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass

class ThreadedWSGIServerAdapter(ServerAdapter):
    def run(self, handler):
        server = make_server(self.host, self.port, handler,
                             server_class=ThreadedWSGIServer,
                             handler_class=QuietWSGIRequestHandler)
        server.serve_forever()

def start_server(host='127.0.0.1', port=52331):
    print(f"[Etsuko] Starting concurrent multi-threaded backend streaming server on http://{host}:{port}")
    try:
        app.run(host=host, port=port, server=ThreadedWSGIServerAdapter, quiet=True)
    except Exception as e:
        print(f"[Etsuko] Threaded server fallback: {e}")
        app.run(host=host, port=port, quiet=True, debug=False)

if __name__ == '__main__':
    start_server()
