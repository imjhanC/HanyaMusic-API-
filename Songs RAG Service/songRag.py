"""Collect genre and description for a song the user is playing, store it, and recommend similar songs.

This module is not mounted on the API. Run test_song_rag.py to exercise it.
"""

import html
import os
import re
import sys
from typing import Optional

import requests
from sqlalchemy import text
from sqlalchemy.orm import Session

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from SQLconn import SessionLocal  # noqa: E402

_SKIP_TAGS = {
    "seen live",
    "favorites",
    "favourites",
    "favorite",
    "favourite",
    "all",
    "under 2000 listeners",
    "female vocalists",
    "male vocalists",
    "awesome",
    "beautiful",
    "love",
    "cool",
}


class SongRag:
    """Store a playing song's genre and description, then retrieve similar catalog songs."""

    LASTFM_URL = "http://ws.audioscrobbler.com/2.0/"

    def __init__(self):
        self.api_key = os.getenv("LASTFM_API_KEY")
        self.itunes_base = os.getenv("ITUNES_BASE_URL", "https://itunes.apple.com")

    def ensure_schema(self, db: Session) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS artists (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                image_url TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS albums (
                id SERIAL PRIMARY KEY,
                title VARCHAR(255) NOT NULL,
                artist_id INTEGER REFERENCES artists(id),
                cover_url TEXT,
                release_date DATE,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS genres (
                id SERIAL PRIMARY KEY,
                name VARCHAR(100) UNIQUE NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS songs (
                id SERIAL PRIMARY KEY,
                title VARCHAR(255) NOT NULL,
                album_id INTEGER REFERENCES albums(id),
                duration_seconds INTEGER,
                description TEXT,
                language VARCHAR(20),
                explicit BOOLEAN DEFAULT FALSE,
                cover_url TEXT,
                youtube_video_id VARCHAR(20),
                isrc VARCHAR(20),
                play_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS song_artists (
                song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
                artist_id INTEGER NOT NULL REFERENCES artists(id),
                role VARCHAR(20) DEFAULT 'primary',
                PRIMARY KEY (song_id, artist_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS song_genres (
                song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
                genre_id INTEGER NOT NULL REFERENCES genres(id),
                PRIMARY KEY (song_id, genre_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS song_audio (
                id SERIAL PRIMARY KEY,
                song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
                file_path TEXT NOT NULL,
                mime_type VARCHAR(50) DEFAULT 'audio/mpeg',
                bitrate_kbps INTEGER,
                file_size_bytes BIGINT,
                duration_seconds INTEGER
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS song_videos (
                id SERIAL PRIMARY KEY,
                song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
                file_path TEXT,
                youtube_video_id VARCHAR(20),
                thumbnail_url TEXT,
                duration_seconds INTEGER,
                kind VARCHAR(20) DEFAULT 'official'
            )
            """,
        ]
        for statement in statements:
            db.execute(text(statement))
        db.commit()

    def latest_playing_for_user(self, db: Session, user_id: int) -> Optional[dict]:
        """Latest playlist track for this user. That is the closest stored 'now playing' song."""
        row = db.execute(
            text("""
                SELECT pt.title, pt.artist, pt.video_id, pt.duration_seconds, pt.image_url
                FROM playlist_tracks pt
                JOIN playlists p ON p.id = pt.playlist_id
                WHERE p.user_id = :user_id
                ORDER BY pt.added_at DESC
                LIMIT 1
            """),
            {"user_id": user_id},
        ).fetchone()
        if row is None:
            return None
        return {
            "title": row.title,
            "artist": row.artist or "",
            "youtube_video_id": row.video_id,
            "duration_seconds": row.duration_seconds,
            "cover_url": row.image_url,
        }

    def ingest_playing(
        self,
        db: Session,
        title: str,
        artist: str,
        youtube_video_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        cover_url: Optional[str] = None,
        store_similar: int = 3,
    ) -> dict:
        """Look up genre and description, save the playing song, and save a few similar songs."""
        title = (title or "").strip()
        artist = (artist or "").strip()
        if not title or not artist:
            raise ValueError("title and artist are required")

        info = self.collect_info(title, artist)
        if duration_seconds:
            info["duration_seconds"] = duration_seconds
        if cover_url:
            info["cover_url"] = cover_url
        if youtube_video_id:
            info["youtube_video_id"] = youtube_video_id

        song_id = self._store_song(db, info, played=True)
        similar_ids = []
        for similar in self._similar_tracks(title, artist, store_similar):
            if similar["title"].lower() == title.lower() and similar["artist"].lower() == artist.lower():
                continue
            similar_info = self.collect_info(similar["title"], similar["artist"])
            similar_ids.append(self._store_song(db, similar_info, played=False))
        db.commit()
        stored = self._song_view(db, song_id)
        stored["similar_song_ids"] = similar_ids
        return stored

    def recommend(self, db: Session, song_id: int, limit: int = 5) -> list[dict]:
        """Retrieve other stored songs that share genres with this one."""
        rows = db.execute(
            text("""
                SELECT s.id, s.title, s.description, s.youtube_video_id, s.cover_url,
                       COUNT(*) AS shared_genres
                FROM songs s
                JOIN song_genres sg ON sg.song_id = s.id
                JOIN genres g ON g.id = sg.genre_id
                WHERE s.id <> :song_id
                  AND g.id IN (SELECT genre_id FROM song_genres WHERE song_id = :song_id)
                GROUP BY s.id
                ORDER BY shared_genres DESC, s.play_count DESC, s.title
                LIMIT :limit
            """),
            {"song_id": song_id, "limit": limit},
        ).fetchall()
        results = []
        for row in rows:
            view = self._song_view(db, row.id)
            view["shared_genres"] = row.shared_genres
            results.append(view)
        return results

    def collect_info(self, title: str, artist: str) -> dict:
        lastfm = self._lastfm_track(title, artist)
        itunes = self._itunes_song(title, artist)
        genres = []
        description = None
        album = None
        duration_seconds = None
        cover_url = None

        if lastfm and self._same_artist(lastfm.get("artist", ""), artist):
            genres.extend(lastfm.get("tags") or [])
            description = lastfm.get("description")
            album = lastfm.get("album")
            duration_seconds = lastfm.get("duration_seconds")

        if itunes:
            genre = itunes.get("genre")
            if genre and genre.lower() not in {item.lower() for item in genres}:
                genres.insert(0, genre)
            album = album or itunes.get("album")
            cover_url = itunes.get("cover_url")
            duration_seconds = duration_seconds or itunes.get("duration_seconds")

        genres = self._clean_genres(genres)
        if not description:
            genre_text = ", ".join(genres) if genres else "Unknown genre"
            album_text = f" Album: {album}." if album else ""
            description = f"{title} by {artist}. Genre: {genre_text}.{album_text}"

        return {
            "title": title,
            "artist": artist,
            "album": album,
            "genres": genres,
            "description": description.strip(),
            "duration_seconds": duration_seconds,
            "cover_url": cover_url,
            "youtube_video_id": None,
        }

    def _lastfm_track(self, title: str, artist: str) -> Optional[dict]:
        if not self.api_key:
            return None
        params = {
            "method": "track.getInfo",
            "api_key": self.api_key,
            "artist": artist,
            "track": title,
            "autocorrect": 1,
            "format": "json",
        }
        try:
            response = requests.get(self.LASTFM_URL, params=params, timeout=10)
            response.raise_for_status()
            track = response.json().get("track") or {}
        except requests.RequestException as exc:
            print(f"[SONG RAG] Last.fm lookup failed for {title} / {artist}: {exc}")
            return None
        if not track or track.get("name") is None:
            return None
        tags = []
        for tag in (track.get("toptags") or {}).get("tag") or []:
            name = (tag.get("name") or "").strip()
            if name:
                tags.append(name)
        wiki = (track.get("wiki") or {}).get("summary") or (track.get("wiki") or {}).get("content")
        duration_ms = track.get("duration")
        duration_seconds = None
        if str(duration_ms or "").isdigit() and int(duration_ms) > 0:
            duration_seconds = int(duration_ms) // 1000
        album = ((track.get("album") or {}).get("title") or "").strip() or None
        artist_name = track.get("artist")
        if isinstance(artist_name, dict):
            artist_name = artist_name.get("name")
        return {
            "artist": artist_name or "",
            "tags": tags,
            "description": self._plain_text(wiki),
            "album": album,
            "duration_seconds": duration_seconds,
        }

    def _similar_tracks(self, title: str, artist: str, limit: int) -> list[dict]:
        if not self.api_key or limit <= 0:
            return []
        params = {
            "method": "track.getSimilar",
            "api_key": self.api_key,
            "artist": artist,
            "track": title,
            "autocorrect": 1,
            "limit": limit,
            "format": "json",
        }
        try:
            response = requests.get(self.LASTFM_URL, params=params, timeout=10)
            response.raise_for_status()
            tracks = (response.json().get("similartracks") or {}).get("track") or []
        except requests.RequestException as exc:
            print(f"[SONG RAG] Last.fm similar lookup failed for {title} / {artist}: {exc}")
            return []
        if isinstance(tracks, dict):
            tracks = [tracks]
        results = []
        for track in tracks:
            name = (track.get("name") or "").strip()
            track_artist = track.get("artist")
            if isinstance(track_artist, dict):
                track_artist = track_artist.get("name")
            track_artist = (track_artist or "").strip()
            if name and track_artist:
                results.append({"title": name, "artist": track_artist})
        return results[:limit]

    def _itunes_song(self, title: str, artist: str) -> Optional[dict]:
        params = {
            "term": f"{title} {artist}",
            "entity": "song",
            "limit": 5,
        }
        try:
            response = requests.get(f"{self.itunes_base}/search", params=params, timeout=8)
            response.raise_for_status()
            results = response.json().get("results") or []
        except requests.RequestException as exc:
            print(f"[SONG RAG] iTunes lookup failed for {title} / {artist}: {exc}")
            return None
        title_key = title.lower().strip()
        artist_key = artist.lower().strip()
        chosen = None
        for item in results:
            item_title = (item.get("trackName") or "").lower()
            item_artist = (item.get("artistName") or "").lower()
            if title_key in item_title and artist_key in item_artist:
                chosen = item
                break
        if chosen is None and results:
            chosen = results[0]
        if not chosen:
            return None
        artwork = chosen.get("artworkUrl100")
        if artwork:
            artwork = artwork.replace("100x100bb", "600x600bb")
        duration_ms = chosen.get("trackTimeMillis")
        return {
            "genre": (chosen.get("primaryGenreName") or "").strip() or None,
            "album": (chosen.get("collectionName") or "").strip() or None,
            "cover_url": artwork,
            "duration_seconds": int(duration_ms) // 1000 if duration_ms else None,
        }

    def _store_song(self, db: Session, info: dict, played: bool) -> int:
        artist_id = self._upsert_artist(db, info["artist"])
        album_id = None
        if info.get("album"):
            album_id = self._upsert_album(db, info["album"], artist_id, info.get("cover_url"))
        song_id = self._find_song(db, info["title"], artist_id, info.get("youtube_video_id"))
        if song_id is None:
            song_id = db.execute(
                text("""
                    INSERT INTO songs (
                        title, album_id, duration_seconds, description, cover_url,
                        youtube_video_id, play_count
                    )
                    VALUES (
                        :title, :album_id, :duration_seconds, :description, :cover_url,
                        :youtube_video_id, :play_count
                    )
                    RETURNING id
                """),
                {
                    "title": info["title"],
                    "album_id": album_id,
                    "duration_seconds": info.get("duration_seconds"),
                    "description": info.get("description"),
                    "cover_url": info.get("cover_url"),
                    "youtube_video_id": info.get("youtube_video_id"),
                    "play_count": 1 if played else 0,
                },
            ).scalar()
        else:
            db.execute(
                text("""
                    UPDATE songs
                    SET description = COALESCE(:description, description),
                        duration_seconds = COALESCE(:duration_seconds, duration_seconds),
                        cover_url = COALESCE(:cover_url, cover_url),
                        album_id = COALESCE(:album_id, album_id),
                        youtube_video_id = COALESCE(:youtube_video_id, youtube_video_id),
                        play_count = play_count + :played,
                        updated_at = NOW()
                    WHERE id = :song_id
                """),
                {
                    "song_id": song_id,
                    "description": info.get("description"),
                    "duration_seconds": info.get("duration_seconds"),
                    "cover_url": info.get("cover_url"),
                    "album_id": album_id,
                    "youtube_video_id": info.get("youtube_video_id"),
                    "played": 1 if played else 0,
                },
            )
        db.execute(
            text("""
                INSERT INTO song_artists (song_id, artist_id, role)
                VALUES (:song_id, :artist_id, 'primary')
                ON CONFLICT (song_id, artist_id) DO NOTHING
            """),
            {"song_id": song_id, "artist_id": artist_id},
        )
        for genre in info.get("genres") or []:
            genre_id = self._upsert_genre(db, genre)
            db.execute(
                text("""
                    INSERT INTO song_genres (song_id, genre_id)
                    VALUES (:song_id, :genre_id)
                    ON CONFLICT DO NOTHING
                """),
                {"song_id": song_id, "genre_id": genre_id},
            )
        if info.get("youtube_video_id"):
            exists = db.execute(
                text("""
                    SELECT id FROM song_videos
                    WHERE song_id = :song_id AND youtube_video_id = :youtube_video_id
                """),
                {"song_id": song_id, "youtube_video_id": info["youtube_video_id"]},
            ).scalar()
            if exists is None:
                db.execute(
                    text("""
                        INSERT INTO song_videos (song_id, youtube_video_id, thumbnail_url, duration_seconds, kind)
                        VALUES (:song_id, :youtube_video_id, :thumbnail_url, :duration_seconds, 'official')
                    """),
                    {
                        "song_id": song_id,
                        "youtube_video_id": info["youtube_video_id"],
                        "thumbnail_url": info.get("cover_url"),
                        "duration_seconds": info.get("duration_seconds"),
                    },
                )
        return song_id

    def _song_view(self, db: Session, song_id: int) -> dict:
        song = db.execute(
            text("""
                SELECT s.id, s.title, s.description, s.duration_seconds, s.cover_url,
                       s.youtube_video_id, s.play_count, a.name AS artist
                FROM songs s
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                WHERE s.id = :song_id
            """),
            {"song_id": song_id},
        ).fetchone()
        genres = db.execute(
            text("""
                SELECT g.name
                FROM song_genres sg
                JOIN genres g ON g.id = sg.genre_id
                WHERE sg.song_id = :song_id
                ORDER BY g.name
            """),
            {"song_id": song_id},
        ).fetchall()
        return {
            "id": song.id,
            "title": song.title,
            "artist": song.artist,
            "description": song.description,
            "genres": [row.name for row in genres],
            "duration_seconds": song.duration_seconds,
            "cover_url": song.cover_url,
            "youtube_video_id": song.youtube_video_id,
            "play_count": song.play_count,
        }

    def _find_song(self, db: Session, title: str, artist_id: int, youtube_video_id: Optional[str]) -> Optional[int]:
        if youtube_video_id:
            found = db.execute(
                text("SELECT id FROM songs WHERE youtube_video_id = :youtube_video_id"),
                {"youtube_video_id": youtube_video_id},
            ).scalar()
            if found:
                return found
        return db.execute(
            text("""
                SELECT s.id
                FROM songs s
                JOIN song_artists sa ON sa.song_id = s.id
                WHERE lower(s.title) = lower(:title) AND sa.artist_id = :artist_id
                LIMIT 1
            """),
            {"title": title, "artist_id": artist_id},
        ).scalar()

    def _upsert_artist(self, db: Session, name: str) -> int:
        found = db.execute(
            text("SELECT id FROM artists WHERE lower(name) = lower(:name) LIMIT 1"),
            {"name": name},
        ).scalar()
        if found:
            return found
        return db.execute(
            text("INSERT INTO artists (name) VALUES (:name) RETURNING id"),
            {"name": name},
        ).scalar()

    def _upsert_album(self, db: Session, title: str, artist_id: int, cover_url: Optional[str]) -> int:
        found = db.execute(
            text("""
                SELECT id FROM albums
                WHERE lower(title) = lower(:title) AND artist_id = :artist_id
                LIMIT 1
            """),
            {"title": title, "artist_id": artist_id},
        ).scalar()
        if found:
            return found
        return db.execute(
            text("""
                INSERT INTO albums (title, artist_id, cover_url)
                VALUES (:title, :artist_id, :cover_url)
                RETURNING id
            """),
            {"title": title, "artist_id": artist_id, "cover_url": cover_url},
        ).scalar()

    def _upsert_genre(self, db: Session, name: str) -> int:
        found = db.execute(
            text("SELECT id FROM genres WHERE lower(name) = lower(:name) LIMIT 1"),
            {"name": name},
        ).scalar()
        if found:
            return found
        return db.execute(
            text("""
                INSERT INTO genres (name) VALUES (:name)
                ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
                RETURNING id
            """),
            {"name": name[:100]},
        ).scalar()

    def _clean_genres(self, genres: list[str]) -> list[str]:
        cleaned = []
        seen = set()
        for genre in genres:
            name = re.sub(r"\s+", " ", genre).strip()
            key = name.lower()
            if not name or key in _SKIP_TAGS or key in seen:
                continue
            seen.add(key)
            cleaned.append(name)
            if len(cleaned) == 5:
                break
        return cleaned

    def _plain_text(self, value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        text_value = re.sub(r"<[^>]+>", " ", value)
        text_value = html.unescape(text_value)
        text_value = re.sub(r"\s+", " ", text_value).strip()
        text_value = re.sub(r"\s*Read more on Last\.fm.*$", "", text_value).strip()
        return text_value or None

    def _same_artist(self, left: str, right: str) -> bool:
        left_key = left.lower().strip()
        right_key = right.lower().strip()
        return bool(left_key and right_key and (left_key in right_key or right_key in left_key))


def session() -> Session:
    return SessionLocal()
