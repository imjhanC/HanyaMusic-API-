"""Song search that includes genre, and a chart of songs for one genre."""

import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_DIR)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from SearchHelper import SearchHelper
from songRag import SongRag, session

_ITUNES_SEARCH = "https://itunes.apple.com/search"
_HEADERS = {"User-Agent": "HanyaMusic/1.0"}
# Apple RSS genre ids. https://rss.applemarketingtools.com
_APPLE_GENRE_IDS = {
    "blues": 2,
    "classical": 5,
    "country": 6,
    "electronic": 7,
    "jazz": 11,
    "latin": 12,
    "pop": 14,
    "rnb": 15,
    "rbsoul": 15,
    "soundtrack": 16,
    "dance": 17,
    "hiphop": 18,
    "hiphoprap": 18,
    "rap": 18,
    "world": 19,
    "alternative": 20,
    "rock": 21,
    "reggae": 24,
    "jpop": 27,
    "kpop": 51,
}
_GENRE_ALIASES = {
    "rnb": {"rnb", "rbsoul"},
    "randb": {"rnb", "rbsoul"},
    "hiphop": {"hiphop", "hiphoprap"},
    "rap": {"rap", "hiphop", "hiphoprap"},
}


class SongFeatureInfo(BaseModel):
    energy: float | None = None
    danceability: float | None = None
    valence: float | None = None
    tempo: float | None = None
    acousticness: float | None = None
    instrumentalness: float | None = None
    speechiness: float | None = None
    liveness: float | None = None
    loudness: float | None = None


class SongHit(BaseModel):
    title: str
    artist: str | None = None
    videoId: str
    url: str
    thumbnail_url: str
    genres: list[str] = []
    description: str | None = None
    album: str | None = None
    features: SongFeatureInfo | None = None


class GenreSong(BaseModel):
    title: str
    artist: str | None = None
    genre: str
    url: str
    thumbnail_url: str | None = None
    videoId: str | None = None


class GenreSearcher:
    def __init__(self):
        self.rag = SongRag()

    def search_song(self, query: str, limit: int = 20) -> list[dict]:
        """YouTube studio-audio hits for a song, each with its listen link and genre."""
        query = (query or "").strip()
        if not query:
            raise ValueError("A song name is required")
        limit = max(1, min(int(limit or 20), 20))
        found = SearchHelper.perform_search(query, limit)
        ranked = SearchHelper.audio_search_results(found, query) or found
        ranked = ranked[:limit]
        for item in ranked:
            _, performer = self._lookup_title_artist(
                item.get("title") or "",
                item.get("artist") or item.get("uploader") or "",
            )
            if performer:
                item["artist"] = performer
        db = session()
        try:
            self.rag.ensure_schema(db)
            self.rag.apply_stored(db, ranked)
        finally:
            db.close()
        self._save_unplayed(ranked)
        hits = []
        for item in ranked:
            video_id = item.get("videoId") or ""
            hits.append({
                "title": item.get("title") or "",
                "artist": item.get("artist") or item.get("uploader"),
                "videoId": video_id,
                "url": item.get("url") or f"https://www.youtube.com/watch?v={video_id}",
                "thumbnail_url": item.get("thumbnail_url") or "",
                "genres": item.get("genres") or [],
                "description": item.get("description"),
                "album": item.get("album"),
                "features": item.get("features"),
            })
        return hits

    def songs_for_genre(self, genre: str, limit: int = 100) -> list[dict]:
        """Up to 100 songs for a genre. Played songs with a YouTube link come first."""
        genre = (genre or "").strip()
        if not genre:
            raise ValueError("A genre is required")
        limit = max(1, min(int(limit or 100), 100))
        label = self.rag._canonical_genre(genre)
        local = self._stored_for_genre(label, limit)
        chart = self._apple_chart(label, limit)
        if len(self._merge(local, chart, limit)) < limit:
            chart = self._merge(chart, self._itunes_songs(label, limit), limit)
        return self._merge(local, chart, limit)

    def _save_unplayed(self, items: list[dict]) -> None:
        """Store a genre for each hit. Audio features are not looked up here."""
        missing = [
            item for item in items
            if item.get("videoId") and not item.get("genres")
        ]
        if not missing:
            return
        workers = min(4, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._save_one, item) for item in missing]
            for future in as_completed(futures):
                future.result()

    def _save_one(self, item: dict) -> None:
        db = session()
        try:
            genres = self.rag.ensure_genre(
                db,
                title=item.get("title") or "",
                artist=item.get("artist") or item.get("uploader") or "",
                youtube_video_id=item.get("videoId"),
                cover_url=item.get("thumbnail_url"),
            )
            if genres:
                item["genres"] = genres
        except Exception as exc:
            db.rollback()
            print(f"[GENRE] Song info failed for {item.get('videoId')}: {exc.__class__.__name__}")
        finally:
            db.close()

    def _fill_genres(self, items: list[dict]) -> None:
        missing = [item for item in items if not item.get("genres")]
        if not missing:
            return
        workers = min(8, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(self._itunes_genre, item.get("title") or "", item.get("artist") or ""): item
                for item in missing
            }
            for future in as_completed(futures):
                item = futures[future]
                try:
                    item["genres"] = future.result()
                except requests.RequestException:
                    item["genres"] = []

    def _lookup_title_artist(self, title: str, artist: str) -> tuple[str, str]:
        raw = (title or "").strip()
        if " - " in raw:
            left, right = raw.split(" - ", 1)
            left, right = left.strip(), right.strip()
            if (
                right
                and 1 <= len(left.split()) <= 6
                and not self._is_noise(left)
                and not self._is_noise(right)
                and not self.rag._same_artist(artist, left)
            ):
                return self.rag._catalog_title(right, left), left
        return self.rag._catalog_title(title, artist), artist

    @staticmethod
    def _is_noise(value: str) -> bool:
        words = re.sub(r"[^\w\s]", " ", value or "").casefold().split()
        noise = {"official", "audio", "video", "lyric", "lyrics", "topic", "mv", "visualizer"}
        return bool(words) and all(word in noise or word.isdigit() for word in words)

    def _itunes_genre(self, title: str, artist: str) -> list[str]:
        return self.rag.lookup_genres(title, artist)

    def _stored_for_genre(self, genre: str, limit: int) -> list[dict]:
        from sqlalchemy import text

        db = session()
        try:
            self.rag.ensure_schema(db)
            rows = db.execute(text("""
                SELECT s.title, s.youtube_video_id, s.cover_url, a.name AS artist, g.name AS genre
                FROM songs s
                JOIN song_genres sg ON sg.song_id = s.id
                JOIN genres g ON g.id = sg.genre_id
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                WHERE s.youtube_video_id IS NOT NULL
                ORDER BY s.play_count DESC, s.id DESC
            """)).fetchall()
        finally:
            db.close()
        hits = []
        seen = set()
        for row in rows:
            if not self._genre_matches(row.genre, genre):
                continue
            key = (self.rag._normalize(row.title), self.rag._normalize(row.artist or ""))
            if key in seen:
                continue
            seen.add(key)
            video_id = row.youtube_video_id
            hits.append({
                "title": row.title,
                "artist": row.artist,
                "genre": self.rag._canonical_genre(row.genre),
                "videoId": video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "thumbnail_url": row.cover_url or f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg",
            })
            if len(hits) >= limit:
                break
        return hits

    def _apple_chart(self, genre: str, limit: int) -> list[dict]:
        genre_id = _APPLE_GENRE_IDS.get(self.rag._compact_genre(genre))
        if not genre_id:
            return []
        count = min(limit, 100)
        response = requests.get(
            f"https://itunes.apple.com/us/rss/topsongs/limit={count}/genre={genre_id}/json",
            headers=_HEADERS,
            timeout=12,
        )
        response.raise_for_status()
        entries = (response.json().get("feed") or {}).get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        label = self.rag._canonical_genre(genre)
        songs = []
        for entry in entries:
            song = self._apple_entry(entry, label)
            if song:
                songs.append(song)
            if len(songs) >= limit:
                break
        return songs

    def _apple_entry(self, entry: dict, genre: str) -> dict | None:
        title = ((entry.get("im:name") or {}).get("label") or "").strip()
        artist = ((entry.get("im:artist") or {}).get("label") or "").strip()
        images = entry.get("im:image") or []
        thumb = images[-1].get("label") if images else None
        link = ""
        raw_link = entry.get("link")
        if isinstance(raw_link, dict):
            link = ((raw_link.get("attributes") or {}).get("href") or "")
        elif isinstance(raw_link, list):
            for item in raw_link:
                href = (item.get("attributes") or {}).get("href")
                if href:
                    link = href
                    break
        if not link:
            link = ((entry.get("id") or {}).get("label") or "")
        if not title or not link:
            return None
        return {
            "title": title,
            "artist": artist or None,
            "genre": genre,
            "url": link,
            "thumbnail_url": thumb,
            "videoId": None,
        }

    def _itunes_songs(self, genre: str, limit: int) -> list[dict]:
        response = requests.get(
            _ITUNES_SEARCH,
            params={"term": genre, "entity": "song", "media": "music", "limit": 200},
            headers=_HEADERS,
            timeout=12,
        )
        response.raise_for_status()
        label = self.rag._canonical_genre(genre)
        matched = []
        rest = []
        for item in response.json().get("results") or []:
            title = item.get("trackName")
            link = item.get("trackViewUrl")
            if not title or not link:
                continue
            primary = item.get("primaryGenreName") or ""
            row = {
                "title": title,
                "artist": item.get("artistName"),
                "genre": self.rag._canonical_genre(primary or label),
                "url": link,
                "thumbnail_url": item.get("artworkUrl100"),
                "videoId": None,
            }
            if self._genre_matches(primary, genre):
                matched.append(row)
            else:
                row["genre"] = label
                rest.append(row)
        rows = matched if len(matched) >= limit else matched + rest
        return rows[:limit]

    def _genre_matches(self, candidate: str, requested: str) -> bool:
        left = self.rag._compact_genre(candidate)
        right = self.rag._compact_genre(requested)
        if not left or not right:
            return False
        accepted = _GENRE_ALIASES.get(right, {right})
        if left in accepted:
            return True
        return len(right) >= 4 and any(left.startswith(item) for item in accepted)

    @staticmethod
    def _merge(first: list[dict], second: list[dict], limit: int) -> list[dict]:
        songs = []
        seen = set()
        for item in first + second:
            key = (
                "".join(ch for ch in (item.get("title") or "").casefold() if ch.isalnum()),
                "".join(ch for ch in (item.get("artist") or "").casefold() if ch.isalnum()),
            )
            if not key[0] or key in seen:
                continue
            seen.add(key)
            songs.append(item)
            if len(songs) >= limit:
                break
        return songs


router = APIRouter(prefix="/genre", tags=["genre"])
searcher = GenreSearcher()


@router.get("/song", response_model=list[SongHit])
def search_song(
    q: str = Query(..., min_length=1, description="Song name"),
    limit: int = Query(20, ge=1, le=20),
):
    """Search a song and return its link together with its genre."""
    try:
        return searcher.search_song(q, limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/songs", response_model=list[GenreSong])
def songs_for_genre(
    genre: str = Query(..., min_length=1, description="Genre name"),
    limit: int = Query(100, ge=1, le=100),
):
    """Return up to 100 songs from a genre."""
    try:
        songs = searcher.songs_for_genre(genre, limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not songs:
        raise HTTPException(status_code=404, detail=f"No songs found for genre '{genre}'")
    return songs
