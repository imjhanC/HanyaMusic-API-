"""Walk through the prototype with more than one listener and one clock time."""

import unittest
from datetime import datetime

from recommender import Listen, ListeningRecommender, Recommendation
from test_recommender import ListeningPatternTests, catalog


def play(engine: ListeningRecommender, user: str, song: str, day: int, hour: int, minute: int, heard: int) -> None:
    engine.record(Listen(user, song, datetime(2026, 6, day, hour, minute), heard))


def feed(engine: ListeningRecommender, last_day: int) -> None:
    for day in range(1, last_day + 1):
        play(engine, "nia", "jazz-1", day, 23, 10, 200)
        play(engine, "nia", "jazz-2", day, 23, 30, 210)
        play(engine, "nia", "jazz-skip", day, 23, 50, 8)
        play(engine, "nia", "pop-1", day, 8, 5, 180)
        play(engine, "nia", "pop-2", day, 8, 25, 200)
        if datetime(2026, 6, day).weekday() >= 5:
            play(engine, "nia", "acoustic-1", day, 9, 0, 200)
            play(engine, "nia", "acoustic-2", day, 9, 30, 210)
        play(engine, "leo", "metal-1", day, 22, 5, 220)
        play(engine, "leo", "metal-2", day, 22, 40, 230)


def line(item: Recommendation) -> str:
    extra = ""
    if len(item.reasons) > 1:
        extra = " | " + "; ".join(item.reasons[1:])
    return f"    {item.score:6.2f}  {item.song.title:<16} {item.song.genre:<9} {item.reasons[0]}{extra}"


def show_learning() -> None:
    print("1. Taste appears after a few days, not after one lucky play")
    for days in (1, 3, 14):
        engine = ListeningRecommender(catalog())
        feed(engine, days)
        morning = engine.recommend("nia", datetime(2026, 6, 22, 8, 0), limit=1)[0]
        night = engine.recommend("nia", datetime(2026, 6, 22, 23, 0), limit=1)[0]
        print(f"  after {days:2d} days   08:00 {morning.song.genre:<9} {morning.score:5.2f}    23:00 {night.song.genre:<9} {night.score:5.2f}")


def show_day(engine: ListeningRecommender) -> None:
    print("\n2. Monday 22 June, same person, different hours")
    for hour in (0, 7, 8, 9, 12, 15, 18, 22, 23):
        top = engine.recommend("nia", datetime(2026, 6, 22, hour, 0), limit=1)[0]
        print(f"  {hour:02d}:00  {top.song.genre:<9} {top.song.title:<16} {top.score:5.2f}  {top.reasons[0]}")


def show_weekend(engine: ListeningRecommender) -> None:
    print("\n3. Same morning hour, weekday versus Sunday")
    monday = engine.recommend("nia", datetime(2026, 6, 22, 9, 0), limit=3)
    sunday = engine.recommend("nia", datetime(2026, 6, 21, 9, 0), limit=3)
    print("  Monday 09:00")
    for item in monday:
        print(line(item))
    print("  Sunday 09:00")
    for item in sunday:
        print(line(item))


def show_neighbors(engine: ListeningRecommender) -> None:
    print("\n4. A 23:00 habit covers 22:00 and 00:00. 21:00 is too far and uses overall taste")
    for hour in (15, 21, 22, 23, 0):
        top = engine.recommend("nia", datetime(2026, 6, 22, hour, 0), limit=1)[0]
        print(f"  {hour:02d}:00  {top.song.genre:<9} {top.reasons[0]}")


def show_skips(engine: ListeningRecommender) -> None:
    print("\n5. At 23:00 the jazz she finishes stays above the jazz she skips")
    for item in engine.recommend("nia", datetime(2026, 6, 22, 23, 0), limit=6):
        if item.song.genre != "jazz":
            continue
        print(line(item))


def show_users(engine: ListeningRecommender) -> None:
    print("\n6. Two people at 22:00 do not get each other's music")
    for user in ("nia", "leo"):
        print(f"  {user}")
        for item in engine.recommend(user, datetime(2026, 6, 18, 22, 0), limit=2):
            print(line(item))


def show_half_listen() -> None:
    print("\n7. Hearing half a song counts less than finishing it")
    engine = ListeningRecommender(catalog())
    for day in range(1, 8):
        play(engine, "sam", "pop-1", day, 18, 0, 180)
        play(engine, "sam", "pop-3", day, 18, 20, 80)
    for item in engine.recommend("sam", datetime(2026, 6, 22, 18, 0), limit=3):
        print(line(item))


def show_empty() -> None:
    print("\n8. A new listener is not given someone else's history")
    engine = ListeningRecommender(catalog())
    feed(engine, 14)
    for item in engine.recommend("new", datetime(2026, 6, 22, 23, 0), limit=2):
        print(line(item))


def show_pattern(engine: ListeningRecommender) -> None:
    pattern = engine.study("nia")
    print("\n9. What the study step stores for Nia")
    print(f"  plays {pattern.listen_count}   finished {pattern.completion_rate:.0%}   skipped {', '.join(pattern.skipped_songs)}")
    print(f"  busiest hours {', '.join(f'{hour:02d}:00' for hour in pattern.peak_hours)}")
    interesting = (
        "weekday 08:00",
        "weekday 09:00",
        "weekday 15:00",
        "weekday 23:00",
        "weekend 09:00",
        "weekend 23:00",
    )
    for label in interesting:
        genres = pattern.taste_by_context.get(label)
        if not genres:
            print(f"  {label}: no strong pattern, falls back to overall taste")
            continue
        summary = ", ".join(f"{genre} {share:.0%}" for genre, share in genres)
        print(f"  {label}: {summary}")


if __name__ == "__main__":
    show_learning()
    trained = ListeningRecommender(catalog())
    feed(trained, 14)
    show_day(trained)
    show_weekend(trained)
    show_neighbors(trained)
    show_skips(trained)
    show_users(trained)
    show_half_listen()
    show_empty()
    show_pattern(trained)
    print("\nTests")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ListeningPatternTests)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
