"""Standalone test for the song RAG store and recommendation lookup.

Not wired into the API. From the project root:

    ./venv/bin/python "Songs RAG Service/test_song_rag.py" --song "Count On Me" --artist aespa
"""

import argparse
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sqlalchemy import text

from songRag import SongRag, session

SAMPLE = {
    "title": "Count On Me",
    "artist": "aespa",
    "youtube_video_id": "VI2Juh18UbM",
    "duration_seconds": 213,
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Store one playing song and print recommendations.")
    parser.add_argument("--song", help="Song title")
    parser.add_argument("--artist", help="Artist name")
    args = parser.parse_args()
    if bool(args.song) != bool(args.artist):
        parser.error("pass both --song and --artist")

    rag = SongRag()
    db = session()
    try:
        rag.ensure_schema(db)
        playing = None
        if args.song and args.artist:
            playing = {"title": args.song, "artist": args.artist}
            print(f"playing from command: {playing['title']} / {playing['artist']}")
        else:
            user = db.execute(text("SELECT id, username FROM users ORDER BY id LIMIT 1")).fetchone()
            if user is not None:
                playing = rag.latest_playing_for_user(db, user.id)
                print(f"user: {user.username} (id {user.id})")
            if playing is None:
                playing = dict(SAMPLE)
                print("no playlist track found, using sample song")
            else:
                print(f"playing from playlist: {playing['title']} / {playing['artist']}")

        stored = rag.ingest_playing(db, **playing)
        print(f"stored song id {stored['id']}: {stored['title']} / {stored['artist']}")
        print(f"genres: {', '.join(stored['genres']) or '(none)'}")
        print(f"description: {(stored['description'] or '')[:240]}")
        print(f"similar songs stored: {len(stored['similar_song_ids'])}")

        if not stored["genres"] and not stored["description"]:
            print("FAIL: song was stored without genre or description")
            return 1

        recommendations = rag.recommend(db, stored["id"])
        if not recommendations:
            print("FAIL: no recommendation retrieved")
            return 1
        print("recommendations:")
        for item in recommendations:
            genres = ", ".join(item["genres"])
            print(f"  - {item['title']} / {item['artist']} | shared {item['shared_genres']} | {genres}")
        print("PASS")
        return 0
    except Exception as exc:
        db.rollback()
        print(f"FAIL: {exc}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
