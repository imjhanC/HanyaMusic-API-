"""Read-only proof of which recommenders this database can support.

Does not write to Postgres and does not register any API route.
"""

from __future__ import annotations

import math
import sys
from collections import defaultdict
from pathlib import Path

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from SQLconn import SessionLocal  # noqa: E402


FEATURE_NAMES = (
    "energy",
    "danceability",
    "valence",
    "acousticness",
    "instrumentalness",
    "speechiness",
    "liveness",
    "tempo",
    "loudness",
)


def _rows(db, sql, **params):
    return db.execute(text(sql), params).fetchall()


def _one(db, sql, **params):
    return db.execute(text(sql), params).one()


def load_catalog(db):
    songs = {}
    for row in _rows(
        db,
        """
        SELECT s.id, s.title, s.play_count, s.youtube_video_id, s.duration_seconds,
               artist.name AS artist,
               COALESCE(genres.names, '') AS genres
        FROM songs s
        LEFT JOIN LATERAL (
            SELECT a.name
            FROM song_artists sa
            JOIN artists a ON a.id = sa.artist_id
            WHERE sa.song_id = s.id
            ORDER BY CASE WHEN sa.role = 'primary' THEN 0 ELSE 1 END, a.name
            LIMIT 1
        ) artist ON TRUE
        LEFT JOIN LATERAL (
            SELECT string_agg(g.name, ', ' ORDER BY g.name) AS names
            FROM song_genres sg
            JOIN genres g ON g.id = sg.genre_id
            WHERE sg.song_id = s.id
        ) genres ON TRUE
        """,
    ):
        songs[row.id] = {
            "id": row.id,
            "title": row.title,
            "artist": row.artist or "",
            "genres": [part for part in (row.genres or "").split(", ") if part],
            "play_count": row.play_count or 0,
            "youtube_video_id": row.youtube_video_id,
            "duration_seconds": row.duration_seconds,
        }
    genre_ids = defaultdict(set)
    for row in _rows(db, "SELECT song_id, genre_id FROM song_genres"):
        genre_ids[row.song_id].add(row.genre_id)
    features = {}
    for row in _rows(
        db,
        """
        SELECT song_id, energy, danceability, valence, acousticness,
               instrumentalness, speechiness, liveness, tempo, loudness
        FROM song_features
        """,
    ):
        values = {name: getattr(row, name) for name in FEATURE_NAMES}
        if any(values[name] is None for name in FEATURE_NAMES):
            continue
        features[row.song_id] = values
    plays = _rows(
        db,
        """
        SELECT id, song_id, played_at
        FROM song_plays
        ORDER BY played_at, id
        """,
    )
    return songs, genre_ids, features, plays


def _label(song):
    artist = f" — {song['artist']}" if song["artist"] else ""
    genres = ", ".join(song["genres"]) if song["genres"] else "no genre"
    return f"{song['title']}{artist}  [{genres}]"


def popularity(songs, limit=8):
    ranked = sorted(songs.values(), key=lambda song: (-song["play_count"], song["title"]))
    return [song for song in ranked if song["play_count"] > 0][:limit]


def by_genre(songs, genre_ids, seed_id, limit=5):
    mine = genre_ids.get(seed_id) or set()
    if not mine:
        return []
    scored = []
    for song_id, tags in genre_ids.items():
        if song_id == seed_id:
            continue
        shared = len(mine & tags)
        if shared:
            scored.append((shared, songs[song_id]["play_count"], -song_id, song_id))
    scored.sort(reverse=True)
    return [(songs[song_id], shared) for shared, _plays, _neg, song_id in scored[:limit]]


def _scales(features):
    scales = {}
    for name in ("tempo", "loudness"):
        values = [row[name] for row in features.values()]
        low, high = min(values), max(values)
        scales[name] = (low, high if high != low else low + 1)
    return scales


def _vector(row, scales):
    vector = []
    for name in FEATURE_NAMES:
        value = row[name]
        if name in scales:
            low, high = scales[name]
            value = (value - low) / (high - low)
        vector.append(value)
    return vector


def _cosine(left, right):
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


def by_sound(songs, features, seed_id, limit=5):
    if seed_id not in features:
        return []
    scales = _scales(features)
    seed = _vector(features[seed_id], scales)
    scored = []
    for song_id, row in features.items():
        if song_id == seed_id or song_id not in songs:
            continue
        scored.append((_cosine(seed, _vector(row, scales)), song_id))
    scored.sort(reverse=True)
    return [(songs[song_id], round(score, 3)) for score, song_id in scored[:limit]]


def by_session(songs, plays, seed_id, window_minutes=45, limit=5):
    moments = [play.played_at for play in plays if play.song_id == seed_id]
    if not moments:
        return []
    counts = defaultdict(int)
    for play in plays:
        if play.song_id == seed_id:
            continue
        for moment in moments:
            gap = abs((play.played_at - moment).total_seconds()) / 60
            if gap <= window_minutes:
                counts[play.song_id] += 1
                break
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [(songs[song_id], count) for song_id, count in ranked[:limit] if song_id in songs]


def playlist_neighbors(db, seed_video, limit=5):
    rows = _rows(
        db,
        """
        SELECT other.video_id,
               MAX(other.title) AS title,
               MAX(other.artist) AS artist,
               COUNT(DISTINCT other.playlist_id) AS lists
        FROM playlist_tracks seed
        JOIN playlist_tracks other
          ON other.playlist_id = seed.playlist_id
         AND other.video_id <> seed.video_id
        WHERE seed.video_id = :video
        GROUP BY other.video_id
        ORDER BY lists DESC, title
        LIMIT :limit
        """,
        video=seed_video,
        limit=limit,
    )
    return [(row.title, row.artist or "", row.video_id, row.lists) for row in rows]


def column_exists(db, table, column):
    return bool(
        _one(
            db,
            """
            SELECT COUNT(*)
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = :table AND column_name = :column
            """,
            table=table,
            column=column,
        )[0]
    )


def show_list(title, rows):
    print(f"\n{title}")
    if not rows:
        print("  (nothing to recommend)")
        return
    for row in rows:
        print(f"  {row}")


def main():
    db = SessionLocal()
    try:
        songs, genre_ids, features, plays = load_catalog(db)
        facts = _one(
            db,
            """
            SELECT
              (SELECT COUNT(*) FROM users) AS users,
              (SELECT COUNT(*) FROM songs) AS songs,
              (SELECT COUNT(DISTINCT song_id) FROM song_genres) AS with_genre,
              (SELECT COUNT(*) FROM song_features) AS with_features,
              (SELECT COUNT(*) FROM song_plays) AS plays,
              (SELECT COUNT(DISTINCT song_id) FROM song_plays) AS played_songs,
              (SELECT COUNT(DISTINCT date_trunc('day', played_at)) FROM song_plays) AS play_days,
              (SELECT MIN(played_at) FROM song_plays) AS first_play,
              (SELECT MAX(played_at) FROM song_plays) AS last_play,
              (SELECT COUNT(*) FROM playlist_tracks) AS playlist_tracks,
              (SELECT COUNT(DISTINCT user_id) FROM playlists p
                 WHERE EXISTS (SELECT 1 FROM playlist_tracks t WHERE t.playlist_id = p.id)
              ) AS users_with_tracks
            """,
        )
        shared_videos = _one(
            db,
            """
            SELECT COUNT(*) FROM (
              SELECT pt.video_id
              FROM playlist_tracks pt
              JOIN playlists p ON p.id = pt.playlist_id
              GROUP BY pt.video_id
              HAVING COUNT(DISTINCT p.user_id) > 1
            ) shared
            """,
        )[0]
        close_gaps = _one(
            db,
            """
            WITH ordered AS (
              SELECT played_at, LAG(played_at) OVER (ORDER BY played_at) AS prev
              FROM song_plays
            )
            SELECT
              COUNT(*) FILTER (WHERE prev IS NOT NULL) AS gaps,
              COUNT(*) FILTER (
                WHERE prev IS NOT NULL AND played_at - prev <= interval '30 minutes'
              ) AS within_30
            FROM ordered
            """,
        )
        has_user = column_exists(db, "song_plays", "user_id")
        has_heard = column_exists(db, "song_plays", "listened_seconds")

        print("What the database holds")
        print(
            f"  {facts.songs} songs, {facts.with_genre} with a genre, "
            f"{facts.with_features} with audio features"
        )
        print(
            f"  {facts.plays} plays of {facts.played_songs} songs, "
            f"across {facts.play_days} days ({facts.first_play} to {facts.last_play})"
        )
        print(
            f"  {facts.users} users, {facts.users_with_tracks} of them saved playlist tracks "
            f"({facts.playlist_tracks} tracks). Songs saved by more than one user: {shared_videos}"
        )
        print(
            f"  song_plays.user_id exists: {has_user}. "
            f"song_plays.listened_seconds exists: {has_heard}"
        )
        print(
            f"  plays that follow another play within 30 minutes: "
            f"{close_gaps.within_30} of {close_gaps.gaps}"
        )
        print("  plays by hour:")
        for row in _rows(
            db,
            """
            SELECT EXTRACT(HOUR FROM played_at)::int AS hour, COUNT(*) AS n
            FROM song_plays
            GROUP BY 1
            ORDER BY 1
            """,
        ):
            print(f"    {row.hour:02d}:00  {row.n}")

        show_list(
            "1. Popular chart — works now, one list for everyone",
            [f"{song['play_count']:3}  {_label(song)}" for song in popularity(songs)],
        )

        seeds = [18, 43]
        for seed_id in seeds:
            seed = songs[seed_id]
            print(f"\nSeed: {_label(seed)}  (id {seed_id}, plays {seed['play_count']})")
            show_list(
                "  Same genre",
                [f"shared {shared}  {_label(song)}" for song, shared in by_genre(songs, genre_ids, seed_id)],
            )
            sound = by_sound(songs, features, seed_id, limit=12)
            seed_title = seed["title"].casefold()
            different = [
                (song, score)
                for song, score in sound
                if seed_title not in song["title"].casefold()
                and song["title"].casefold() not in seed_title
            ]
            show_list(
                "  Similar sound, other songs (copies of this title removed)",
                [f"{score:.3f}  {_label(song)}" for song, score in different[:5]],
            )
            show_list(
                "  Heard in the same 45 minutes (global log, not a person)",
                [f"together {count}  {_label(song)}" for song, count in by_session(songs, plays, seed_id)],
            )

        whiplash = "jWQx2f-CErU"
        show_list(
            "2. Same playlist as aespa Whiplash — only songs already saved beside it",
            [
                f"on {lists} playlist(s)  {title} — {artist}"
                for title, artist, _video, lists in playlist_neighbors(db, whiplash)
            ],
        )

        print("\nVerdict")
        print("  Can build now")
        print("    - a global popular chart from play_count")
        print("    - same-genre neighbors, for the songs that have a genre")
        print("    - sound-alike neighbors, for the songs that have audio features")
        print("    - next-song-from-the-same-session, as one shared station")
        print("    - more tracks from a playlist the user already saved")
        print("  Cannot build from this database yet")
        print("    - a different list per user: plays have no user_id")
        print("    - morning versus night taste per person: no user, and most plays are one hour")
        print("    - skip or half-listen ranking: there is no listened_seconds")
        print("    - people-who-like-you collaborative filtering: only 2 songs are saved by 2 users")
        print("  To unlock the listening-pattern prototype, record user_id and listened_seconds on each play")
    finally:
        db.close()


if __name__ == "__main__":
    main()
