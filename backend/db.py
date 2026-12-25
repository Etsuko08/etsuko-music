import sqlite3
import os
import time

DB_PATH = os.path.join(os.path.expanduser("~"), ".etsuko", "etsuko.db")

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS liked_songs (
        video_id TEXT PRIMARY KEY,
        title TEXT,
        artist TEXT,
        album TEXT,
        duration TEXT,
        thumbnail TEXT,
        added_at INTEGER
    )
    """)
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS playlists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE,
        description TEXT,
        cover TEXT,
        created_at INTEGER
    )
    """)
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS playlist_tracks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        playlist_id INTEGER,
        video_id TEXT,
        title TEXT,
        artist TEXT,
        album TEXT,
        duration TEXT,
        thumbnail TEXT,
        added_at INTEGER,
        FOREIGN KEY(playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
    )
    """)

    # Safe column migration for existing user databases
    try:
        cursor.execute("ALTER TABLE playlists ADD COLUMN cover TEXT")
    except Exception:
        pass
    
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        video_id TEXT,
        title TEXT,
        artist TEXT,
        album TEXT,
        duration TEXT,
        thumbnail TEXT,
        played_at INTEGER
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS user_profile (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        name TEXT,
        bio TEXT,
        avatar TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS downloaded_tracks (
        video_id TEXT PRIMARY KEY,
        title TEXT,
        artist TEXT,
        album TEXT,
        duration TEXT,
        thumbnail TEXT,
        local_path TEXT,
        downloaded_at INTEGER
    )
    """)

    # Seed default user profile if empty
    cursor.execute("SELECT id FROM user_profile WHERE id = 1")
    if not cursor.fetchone():
        cursor.execute("""
        INSERT INTO user_profile (id, name, bio, avatar)
        VALUES (1, '', '', 'assets/default_user.png')
        """)

    conn.commit()
    conn.close()

def get_connection():
    return sqlite3.connect(DB_PATH)

def toggle_like(track):
    conn = get_connection()
    c = conn.cursor()
    video_id = track.get("videoId") or track.get("video_id")
    c.execute("SELECT video_id FROM liked_songs WHERE video_id = ?", (video_id,))
    row = c.fetchone()
    if row:
        c.execute("DELETE FROM liked_songs WHERE video_id = ?", (video_id,))
        liked = False
    else:
        c.execute("""
        INSERT INTO liked_songs (video_id, title, artist, album, duration, thumbnail, added_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            video_id,
            track.get("title", "Unknown"),
            track.get("artist", "Unknown"),
            track.get("album", ""),
            track.get("duration", "0:00"),
            track.get("thumbnail", ""),
            int(time.time())
        ))
        liked = True
    conn.commit()
    conn.close()
    return liked

def remove_like(video_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM liked_songs WHERE video_id = ?", (video_id,))
    conn.commit()
    conn.close()
    return True

def clear_liked_songs():
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM liked_songs")
    conn.commit()
    conn.close()
    return True

def clear_playlist_tracks(playlist_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
    conn.commit()
    conn.close()
    return True

def get_liked_songs():
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT video_id, title, artist, album, duration, thumbnail, added_at FROM liked_songs ORDER BY added_at DESC")
    rows = c.fetchall()
    conn.close()
    return [{
        "videoId": r[0],
        "title": r[1],
        "artist": r[2],
        "album": r[3],
        "duration": r[4],
        "thumbnail": r[5],
        "addedAt": r[6],
        "isLiked": True
    } for r in rows]

def is_liked(video_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT 1 FROM liked_songs WHERE video_id = ?", (video_id,))
    row = c.fetchone()
    conn.close()
    return bool(row)

def create_playlist(name, description="", cover=""):
    conn = get_connection()
    c = conn.cursor()
    try:
        c.execute("INSERT INTO playlists (name, description, cover, created_at) VALUES (?, ?, ?, ?)", (name, description, cover, int(time.time())))
        pid = c.lastrowid
        conn.commit()
        return pid
    except sqlite3.IntegrityError:
        return None
    finally:
        conn.close()

def delete_playlist(playlist_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
    c.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
    conn.commit()
    conn.close()
    return True

def get_playlists():
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
    SELECT p.id, p.name, p.description, p.cover, COUNT(pt.id) as track_count
    FROM playlists p
    LEFT JOIN playlist_tracks pt ON p.id = pt.playlist_id
    GROUP BY p.id
    ORDER BY p.created_at DESC
    """)
    rows = c.fetchall()
    conn.close()
    return [{
        "id": r[0],
        "name": r[1],
        "description": r[2],
        "cover": r[3] or "",
        "trackCount": r[4]
    } for r in rows]

def add_track_to_playlist(playlist_id, track):
    conn = get_connection()
    c = conn.cursor()
    video_id = track.get("videoId") or track.get("video_id")
    # Check if already in playlist
    c.execute("SELECT id FROM playlist_tracks WHERE playlist_id = ? AND video_id = ?", (playlist_id, video_id))
    if c.fetchone():
        conn.close()
        return False
    c.execute("""
    INSERT INTO playlist_tracks (playlist_id, video_id, title, artist, album, duration, thumbnail, added_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        playlist_id,
        video_id,
        track.get("title", "Unknown"),
        track.get("artist", "Unknown"),
        track.get("album", ""),
        track.get("duration", "0:00"),
        track.get("thumbnail", ""),
        int(time.time())
    ))
    conn.commit()
    conn.close()
    return True

def remove_track_from_playlist(playlist_id, video_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM playlist_tracks WHERE playlist_id = ? AND video_id = ?", (playlist_id, video_id))
    conn.commit()
    conn.close()
    return True

def get_playlist_tracks(playlist_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT video_id, title, artist, album, duration, thumbnail, added_at FROM playlist_tracks WHERE playlist_id = ? ORDER BY added_at ASC", (playlist_id,))
    rows = c.fetchall()
    conn.close()
    return [{
        "videoId": r[0],
        "title": r[1],
        "artist": r[2],
        "album": r[3],
        "duration": r[4],
        "thumbnail": r[5],
        "addedAt": r[6],
        "isLiked": is_liked(r[0])
    } for r in rows]

def get_profile():
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT name, bio, avatar FROM user_profile WHERE id = 1")
    row = c.fetchone()
    conn.close()
    if row:
        return {"name": row[0] or "", "bio": row[1] or "", "avatar": row[2] or "assets/default_user.png"}
    return {"name": "", "bio": "", "avatar": "assets/default_user.png"}

def update_profile(name, bio, avatar):
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
    INSERT INTO user_profile (id, name, bio, avatar)
    VALUES (1, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET name = excluded.name, bio = excluded.bio, avatar = excluded.avatar
    """, (name, bio, avatar))
    conn.commit()
    conn.close()
    return True

def record_history(track):
    conn = get_connection()
    c = conn.cursor()
    video_id = track.get("videoId") or track.get("video_id")
    c.execute("""
    INSERT INTO history (video_id, title, artist, album, duration, thumbnail, played_at)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        video_id,
        track.get("title", "Unknown"),
        track.get("artist", "Unknown"),
        track.get("album", ""),
        track.get("duration", "0:00"),
        track.get("thumbnail", ""),
        int(time.time())
    ))
    conn.commit()
    conn.close()

def get_history(limit=50):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT video_id, title, artist, album, duration, thumbnail, played_at FROM history ORDER BY played_at DESC LIMIT ?", (limit,))
    rows = c.fetchall()
    conn.close()
    return [{
        "videoId": r[0],
        "title": r[1],
        "artist": r[2],
        "album": r[3],
        "duration": r[4],
        "thumbnail": r[5],
        "playedAt": r[6],
        "isLiked": is_liked(r[0])
    } for r in rows]

def get_recent_unique(limit=40):
    """Deduplicated listening history ordered by latest play, with playCount."""
    conn = get_connection()
    c = conn.cursor()
    c.execute("""
    SELECT h.video_id, h.title, h.artist, h.album, h.duration, h.thumbnail,
           MAX(h.played_at) AS last_played, COUNT(*) AS play_count
    FROM history h
    WHERE h.video_id IS NOT NULL AND h.video_id != ''
    GROUP BY h.video_id
    ORDER BY last_played DESC
    LIMIT ?
    """, (limit,))
    rows = c.fetchall()
    liked_set = {r[0] for r in c.execute("SELECT video_id FROM liked_songs").fetchall()}
    conn.close()
    return [{
        "videoId": r[0],
        "title": r[1],
        "artist": r[2],
        "album": r[3] or "",
        "duration": r[4] or "3:30",
        "thumbnail": r[5] or f"https://i.ytimg.com/vi/{r[0]}/hqdefault.jpg",
        "playedAt": r[6],
        "playCount": r[7],
        "isLiked": r[0] in liked_set,
    } for r in rows]

def get_taste_profile(history_limit=80):
    """Build lightweight weighted taste summary from likes (3x) + history plays (1x)."""
    import re
    conn = get_connection()
    c = conn.cursor()
    likes_rows = c.execute(
        "SELECT video_id, title, artist, album, duration, thumbnail, added_at FROM liked_songs ORDER BY added_at DESC"
    ).fetchall()
    hist_rows = c.execute("""
        SELECT video_id, title, artist, album, duration, thumbnail, MAX(played_at), COUNT(*)
        FROM history
        WHERE video_id IS NOT NULL AND video_id != ''
        GROUP BY video_id
        ORDER BY MAX(played_at) DESC
        LIMIT ?
    """, (history_limit,)).fetchall()
    conn.close()

    liked_set = {r[0] for r in likes_rows}
    skip_words = (
        'lyrics', 'lyrical', 'official', 'records', 'studio', 'rewind', '7clouds',
        'vibe bird', 'gamer', 'lofi', 'slowed', 'reverb', 'music', 'channel', 'vevo',
        't-series', 'sony', 'zee music', 'yrf', 'saregama', 'tips', 'audio', 'video',
        'jhankar', 'unknown'
    )

    def extract_clean_artists(artist_str, title_str):
        out = []
        raw_parts = re.split(r'\s*(?:,|&|/|•|\||\band\b|\bfeat\.?\b|\bft\.?\b|\bx\b)\s*', str(artist_str or ''), flags=re.I)
        for p in raw_parts:
            clean = re.sub(r'\s*-\s*Topic$', '', p.strip(), flags=re.I)
            clean = clean.lstrip('@').strip()
            low = clean.lower()
            if len(clean) < 2 or len(clean) > 36:
                continue
            if any(sw in low for sw in skip_words):
                continue
            out.append(clean)
        # Fallback: inspect known artist pattern in title ("Song - Artist")
        if not out and title_str:
            known_match = re.search(
                r'(Atif Aslam|Rahat Fateh Ali Khan|Arijit Singh|Aditya Rikhari|Shreya Ghoshal|KK|Mohit Chauhan|Karan Aujla|Shubh|Diljit Dosanjh|Anuv Jain|The Weeknd|Sabrina Carpenter|Billie Eilish|Eminem|Drake|Travis Scott|SZA|Ed Sheeran|Taylor Swift|Kendrick Lamar|Post Malone|Dua Lipa|Arctic Monkeys|Linkin Park)',
                str(title_str),
                flags=re.I,
            )
            if known_match:
                out.append(known_match.group(1))
        return out

    artist_scores = {}
    artist_thumb = {}
    track_scores = {}
    tracks_by_id = {}

    for r in likes_rows:
        vid, title, artist, album, dur, thumb, ts = r
        t_obj = {
            "videoId": vid, "title": title, "artist": artist, "album": album or "",
            "duration": dur or "3:30", "thumbnail": thumb or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "isLiked": True, "score": 3, "lastAt": ts or 0
        }
        tracks_by_id[vid] = t_obj
        track_scores[vid] = track_scores.get(vid, 0) + 3
        for a in extract_clean_artists(artist, title):
            k = a.lower()
            artist_scores[k] = artist_scores.get(k, [a, 0])
            artist_scores[k][1] += 3
            artist_thumb.setdefault(k, t_obj["thumbnail"])

    for r in hist_rows:
        vid, title, artist, album, dur, thumb, ts, cnt = r
        if vid not in tracks_by_id:
            tracks_by_id[vid] = {
                "videoId": vid, "title": title, "artist": artist, "album": album or "",
                "duration": dur or "3:30", "thumbnail": thumb or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "isLiked": vid in liked_set, "score": cnt, "lastAt": ts or 0
            }
        else:
            tracks_by_id[vid]["score"] += cnt
            tracks_by_id[vid]["lastAt"] = max(tracks_by_id[vid]["lastAt"], ts or 0)
        track_scores[vid] = track_scores.get(vid, 0) + cnt
        for a in extract_clean_artists(artist, title):
            k = a.lower()
            artist_scores[k] = artist_scores.get(k, [a, 0])
            artist_scores[k][1] += min(cnt, 4)
            artist_thumb.setdefault(k, tracks_by_id[vid]["thumbnail"])

    top_artists = [
        {"name": val[0], "score": val[1], "thumbnail": artist_thumb.get(k, "")}
        for k, val in sorted(artist_scores.items(), key=lambda kv: kv[1][1], reverse=True)[:10]
    ]
    ranked_tracks = sorted(
        tracks_by_id.values(),
        key=lambda t: (t.get("score", 0), t.get("lastAt", 0)),
        reverse=True,
    )
    recent_tracks = [
        {
            "videoId": r[0], "title": r[1], "artist": r[2], "album": r[3] or "",
            "duration": r[4] or "3:30", "thumbnail": r[5] or f"https://i.ytimg.com/vi/{r[0]}/hqdefault.jpg",
            "playedAt": r[6], "playCount": r[7], "isLiked": r[0] in liked_set
        }
        for r in hist_rows
    ]
    liked_tracks = [
        {
            "videoId": r[0], "title": r[1], "artist": r[2], "album": r[3] or "",
            "duration": r[4] or "3:30", "thumbnail": r[5] or f"https://i.ytimg.com/vi/{r[0]}/hqdefault.jpg",
            "addedAt": r[6], "isLiked": True
        }
        for r in likes_rows
    ]

    return {
        "topArtists": top_artists,
        "rankedTracks": ranked_tracks[:20],
        "recentTracks": recent_tracks[:20],
        "likedTracks": liked_tracks[:30],
        "historyCount": len(hist_rows),
        "likesCount": len(likes_rows),
    }

def save_downloaded_track(track, local_path):
    conn = get_connection()
    c = conn.cursor()
    video_id = track.get("videoId") or track.get("video_id")
    c.execute("""
    INSERT OR REPLACE INTO downloaded_tracks (video_id, title, artist, album, duration, thumbnail, local_path, downloaded_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        video_id,
        track.get("title", "Unknown"),
        track.get("artist", "Unknown"),
        track.get("album", ""),
        track.get("duration", "0:00"),
        track.get("thumbnail", ""),
        local_path,
        int(time.time())
    ))
    conn.commit()
    conn.close()

def get_downloaded_tracks():
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT video_id, title, artist, album, duration, thumbnail, local_path, downloaded_at FROM downloaded_tracks ORDER BY downloaded_at DESC")
    rows = c.fetchall()
    conn.close()
    return [{
        "videoId": r[0],
        "title": r[1],
        "artist": r[2],
        "album": r[3],
        "duration": r[4],
        "thumbnail": r[5],
        "localPath": r[6],
        "downloadedAt": r[7],
        "isDownloaded": True,
        "isLiked": is_liked(r[0])
    } for r in rows]

def is_downloaded(video_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("SELECT 1 FROM downloaded_tracks WHERE video_id = ?", (video_id,))
    row = c.fetchone()
    conn.close()
    return bool(row)

def delete_downloaded_track(video_id):
    conn = get_connection()
    c = conn.cursor()
    c.execute("DELETE FROM downloaded_tracks WHERE video_id = ?", (video_id,))
    conn.commit()
    conn.close()
    return True

init_db()
