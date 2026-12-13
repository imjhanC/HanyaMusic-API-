"""Personal listens, likes, and the lists that can be built from them.

A play counts only when the listener stays for at least 20% of the song.
Unlabeled videos stay unlabeled and are not used as taste.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from SQLAuth import get_current_user
from SQLconn import SessionLocal, get_db

_ROOT = os.path.dirname(os.path.abspath(__file__))
_rag_path = os.path.join(_ROOT, "Songs RAG Service", "songRag.py")
_rag_spec = importlib.util.spec_from_file_location("songRag", _rag_path)
_rag_module = importlib.util.module_from_spec(_rag_spec)
_rag_spec.loader.exec_module(_rag_module)
song_rag = _rag_module.SongRag()

_pattern_path = os.path.join(_ROOT, "Music Recommender", "recommender.py")
_pattern_spec = importlib.util.spec_from_file_location("listening_pattern", _pattern_path)
_pattern_module = importlib.util.module_from_spec(_pattern_spec)
sys.modules[_pattern_spec.name] = _pattern_module
_pattern_spec.loader.exec_module(_pattern_module)
ListeningRecommender = _pattern_module.ListeningRecommender
Listen = _pattern_module.Listen
Song = _pattern_module.Song

_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_schema_ready = False

plays_router = APIRouter(prefix="/plays", tags=["plays"])
recommendations_router = APIRouter(prefix="/recommendations", tags=["recommendations"])
likes_router = APIRouter(prefix="/likes", tags=["likes"])
blocks_router = APIRouter(prefix="/blocks", tags=["blocks"])
searches_router = APIRouter(prefix="/searches", tags=["searches"])


class PlayStart(BaseModel):
    video_id: str = Field(..., min_length=6, max_length=20)
    title: str = Field(..., min_length=1, max_length=255)
    artist: Optional[str] = Field(None, max_length=255)
    duration_seconds: Optional[int] = Field(None, ge=1, le=86400)
    thumbnail_url: Optional[str] = None


class PlayFinish(BaseModel):
    listened_seconds: int = Field(..., ge=0, le=86400)


class LikeCreate(BaseModel):
    video_id: str = Field(..., min_length=6, max_length=20)
    title: str = Field(..., min_length=1, max_length=255)
    artist: Optional[str] = Field(None, max_length=255)
    thumbnail_url: Optional[str] = None
    duration_seconds: Optional[int] = Field(None, ge=1, le=86400)


class BlockCreate(BaseModel):
    video_id: Optional[str] = Field(None, min_length=6, max_length=20)
    title: Optional[str] = Field(None, max_length=255)
    artist: Optional[str] = Field(None, max_length=255)


def listen_counts(listened_seconds: int, duration_seconds: Optional[int]) -> tuple[bool, str]:
    """Same 20% rule as the listening-pattern recommender."""
    if listened_seconds < 0:
        return False, "left before 20% of the song"
    if not duration_seconds or duration_seconds <= 0:
        return False, "duration unknown, so this play is not counted"
    if listened_seconds / duration_seconds < 0.2:
        return False, "left before 20% of the song"
    return True, "heard enough of the song"


def _ensure_schema(db: Session) -> None:
    global _schema_ready
    song_rag.ensure_schema(db)
    if _schema_ready:
        return
    db.execute(text("""
        ALTER TABLE song_plays
        ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE
    """))
    db.execute(text("ALTER TABLE song_plays ADD COLUMN IF NOT EXISTS duration_seconds INTEGER"))
    db.execute(text("ALTER TABLE song_plays ADD COLUMN IF NOT EXISTS listened_seconds INTEGER"))
    db.execute(text("ALTER TABLE song_plays ADD COLUMN IF NOT EXISTS counted BOOLEAN"))
    db.execute(text("ALTER TABLE song_plays ADD COLUMN IF NOT EXISTS finished_at TIMESTAMP"))
    db.execute(text("""
        CREATE INDEX IF NOT EXISTS song_plays_user_recent_idx
        ON song_plays (user_id, played_at DESC)
    """))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS song_likes (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            video_id VARCHAR(20) NOT NULL,
            song_id INTEGER REFERENCES songs(id) ON DELETE SET NULL,
            title VARCHAR(255) NOT NULL,
            artist VARCHAR(255),
            thumbnail_url TEXT,
            duration_seconds INTEGER,
            created_at TIMESTAMP DEFAULT NOW(),
            PRIMARY KEY (user_id, video_id)
        )
    """))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS song_blocks (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            video_id VARCHAR(20),
            title VARCHAR(255),
            artist VARCHAR(255),
            created_at TIMESTAMP DEFAULT NOW(),
            CHECK (video_id IS NOT NULL OR artist IS NOT NULL)
        )
    """))
    db.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS song_blocks_video_idx
        ON song_blocks (user_id, video_id)
        WHERE video_id IS NOT NULL
    """))
    db.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS song_blocks_artist_idx
        ON song_blocks (user_id, lower(artist))
        WHERE artist IS NOT NULL AND video_id IS NULL
    """))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS search_history (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            query VARCHAR(200) NOT NULL,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """))
    db.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS search_history_user_query_idx
        ON search_history (user_id, lower(query))
    """))
    db.commit()
    _schema_ready = True


def _check_video_id(video_id: str) -> str:
    video_id = (video_id or "").strip()
    if not _VIDEO_ID.match(video_id):
        raise HTTPException(status_code=400, detail="video_id must be a YouTube id")
    return video_id


def _thumbnail(video_id: str, cover: Optional[str]) -> str:
    if cover:
        return cover
    return f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"


def _user_id(current_user) -> int:
    return int(current_user.id)


def _artist_key(name: Optional[str]) -> str:
    return song_rag._compact_genre(name or "")


def listening_taste(db: Session, user_id: int) -> dict:
    """Likes, real skips, and songs or artists this user asked not to hear."""
    _ensure_schema(db)
    hidden_videos = {
        row.video_id
        for row in db.execute(
            text("""
                SELECT video_id FROM song_blocks
                WHERE user_id = :user_id AND video_id IS NOT NULL
            """),
            {"user_id": user_id},
        ).fetchall()
    }
    hidden_artists = {
        _artist_key(row.artist)
        for row in db.execute(
            text("""
                SELECT artist FROM song_blocks
                WHERE user_id = :user_id AND video_id IS NULL AND artist IS NOT NULL
            """),
            {"user_id": user_id},
        ).fetchall()
        if _artist_key(row.artist)
    }
    skipped = {
        row.video_id
        for row in db.execute(
            text("""
                SELECT youtube_video_id AS video_id
                FROM song_plays
                WHERE user_id = :user_id
                  AND counted IS FALSE
                  AND listened_seconds > 0
                GROUP BY youtube_video_id
                HAVING COUNT(*) >= 2
            """),
            {"user_id": user_id},
        ).fetchall()
    }
    likes = [
        row.video_id
        for row in db.execute(
            text("""
                SELECT video_id FROM song_likes
                WHERE user_id = :user_id
                ORDER BY created_at DESC
            """),
            {"user_id": user_id},
        ).fetchall()
    ]
    genres = {
        song_rag._compact_genre(row.name)
        for row in db.execute(
            text("""
                SELECT DISTINCT g.name
                FROM song_plays sp
                JOIN song_genres sg ON sg.song_id = sp.song_id
                JOIN genres g ON g.id = sg.genre_id
                WHERE sp.user_id = :user_id
                  AND sp.counted IS TRUE
            """),
            {"user_id": user_id},
        ).fetchall()
        if song_rag._compact_genre(row.name)
    }
    return {
        "hidden_videos": hidden_videos,
        "hidden_artists": hidden_artists,
        "skipped": skipped,
        "likes": likes,
        "genres": genres,
    }


def _hidden_song(video_id: str, artist: Optional[str], taste: dict) -> bool:
    if video_id in taste["hidden_videos"] or video_id in taste["skipped"]:
        return True
    key = _artist_key(artist)
    return bool(key) and key in taste["hidden_artists"]


def begin_listen(
    user_id: int,
    video_id: str,
    title: str,
    artist: str,
    duration_seconds: Optional[int],
    thumbnail_url: Optional[str],
) -> Optional[int]:
    """Open a listen for a signed-in stream. The caller finishes it with the seconds heard."""
    if not _VIDEO_ID.match(video_id or ""):
        return None
    if isinstance(duration_seconds, (int, float)) and duration_seconds > 0:
        duration_seconds = int(duration_seconds)
    else:
        duration_seconds = None
    db = SessionLocal()
    try:
        _ensure_schema(db)
        _close_open_plays(db, user_id)
        song_id = _link_song(db, video_id, title or video_id, artist, duration_seconds, thumbnail_url)
        if not duration_seconds:
            duration_seconds = db.execute(
                text("SELECT duration_seconds FROM songs WHERE id = :song_id"),
                {"song_id": song_id},
            ).scalar()
        play_id = db.execute(
            text("""
                INSERT INTO song_plays (song_id, youtube_video_id, user_id, duration_seconds, played_at)
                VALUES (:song_id, :video_id, :user_id, :duration_seconds, NOW())
                RETURNING id
            """),
            {
                "song_id": song_id,
                "video_id": video_id,
                "user_id": user_id,
                "duration_seconds": duration_seconds,
            },
        ).scalar()
        db.commit()
        return play_id
    except Exception as exc:
        db.rollback()
        print(f"[LISTEN] Could not open a play for {video_id}: {exc}")
        return None
    finally:
        db.close()


def record_search(user_id: int, query: str) -> None:
    query = (query or "").strip()[:200]
    if len(query) < 2:
        return
    db = SessionLocal()
    try:
        _ensure_schema(db)
        existing = db.execute(
            text("""
                SELECT id FROM search_history
                WHERE user_id = :user_id AND lower(query) = lower(:query)
            """),
            {"user_id": user_id, "query": query},
        ).scalar()
        if existing:
            db.execute(
                text("""
                    UPDATE search_history
                    SET query = :query, created_at = NOW()
                    WHERE id = :id
                """),
                {"id": existing, "query": query},
            )
        else:
            db.execute(
                text("""
                    INSERT INTO search_history (user_id, query)
                    VALUES (:user_id, :query)
                """),
                {"user_id": user_id, "query": query},
            )
        db.execute(
            text("""
                DELETE FROM search_history
                WHERE user_id = :user_id
                  AND id NOT IN (
                      SELECT id FROM search_history
                      WHERE user_id = :user_id
                      ORDER BY created_at DESC
                      LIMIT 30
                  )
            """),
            {"user_id": user_id},
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        print(f"[SEARCH] Could not save history: {exc}")
    finally:
        db.close()


def _genres_for(db: Session, song_ids: list[int]) -> dict[int, list[str]]:
    if not song_ids:
        return {}
    rows = db.execute(
        text("""
            SELECT sg.song_id, g.name
            FROM song_genres sg
            JOIN genres g ON g.id = sg.genre_id
            WHERE sg.song_id IN :ids
            ORDER BY g.name
        """).bindparams(bindparam("ids", expanding=True)),
        {"ids": song_ids},
    ).fetchall()
    found: dict[int, list[str]] = {}
    for row in rows:
        found.setdefault(row.song_id, [])
        if row.name not in found[row.song_id]:
            found[row.song_id].append(row.name)
    for song_id, names in found.items():
        if len(names) > 2:
            found[song_id] = []
    return found


def _song_card(row, genres: list[str], play_count: Optional[int] = None) -> dict:
    video_id = row.youtube_video_id if hasattr(row, "youtube_video_id") else row.video_id
    return {
        "video_id": video_id,
        "title": row.title,
        "artist": row.artist,
        "genres": genres,
        "duration_seconds": row.duration_seconds,
        "thumbnail_url": _thumbnail(video_id, getattr(row, "cover_url", None) or getattr(row, "thumbnail_url", None)),
        "play_count": play_count if play_count is not None else getattr(row, "play_count", None),
    }


def _link_song(
    db: Session,
    video_id: str,
    title: str,
    artist: Optional[str],
    duration_seconds: Optional[int],
    cover_url: Optional[str],
) -> int:
    """Use the catalog row. A new song is saved with a genre only when both names match."""
    found = db.execute(
        text("SELECT id FROM songs WHERE youtube_video_id = :video_id"),
        {"video_id": video_id},
    ).scalar()
    if found:
        if duration_seconds or cover_url:
            db.execute(
                text("""
                    UPDATE songs
                    SET duration_seconds = COALESCE(duration_seconds, :duration_seconds),
                        cover_url = COALESCE(cover_url, :cover_url),
                        updated_at = NOW()
                    WHERE id = :song_id
                """),
                {
                    "song_id": found,
                    "duration_seconds": duration_seconds,
                    "cover_url": cover_url,
                },
            )
        return found

    title = (title or "").strip()[:255]
    artist = (artist or "").strip()[:255]
    if not title or not artist:
        raise HTTPException(status_code=400, detail="Title and artist are required for a new song")
    song_rag.ensure_genre(
        db,
        title,
        artist,
        youtube_video_id=video_id,
        duration_seconds=duration_seconds,
        cover_url=cover_url,
    )
    found = db.execute(
        text("SELECT id FROM songs WHERE youtube_video_id = :video_id"),
        {"video_id": video_id},
    ).scalar()
    if found:
        return found

    artist_id = song_rag._upsert_artist(db, artist)
    song_id = db.execute(
        text("""
            INSERT INTO songs (title, duration_seconds, cover_url, youtube_video_id, play_count)
            VALUES (:title, :duration_seconds, :cover_url, :video_id, 0)
            RETURNING id
        """),
        {
            "title": title,
            "duration_seconds": duration_seconds,
            "cover_url": cover_url,
            "video_id": video_id,
        },
    ).scalar()
    db.execute(
        text("""
            INSERT INTO song_artists (song_id, artist_id, role)
            VALUES (:song_id, :artist_id, 'primary')
            ON CONFLICT (song_id, artist_id) DO UPDATE SET role = 'primary'
        """),
        {"song_id": song_id, "artist_id": artist_id},
    )
    return song_id


def _close_open_plays(db: Session, user_id: int) -> None:
    """Starting another song leaves the previous one as a skip."""
    db.execute(
        text("""
            UPDATE song_plays
            SET listened_seconds = 0,
                counted = FALSE,
                finished_at = NOW()
            WHERE user_id = :user_id
              AND finished_at IS NULL
        """),
        {"user_id": user_id},
    )


def _play_payload(db: Session, play_id: int, counted: Optional[bool], reason: str) -> dict:
    row = db.execute(
        text("""
            SELECT sp.id, sp.youtube_video_id, sp.duration_seconds, sp.listened_seconds,
                   sp.counted, sp.played_at, sp.finished_at,
                   s.id AS song_id, s.title, s.cover_url, s.play_count, a.name AS artist
            FROM song_plays sp
            JOIN songs s ON s.id = sp.song_id
            LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
            LEFT JOIN artists a ON a.id = sa.artist_id
            WHERE sp.id = :play_id
        """),
        {"play_id": play_id},
    ).one()
    genres = _genres_for(db, [row.song_id]).get(row.song_id, [])
    return {
        "play_id": row.id,
        "video_id": row.youtube_video_id,
        "song_id": row.song_id,
        "title": row.title,
        "artist": row.artist,
        "genres": genres,
        "duration_seconds": row.duration_seconds,
        "listened_seconds": row.listened_seconds,
        "counted": row.counted if counted is None else counted,
        "reason": reason,
        "play_count": row.play_count,
        "thumbnail_url": _thumbnail(row.youtube_video_id, row.cover_url),
        "played_at": row.played_at,
        "finished_at": row.finished_at,
    }


@plays_router.post("/start")
def start_play(
    body: PlayStart,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Open a listen for this user. The play is not counted until it is finished."""
    video_id = _check_video_id(body.video_id)
    _ensure_schema(db)
    user_id = _user_id(current_user)
    try:
        _close_open_plays(db, user_id)
        song_id = _link_song(
            db,
            video_id,
            body.title,
            body.artist,
            body.duration_seconds,
            body.thumbnail_url,
        )
        duration = body.duration_seconds
        if not duration:
            duration = db.execute(
                text("SELECT duration_seconds FROM songs WHERE id = :song_id"),
                {"song_id": song_id},
            ).scalar()
        play_id = db.execute(
            text("""
                INSERT INTO song_plays (
                    song_id, youtube_video_id, user_id, duration_seconds, played_at
                )
                VALUES (:song_id, :video_id, :user_id, :duration_seconds, NOW())
                RETURNING id
            """),
            {
                "song_id": song_id,
                "video_id": video_id,
                "user_id": user_id,
                "duration_seconds": duration,
            },
        ).scalar()
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        print(f"[LISTEN] Start failed: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=500, detail="Could not start the play") from exc
    return _play_payload(db, play_id, None, "still playing")


@plays_router.post("/{play_id}/finish")
def finish_play(
    play_id: int,
    body: PlayFinish,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save how long they stayed. At least 20% of the song counts."""
    _ensure_schema(db)
    user_id = _user_id(current_user)
    row = db.execute(
        text("""
            SELECT id, user_id, song_id, duration_seconds, listened_seconds, counted, finished_at
            FROM song_plays
            WHERE id = :play_id
        """),
        {"play_id": play_id},
    ).fetchone()
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail="Play not found")
    if row.finished_at is not None:
        counted, reason = listen_counts(row.listened_seconds or 0, row.duration_seconds)
        return _play_payload(db, play_id, counted, reason)

    counted, reason = listen_counts(body.listened_seconds, row.duration_seconds)
    try:
        db.execute(
            text("""
                UPDATE song_plays
                SET listened_seconds = :listened_seconds,
                    counted = :counted,
                    finished_at = NOW()
                WHERE id = :play_id
            """),
            {
                "play_id": play_id,
                "listened_seconds": body.listened_seconds,
                "counted": counted,
            },
        )
        if counted:
            db.execute(
                text("""
                    UPDATE songs
                    SET play_count = play_count + 1, updated_at = NOW()
                    WHERE id = :song_id
                """),
                {"song_id": row.song_id},
            )
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Could not finish the play") from exc
    return _play_payload(db, play_id, counted, reason)


@plays_router.get("/current")
def current_play(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The listen that is still open, so a restarted player can finish it."""
    _ensure_schema(db)
    play_id = db.execute(
        text("""
            SELECT id FROM song_plays
            WHERE user_id = :user_id AND finished_at IS NULL
            ORDER BY played_at DESC
            LIMIT 1
        """),
        {"user_id": _user_id(current_user)},
    ).scalar()
    if play_id is None:
        raise HTTPException(status_code=404, detail="No song is playing")
    return _play_payload(db, play_id, None, "still playing")


@plays_router.get("/recent")
def recent_plays(
    limit: int = Query(20, ge=1, le=50),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Songs this user actually listened to, newest first."""
    _ensure_schema(db)
    rows = db.execute(
        text("""
            SELECT video_id, title, artist, duration_seconds, cover_url, play_count,
                   song_id, listened_seconds, played_at
            FROM (
                SELECT DISTINCT ON (sp.youtube_video_id)
                    sp.youtube_video_id AS video_id,
                    s.title,
                    a.name AS artist,
                    COALESCE(sp.duration_seconds, s.duration_seconds) AS duration_seconds,
                    s.cover_url,
                    s.play_count,
                    s.id AS song_id,
                    sp.listened_seconds,
                    sp.played_at
                FROM song_plays sp
                JOIN songs s ON s.id = sp.song_id
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                WHERE sp.user_id = :user_id
                  AND sp.counted IS TRUE
                ORDER BY sp.youtube_video_id, sp.played_at DESC
            ) latest
            ORDER BY played_at DESC
            LIMIT :limit
        """),
        {"user_id": _user_id(current_user), "limit": limit},
    ).fetchall()
    genres = _genres_for(db, [row.song_id for row in rows])
    songs = []
    for row in rows:
        card = _song_card(row, genres.get(row.song_id, []))
        card["listened_seconds"] = row.listened_seconds
        card["played_at"] = row.played_at
        songs.append(card)
    return {"songs": songs}


@recommendations_router.get("/similar")
def similar_songs(
    video_id: str = Query(...),
    limit: int = Query(20, ge=1, le=50),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Other catalog songs that share this song's genre."""
    video_id = _check_video_id(video_id)
    _ensure_schema(db)
    seed = db.execute(
        text("""
            SELECT s.id, COUNT(sg.genre_id) AS genre_count
            FROM songs s
            LEFT JOIN song_genres sg ON sg.song_id = s.id
            WHERE s.youtube_video_id = :video_id
            GROUP BY s.id
        """),
        {"video_id": video_id},
    ).fetchone()
    if seed is None:
        return {"songs": [], "reason": "this song is not in the catalog yet"}
    if seed.genre_count == 0 or seed.genre_count > 2:
        return {"songs": [], "reason": "this song has no genre"}
    rows = db.execute(
        text("""
            SELECT s.id AS song_id, s.youtube_video_id, s.title, s.duration_seconds,
                   s.cover_url, s.play_count, artist.name AS artist
            FROM songs s
            JOIN song_genres sg ON sg.song_id = s.id
            JOIN song_genres seed ON seed.genre_id = sg.genre_id AND seed.song_id = :seed_id
            LEFT JOIN LATERAL (
                SELECT a.name
                FROM song_artists sa
                JOIN artists a ON a.id = sa.artist_id
                WHERE sa.song_id = s.id AND sa.role = 'primary'
                ORDER BY a.name
                LIMIT 1
            ) artist ON TRUE
            WHERE s.id <> :seed_id
              AND s.youtube_video_id IS NOT NULL
              AND btrim(s.youtube_video_id) <> ''
              AND (
                  SELECT COUNT(*) FROM song_genres own WHERE own.song_id = s.id
              ) BETWEEN 1 AND 2
            GROUP BY s.id, artist.name
            ORDER BY s.play_count DESC, s.title
            LIMIT :limit
        """),
        {"seed_id": seed.id, "limit": limit + 40},
    ).fetchall()
    taste = listening_taste(db, _user_id(current_user))
    kept = [
        row for row in rows
        if not _hidden_song(row.youtube_video_id, row.artist, taste)
    ][:limit]
    genres = _genres_for(db, [row.song_id for row in kept])
    return {
        "songs": [_song_card(row, genres.get(row.song_id, [])) for row in kept],
        "reason": "same genre",
    }


@recommendations_router.get("/chart")
def chart(
    limit: int = Query(20, ge=1, le=50),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Songs ranked by qualified listens from people using this service."""
    _ensure_schema(db)
    rows = db.execute(
        text("""
            SELECT s.id AS song_id, s.youtube_video_id, s.title, s.duration_seconds,
                   s.cover_url, s.play_count, artist.name AS artist
            FROM songs s
            LEFT JOIN LATERAL (
                SELECT a.name
                FROM song_artists sa
                JOIN artists a ON a.id = sa.artist_id
                WHERE sa.song_id = s.id AND sa.role = 'primary'
                ORDER BY a.name
                LIMIT 1
            ) artist ON TRUE
            WHERE s.play_count > 0
              AND s.youtube_video_id IS NOT NULL
              AND btrim(s.youtube_video_id) <> ''
            ORDER BY s.play_count DESC, s.title
            LIMIT :limit
        """),
        {"limit": limit},
    ).fetchall()
    genres = _genres_for(db, [row.song_id for row in rows])
    return {"songs": [_song_card(row, genres.get(row.song_id, [])) for row in rows]}


@recommendations_router.get("/playlist")
def playlist_neighbors(
    video_id: str = Query(...),
    limit: int = Query(20, ge=1, le=50),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Tracks saved beside this one, on this user's lists or a public list."""
    video_id = _check_video_id(video_id)
    _ensure_schema(db)
    rows = db.execute(
        text("""
            SELECT other.video_id,
                   MIN(other.title) AS title,
                   MIN(other.artist) AS artist,
                   MIN(other.image_url) AS thumbnail_url,
                   MIN(other.duration_seconds) AS duration_seconds,
                   COUNT(DISTINCT other.playlist_id) AS shared_playlists
            FROM playlist_tracks seed
            JOIN playlists p ON p.id = seed.playlist_id
            JOIN playlist_tracks other
              ON other.playlist_id = seed.playlist_id
             AND other.video_id <> seed.video_id
            WHERE seed.video_id = :video_id
              AND (p.user_id = :user_id OR p.is_public IS TRUE)
            GROUP BY other.video_id
            ORDER BY shared_playlists DESC, title
            LIMIT :limit
        """),
        {"video_id": video_id, "user_id": _user_id(current_user), "limit": limit},
    ).fetchall()
    return {
        "songs": [
            {
                "video_id": row.video_id,
                "title": row.title,
                "artist": row.artist,
                "genres": [],
                "duration_seconds": row.duration_seconds,
                "thumbnail_url": row.thumbnail_url or _thumbnail(row.video_id, None),
                "shared_playlists": row.shared_playlists,
            }
            for row in rows
        ]
    }


def _clock(db: Session) -> datetime:
    moment = db.execute(text("SELECT NOW()")).scalar()
    if isinstance(moment, datetime) and moment.tzinfo is not None:
        return moment.replace(tzinfo=None)
    return moment


@recommendations_router.get("/for-you")
def for_you(
    limit: int = Query(10, ge=1, le=30),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Time-of-day taste once this user has listens that counted."""
    _ensure_schema(db)
    user_id = _user_id(current_user)
    catalog_rows = db.execute(
        text("""
            SELECT s.id, s.title, s.duration_seconds, s.youtube_video_id, s.cover_url, s.play_count,
                   artist.name AS artist,
                   ARRAY(
                       SELECT g.name
                       FROM song_genres sg
                       JOIN genres g ON g.id = sg.genre_id
                       WHERE sg.song_id = s.id
                       ORDER BY g.name
                   ) AS genres
            FROM songs s
            LEFT JOIN LATERAL (
                SELECT a.name
                FROM song_artists sa
                JOIN artists a ON a.id = sa.artist_id
                WHERE sa.song_id = s.id AND sa.role = 'primary'
                ORDER BY a.name
                LIMIT 1
            ) artist ON TRUE
            WHERE s.youtube_video_id IS NOT NULL
              AND btrim(s.youtube_video_id) <> ''
              AND COALESCE(s.duration_seconds, 0) > 0
              AND (
                  SELECT COUNT(*) FROM song_genres sg WHERE sg.song_id = s.id
              ) BETWEEN 1 AND 2
        """)
    ).fetchall()
    catalog = []
    by_id = {}
    for row in catalog_rows:
        names = [name for name in (row.genres or []) if name]
        if not names or len(names) > 2:
            continue
        song = Song(
            song_id=str(row.id),
            title=row.title or "",
            artist=row.artist or "",
            genre=names[0],
            duration_sec=int(row.duration_seconds),
        )
        catalog.append(song)
        by_id[row.id] = row
    listens = db.execute(
        text("""
            SELECT song_id, played_at, listened_seconds
            FROM song_plays
            WHERE user_id = :user_id
              AND finished_at IS NOT NULL
              AND listened_seconds IS NOT NULL
            ORDER BY played_at
        """),
        {"user_id": user_id},
    ).fetchall()
    recommender = ListeningRecommender(catalog)
    for row in listens:
        played_at = row.played_at
        if isinstance(played_at, datetime) and played_at.tzinfo is not None:
            played_at = played_at.replace(tzinfo=None)
        recommender.record(Listen(
            user_id=str(user_id),
            song_id=str(row.song_id),
            played_at=played_at,
            listened_sec=int(row.listened_seconds),
        ))
    book = recommender._users.get(str(user_id))
    if book is None or book.total <= 0:
        return {"songs": [], "reason": "no listening history yet"}
    taste = listening_taste(db, user_id)
    avoid = [
        str(song_id)
        for song_id, row in by_id.items()
        if _hidden_song(row.youtube_video_id, row.artist, taste)
    ]
    picked = recommender.recommend(str(user_id), _clock(db), limit=limit, avoid=avoid)
    songs = []
    for item in picked:
        row = by_id.get(int(item.song.song_id))
        if row is None or _hidden_song(row.youtube_video_id, row.artist, taste):
            continue
        card = _song_card(row, list(row.genres or [])[:2])
        card["score"] = item.score
        card["reasons"] = item.reasons
        songs.append(card)
    return {"songs": songs, "reason": "your listening pattern"}


@likes_router.get("")
def list_likes(
    limit: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_schema(db)
    rows = db.execute(
        text("""
            SELECT sl.video_id, sl.title, sl.artist, sl.thumbnail_url, sl.duration_seconds,
                   sl.song_id, sl.created_at, s.play_count, s.cover_url
            FROM song_likes sl
            LEFT JOIN songs s ON s.id = sl.song_id
            WHERE sl.user_id = :user_id
            ORDER BY sl.created_at DESC
            LIMIT :limit
        """),
        {"user_id": _user_id(current_user), "limit": limit},
    ).fetchall()
    genres = _genres_for(db, [row.song_id for row in rows if row.song_id])
    songs = []
    for row in rows:
        card = {
            "video_id": row.video_id,
            "title": row.title,
            "artist": row.artist,
            "genres": genres.get(row.song_id, []) if row.song_id else [],
            "duration_seconds": row.duration_seconds,
            "thumbnail_url": row.thumbnail_url or _thumbnail(row.video_id, row.cover_url),
            "play_count": row.play_count,
            "liked_at": row.created_at,
        }
        songs.append(card)
    return {"songs": songs}


@likes_router.post("")
def like_song(
    body: LikeCreate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video_id = _check_video_id(body.video_id)
    _ensure_schema(db)
    user_id = _user_id(current_user)
    try:
        song_id = None
        existing = db.execute(
            text("SELECT id FROM songs WHERE youtube_video_id = :video_id"),
            {"video_id": video_id},
        ).scalar()
        if existing:
            song_id = existing
        elif body.title and body.artist:
            song_id = _link_song(
                db, video_id, body.title, body.artist, body.duration_seconds, body.thumbnail_url
            )
        already = db.execute(
            text("""
                SELECT 1 FROM song_likes
                WHERE user_id = :user_id AND video_id = :video_id
            """),
            {"user_id": user_id, "video_id": video_id},
        ).fetchone()
        db.execute(
            text("""
                INSERT INTO song_likes (
                    user_id, video_id, song_id, title, artist, thumbnail_url, duration_seconds
                )
                VALUES (
                    :user_id, :video_id, :song_id, :title, :artist, :thumbnail_url, :duration_seconds
                )
                ON CONFLICT (user_id, video_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    artist = EXCLUDED.artist,
                    thumbnail_url = COALESCE(EXCLUDED.thumbnail_url, song_likes.thumbnail_url),
                    duration_seconds = COALESCE(EXCLUDED.duration_seconds, song_likes.duration_seconds),
                    song_id = COALESCE(EXCLUDED.song_id, song_likes.song_id)
            """),
            {
                "user_id": user_id,
                "video_id": video_id,
                "song_id": song_id,
                "title": body.title.strip()[:255],
                "artist": (body.artist or "").strip()[:255] or None,
                "thumbnail_url": body.thumbnail_url,
                "duration_seconds": body.duration_seconds,
            },
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Could not save the like") from exc
    return {"video_id": video_id, "liked": True, "created": already is None}


@likes_router.delete("/{video_id}")
def unlike_song(
    video_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video_id = _check_video_id(video_id)
    _ensure_schema(db)
    removed = db.execute(
        text("""
            DELETE FROM song_likes
            WHERE user_id = :user_id AND video_id = :video_id
            RETURNING video_id
        """),
        {"user_id": _user_id(current_user), "video_id": video_id},
    ).fetchone()
    db.commit()
    if removed is None:
        raise HTTPException(status_code=404, detail="Like not found")
    return {"video_id": video_id, "liked": False}


@blocks_router.get("")
def list_blocks(
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_schema(db)
    rows = db.execute(
        text("""
            SELECT video_id, title, artist, created_at
            FROM song_blocks
            WHERE user_id = :user_id
            ORDER BY created_at DESC
        """),
        {"user_id": _user_id(current_user)},
    ).fetchall()
    return {
        "songs": [
            {"video_id": row.video_id, "title": row.title, "artist": row.artist, "blocked_at": row.created_at}
            for row in rows if row.video_id
        ],
        "artists": [
            {"artist": row.artist, "blocked_at": row.created_at}
            for row in rows if row.video_id is None and row.artist
        ],
    }


@blocks_router.post("")
def block_target(
    body: BlockCreate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Hide one song, or one artist, from the radio, similar songs, and for-you."""
    video_id = _check_video_id(body.video_id) if body.video_id else None
    artist = (body.artist or "").strip()[:255] or None
    if not video_id and not artist:
        raise HTTPException(status_code=400, detail="Send a video_id or an artist")
    _ensure_schema(db)
    user_id = _user_id(current_user)
    title = (body.title or "").strip()[:255] or None
    try:
        if video_id:
            db.execute(
                text("""
                    INSERT INTO song_blocks (user_id, video_id, title, artist)
                    VALUES (:user_id, :video_id, :title, :artist)
                    ON CONFLICT (user_id, video_id) WHERE video_id IS NOT NULL
                    DO UPDATE SET title = COALESCE(EXCLUDED.title, song_blocks.title),
                                  artist = COALESCE(EXCLUDED.artist, song_blocks.artist),
                                  created_at = NOW()
                """),
                {"user_id": user_id, "video_id": video_id, "title": title, "artist": artist},
            )
        elif artist:
            db.execute(
                text("""
                    INSERT INTO song_blocks (user_id, artist)
                    VALUES (:user_id, :artist)
                    ON CONFLICT (user_id, lower(artist)) WHERE artist IS NOT NULL AND video_id IS NULL
                    DO UPDATE SET artist = EXCLUDED.artist, created_at = NOW()
                """),
                {"user_id": user_id, "artist": artist},
            )
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Could not save that block") from exc
    return {"video_id": video_id, "artist": artist, "blocked": True}


@blocks_router.delete("/songs/{video_id}")
def unblock_song(
    video_id: str,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    video_id = _check_video_id(video_id)
    _ensure_schema(db)
    removed = db.execute(
        text("""
            DELETE FROM song_blocks
            WHERE user_id = :user_id AND video_id = :video_id
            RETURNING video_id
        """),
        {"user_id": _user_id(current_user), "video_id": video_id},
    ).fetchone()
    db.commit()
    if removed is None:
        raise HTTPException(status_code=404, detail="That song is not hidden")
    return {"video_id": video_id, "blocked": False}


@blocks_router.delete("/artists")
def unblock_artist(
    artist: str = Query(..., min_length=1, max_length=255),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_schema(db)
    removed = db.execute(
        text("""
            DELETE FROM song_blocks
            WHERE user_id = :user_id
              AND video_id IS NULL
              AND lower(artist) = lower(:artist)
            RETURNING artist
        """),
        {"user_id": _user_id(current_user), "artist": artist.strip()},
    ).fetchone()
    db.commit()
    if removed is None:
        raise HTTPException(status_code=404, detail="That artist is not hidden")
    return {"artist": removed.artist, "blocked": False}


@searches_router.get("")
def recent_searches(
    limit: int = Query(20, ge=1, le=30),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_schema(db)
    rows = db.execute(
        text("""
            SELECT query, created_at
            FROM search_history
            WHERE user_id = :user_id
            ORDER BY created_at DESC
            LIMIT :limit
        """),
        {"user_id": _user_id(current_user), "limit": limit},
    ).fetchall()
    return {"searches": [{"query": row.query, "searched_at": row.created_at} for row in rows]}
