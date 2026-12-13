"""Per-user radio queue. Always 20 songs, refilled one at a time."""

import importlib.util
import os
import random
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from SQLconn import get_db
from SQLAuth import get_current_user
from Listening import listening_taste

_ROOT = os.path.dirname(os.path.abspath(__file__))
_rag_path = os.path.join(_ROOT, "Songs RAG Service", "songRag.py")
_rag_spec = importlib.util.spec_from_file_location("songRag", _rag_path)
_rag_module = importlib.util.module_from_spec(_rag_spec)
_rag_spec.loader.exec_module(_rag_module)
song_rag = _rag_module.SongRag()

QUEUE_SIZE = 20
router = APIRouter(prefix="/queue", tags=["queue"])
_tables_ready = False


class QueueStart(BaseModel):
    video_id: str = Field(..., min_length=6, max_length=32)
    title: Optional[str] = None
    artist: Optional[str] = None
    genre: Optional[str] = None


class QueueAdvance(BaseModel):
    video_id: str = Field(..., min_length=6, max_length=32)


class QueueSong(BaseModel):
    position: int
    video_id: str
    title: str
    artist: Optional[str] = None
    genre: Optional[str] = None
    thumbnail_url: Optional[str] = None
    source: str


class QueueResponse(BaseModel):
    user_id: int
    size: int
    now_playing: Optional[QueueSong] = None
    songs: list[QueueSong]
    added: Optional[QueueSong] = None


def _ensure_tables(db: Session) -> None:
    global _tables_ready
    song_rag.ensure_schema(db)
    if _tables_ready:
        return
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS radio_queues (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            updated_at TIMESTAMP DEFAULT NOW()
        )
    """))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS radio_queue_songs (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            video_id VARCHAR(32) NOT NULL,
            title TEXT NOT NULL,
            artist TEXT,
            genre TEXT,
            thumbnail_url TEXT,
            source VARCHAR(16) NOT NULL,
            PRIMARY KEY (user_id, position)
        )
    """))
    db.commit()
    _tables_ready = True


def _thumbnail(video_id: str, cover: Optional[str]) -> str:
    if cover:
        return cover
    return f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"


def _catalog(db: Session) -> dict[str, dict]:
    rows = db.execute(text("""
        SELECT s.youtube_video_id, s.title, s.cover_url, a.name AS artist, g.name AS genre
        FROM songs s
        LEFT JOIN song_genres sg ON sg.song_id = s.id
        LEFT JOIN genres g ON g.id = sg.genre_id
        LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
        LEFT JOIN artists a ON a.id = sa.artist_id
        WHERE s.youtube_video_id IS NOT NULL
          AND btrim(s.youtube_video_id) <> ''
        ORDER BY s.play_count DESC, s.id DESC
    """)).fetchall()
    songs: dict[str, dict] = {}
    for row in rows:
        video_id = row.youtube_video_id
        item = songs.get(video_id)
        if item is None:
            item = {
                "video_id": video_id,
                "title": row.title or "Unknown",
                "artist": row.artist,
                "genres": [],
                "thumbnail_url": _thumbnail(video_id, row.cover_url),
            }
            songs[video_id] = item
        elif row.artist and not item["artist"]:
            item["artist"] = row.artist
        genre = (row.genre or "").strip()
        if genre and genre not in item["genres"]:
            item["genres"].append(genre)
    return songs


def _same_genre(left: Optional[str], right: Optional[str]) -> bool:
    a = song_rag._compact_genre(left or "")
    b = song_rag._compact_genre(right or "")
    if not a or not b:
        return False
    return a == b or song_rag._canonical_genre(left or "").casefold() == song_rag._canonical_genre(right or "").casefold()


def _song_genre(song: dict) -> Optional[str]:
    genres = song.get("genres") or []
    if genres:
        return song_rag._canonical_genre(genres[0])
    return song.get("genre")


def _as_queue_song(song: dict, source: str) -> dict:
    genre = _song_genre(song)
    return {
        "video_id": song["video_id"],
        "title": song.get("title") or "Unknown",
        "artist": song.get("artist"),
        "genre": genre,
        "thumbnail_url": song.get("thumbnail_url") or _thumbnail(song["video_id"], None),
        "source": source,
        "genres": song.get("genres") or ([genre] if genre else []),
    }


def _blocked(song: dict, taste: dict) -> bool:
    if song["video_id"] in taste["hidden_videos"] or song["video_id"] in taste["skipped"]:
        return True
    artist = song_rag._compact_genre(song.get("artist") or "")
    return bool(artist) and artist in taste["hidden_artists"]


def _take(chosen: list, seen: set, songs: list, source: str, limit: int) -> None:
    for song in songs:
        if song["video_id"] in seen:
            continue
        chosen.append(_as_queue_song(song, source))
        seen.add(song["video_id"])
        if len(chosen) >= limit:
            return


def _choose(
    catalog: dict[str, dict],
    genre: Optional[str],
    exclude: set[str],
    limit: int,
    taste: Optional[dict] = None,
) -> list[dict]:
    """Likes and listening taste first, then the same genre, then anything still left."""
    taste = taste or {
        "hidden_videos": set(),
        "hidden_artists": set(),
        "skipped": set(),
        "likes": [],
        "genres": set(),
    }
    seen = set(exclude)
    for song in catalog.values():
        if _blocked(song, taste):
            seen.add(song["video_id"])
    chosen: list[dict] = []
    liked = [catalog[video_id] for video_id in taste["likes"] if video_id in catalog and video_id not in seen]
    if genre:
        _take(
            chosen,
            seen,
            [song for song in liked if any(_same_genre(item, genre) for item in (song.get("genres") or []))],
            "like",
            limit,
        )
    if len(chosen) < limit:
        _take(chosen, seen, liked, "like", limit)
    if taste["genres"] and len(chosen) < limit:
        matches = [
            song for song in catalog.values()
            if song["video_id"] not in seen
            and any(song_rag._compact_genre(item) in taste["genres"] for item in (song.get("genres") or []))
        ]
        random.shuffle(matches)
        if genre:
            matches.sort(key=lambda song: 0 if any(_same_genre(item, genre) for item in (song.get("genres") or [])) else 1)
        _take(chosen, seen, matches, "taste", limit)
    if genre and len(chosen) < limit:
        same = [
            song for song in catalog.values()
            if song["video_id"] not in seen
            and any(_same_genre(item, genre) for item in (song.get("genres") or []))
        ]
        random.shuffle(same)
        _take(chosen, seen, same, "genre", limit)
    if len(chosen) < limit:
        rest = [song for song in catalog.values() if song["video_id"] not in seen]
        random.shuffle(rest)
        _take(chosen, seen, rest, "random", limit)
    return chosen[:limit]


def _load(db: Session, user_id: int) -> list[dict]:
    rows = db.execute(text("""
        SELECT position, video_id, title, artist, genre, thumbnail_url, source
        FROM radio_queue_songs
        WHERE user_id = :user_id
        ORDER BY position
    """), {"user_id": user_id}).fetchall()
    return [
        {
            "position": row.position,
            "video_id": row.video_id,
            "title": row.title,
            "artist": row.artist,
            "genre": row.genre,
            "thumbnail_url": row.thumbnail_url,
            "source": row.source,
        }
        for row in rows
    ]


def _save(db: Session, user_id: int, songs: list[dict]) -> list[dict]:
    db.execute(text("DELETE FROM radio_queue_songs WHERE user_id = :user_id"), {"user_id": user_id})
    db.execute(text("""
        INSERT INTO radio_queues (user_id, updated_at)
        VALUES (:user_id, NOW())
        ON CONFLICT (user_id) DO UPDATE SET updated_at = NOW()
    """), {"user_id": user_id})
    saved = []
    for position, song in enumerate(songs):
        row = {
            "user_id": user_id,
            "position": position,
            "video_id": song["video_id"],
            "title": song["title"],
            "artist": song.get("artist"),
            "genre": song.get("genre"),
            "thumbnail_url": song.get("thumbnail_url"),
            "source": song.get("source") or "random",
        }
        db.execute(text("""
            INSERT INTO radio_queue_songs
                (user_id, position, video_id, title, artist, genre, thumbnail_url, source)
            VALUES
                (:user_id, :position, :video_id, :title, :artist, :genre, :thumbnail_url, :source)
        """), row)
        saved.append({**row, "position": position})
        saved[-1].pop("user_id", None)
    db.commit()
    return saved


def _response(user_id: int, songs: list[dict], added: Optional[dict] = None) -> dict:
    numbered = []
    for position, song in enumerate(songs):
        numbered.append(QueueSong(
            position=position,
            video_id=song["video_id"],
            title=song["title"],
            artist=song.get("artist"),
            genre=song.get("genre"),
            thumbnail_url=song.get("thumbnail_url"),
            source=song.get("source") or "random",
        ))
    return {
        "user_id": user_id,
        "size": len(numbered),
        "now_playing": numbered[0] if numbered else None,
        "songs": numbered,
        "added": QueueSong(
            position=len(numbered) - 1,
            video_id=added["video_id"],
            title=added["title"],
            artist=added.get("artist"),
            genre=added.get("genre"),
            thumbnail_url=added.get("thumbnail_url"),
            source=added.get("source") or "random",
        ) if added else None,
    }


def _seed_song(catalog: dict[str, dict], body: QueueStart) -> dict:
    found = catalog.get(body.video_id)
    if found:
        song = _as_queue_song(found, "seed")
        song["source"] = "seed"
        if body.genre and not song.get("genre"):
            song["genre"] = song_rag._canonical_genre(body.genre)
            song["genres"] = [song["genre"]]
        return song
    genre = song_rag._canonical_genre(body.genre) if body.genre else None
    return {
        "video_id": body.video_id,
        "title": (body.title or "Unknown").strip() or "Unknown",
        "artist": body.artist,
        "genre": genre,
        "genres": [genre] if genre else [],
        "thumbnail_url": _thumbnail(body.video_id, None),
        "source": "seed",
    }


@router.get("", response_model=QueueResponse)
def get_queue(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """The 20 songs already queued for this user. Position 0 is the current song."""
    _ensure_tables(db)
    songs = _load(db, current_user.id)
    if not songs:
        raise HTTPException(status_code=404, detail="This user has no queue yet")
    return _response(current_user.id, songs)


@router.post("", response_model=QueueResponse)
def start_queue(
    body: QueueStart,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Build a fresh 20-song queue from one song. The seed stays at position 0."""
    _ensure_tables(db)
    catalog = _catalog(db)
    seed = _seed_song(catalog, body)
    taste = listening_taste(db, current_user.id)
    others = _choose(catalog, seed.get("genre"), {seed["video_id"]}, QUEUE_SIZE - 1, taste)
    built = [seed, *others]
    if len(built) < QUEUE_SIZE:
        raise HTTPException(
            status_code=409,
            detail=f"Only {len(built)} playable songs are saved, so the queue cannot reach {QUEUE_SIZE}",
        )
    songs = _save(db, current_user.id, built)
    return _response(current_user.id, songs)


@router.post("/next", response_model=QueueResponse)
def advance_queue(
    body: QueueAdvance,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Drop the finished song and append one song of the same genre. The queue stays at 20."""
    _ensure_tables(db)
    songs = _load(db, current_user.id)
    if not songs:
        raise HTTPException(status_code=404, detail="This user has no queue yet")
    finished = next((song for song in songs if song["video_id"] == body.video_id), None)
    if finished is None:
        raise HTTPException(status_code=404, detail="That song is not in this user's queue")

    remaining = [song for song in songs if song["video_id"] != body.video_id]
    catalog = _catalog(db)
    exclude = {song["video_id"] for song in remaining}
    exclude.add(body.video_id)
    taste = listening_taste(db, current_user.id)
    added = _choose(catalog, finished.get("genre"), exclude, 1, taste)
    if not added:
        raise HTTPException(
            status_code=409,
            detail="No other saved song is left to keep the queue at 20",
        )
    songs = _save(db, current_user.id, [*remaining, added[0]])
    return _response(current_user.id, songs, added=added[0])
