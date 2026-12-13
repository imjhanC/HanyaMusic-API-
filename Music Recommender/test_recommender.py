"""Proofs for the listening-pattern recommender. Uses only this folder."""

import unittest
from datetime import datetime

from recommender import Listen, ListeningRecommender, Song


def catalog() -> list[Song]:
    return [
        Song("jazz-1", "Blue Hour", "Mina Cole", "jazz", 200),
        Song("jazz-2", "Night Window", "Mina Cole", "jazz", 210),
        Song("jazz-3", "After Hours", "Len Hart", "jazz", 180),
        Song("jazz-skip", "Wrong Turn", "Len Hart", "jazz", 190),
        Song("pop-1", "Sunrise Radio", "Ada Quinn", "pop", 180),
        Song("pop-2", "Bright Kitchen", "Ada Quinn", "pop", 200),
        Song("pop-3", "Monday Mile", "Noah Peck", "pop", 190),
        Song("metal-1", "Iron Venue", "North Gate", "metal", 220),
        Song("metal-2", "Last Call Amp", "North Gate", "metal", 230),
        Song("acoustic-1", "Slow Sunday", "Ivy Lane", "acoustic", 200),
        Song("acoustic-2", "Window Light", "Ivy Lane", "acoustic", 210),
    ]


def full(user: str, song: str, when: datetime, duration: int = 200) -> Listen:
    return Listen(user, song, when, duration)


class ListeningPatternTests(unittest.TestCase):
    def test_time_of_day_changes_the_recommendation(self):
        engine = ListeningRecommender(catalog())
        listens = []
        for day in range(1, 15):
            listens.append(full("nia", "jazz-1", datetime(2026, 6, day, 23, 10), 200))
            listens.append(full("nia", "jazz-2", datetime(2026, 6, day, 23, 30), 210))
            listens.append(full("nia", "pop-1", datetime(2026, 6, day, 8, 5), 180))
            listens.append(full("nia", "pop-2", datetime(2026, 6, day, 8, 20), 200))
        engine.record_many(listens)

        night = [item.song.genre for item in engine.recommend("nia", datetime(2026, 6, 20, 23, 0), limit=4)]
        morning = [item.song.genre for item in engine.recommend("nia", datetime(2026, 6, 22, 8, 0), limit=4)]

        self.assertEqual(set(night[:3]), {"jazz"})
        self.assertEqual(set(morning[:3]), {"pop"})
        self.assertIn("23:00", engine.recommend("nia", datetime(2026, 6, 20, 23, 0), limit=1)[0].reasons[0])

    def test_weekend_and_weekday_mornings_stay_separate(self):
        engine = ListeningRecommender(catalog())
        listens = []
        for day in (1, 2, 3, 4, 7, 8, 9, 10):  # June 2026 weekdays are Mon-Fri except 6-7, 13-14
            stamp = datetime(2026, 6, day, 9, 0)
            if stamp.weekday() < 5:
                listens.append(full("nia", "pop-3", stamp, 190))
        for day in (6, 7, 13, 14, 20, 21):
            listens.append(full("nia", "acoustic-1", datetime(2026, 6, day, 9, 15), 200))
            listens.append(full("nia", "acoustic-2", datetime(2026, 6, day, 9, 40), 210))
        engine.record_many(listens)

        sunday = engine.recommend("nia", datetime(2026, 6, 28, 9, 0), limit=2)
        monday = engine.recommend("nia", datetime(2026, 6, 29, 9, 0), limit=2)
        self.assertEqual(sunday[0].song.genre, "acoustic")
        self.assertEqual(monday[0].song.genre, "pop")

    def test_skipped_song_ranks_below_songs_they_finish(self):
        engine = ListeningRecommender(catalog())
        listens = []
        for day in range(1, 8):
            listens.append(full("nia", "jazz-1", datetime(2026, 6, day, 23, 0), 200))
            listens.append(full("nia", "jazz-3", datetime(2026, 6, day, 23, 20), 180))
            listens.append(Listen("nia", "jazz-skip", datetime(2026, 6, day, 23, 40), 8))
        engine.record_many(listens)

        night = engine.recommend("nia", datetime(2026, 6, 18, 23, 5), limit=6)
        ids = [item.song.song_id for item in night]
        self.assertLess(ids.index("jazz-1"), ids.index("jazz-skip"))
        self.assertLess(ids.index("jazz-3"), ids.index("jazz-skip"))
        skipped = next(item for item in night if item.song.song_id == "jazz-skip")
        self.assertTrue(any("leave this song early" in reason for reason in skipped.reasons))

    def test_users_do_not_share_taste(self):
        engine = ListeningRecommender(catalog())
        for day in range(1, 10):
            engine.record(full("nia", "jazz-1", datetime(2026, 6, day, 22, 0), 200))
            engine.record(full("leo", "metal-1", datetime(2026, 6, day, 22, 0), 220))
        nia = engine.recommend("nia", datetime(2026, 6, 18, 22, 10), limit=1)[0]
        leo = engine.recommend("leo", datetime(2026, 6, 18, 22, 10), limit=1)[0]
        self.assertEqual(nia.song.genre, "jazz")
        self.assertEqual(leo.song.genre, "metal")

    def test_just_played_song_is_not_the_next_pick(self):
        engine = ListeningRecommender(catalog())
        for day in range(1, 8):
            engine.record(full("nia", "jazz-1", datetime(2026, 6, day, 23, 0), 200))
            engine.record(full("nia", "jazz-3", datetime(2026, 6, day, 23, 20), 180))
        engine.record(full("nia", "jazz-1", datetime(2026, 6, 18, 23, 0), 200))
        nxt = engine.recommend("nia", datetime(2026, 6, 18, 23, 10), limit=1)[0]
        self.assertNotEqual(nxt.song.song_id, "jazz-1")
        self.assertEqual(nxt.song.genre, "jazz")

    def test_new_user_gets_a_list_without_another_users_reasons(self):
        engine = ListeningRecommender(catalog())
        engine.record(full("leo", "metal-1", datetime(2026, 6, 2, 22, 0), 220))
        recs = engine.recommend("new", datetime(2026, 6, 2, 22, 0), limit=3)
        self.assertEqual(len(recs), 3)
        self.assertTrue(all("no listening history" in item.reasons[0] for item in recs))

    def test_study_reports_peak_hour_and_skip(self):
        engine = ListeningRecommender(catalog())
        for day in range(1, 6):
            engine.record(full("nia", "pop-1", datetime(2026, 6, day, 8, 0), 180))
            engine.record(Listen("nia", "pop-2", datetime(2026, 6, day, 8, 30), 5))
        pattern = engine.study("nia")
        self.assertIn(8, pattern.peak_hours)
        self.assertIn("pop-2", pattern.skipped_songs)
        self.assertGreater(pattern.completion_rate, 0)
        self.assertLess(pattern.completion_rate, 1)


if __name__ == "__main__":
    unittest.main()
