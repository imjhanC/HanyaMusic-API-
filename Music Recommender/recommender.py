"""Standalone listening-pattern recommender.

This prototype does not import or call the HanyaMusic API. It only sees the
catalog and listen events you give it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Optional


def _day_kind(moment: datetime) -> str:
    return "weekend" if moment.weekday() >= 5 else "weekday"


def _hour_bucket(hour: int) -> int:
    return hour % 24


@dataclass(frozen=True)
class Song:
    song_id: str
    title: str
    artist: str
    genre: str
    duration_sec: int


@dataclass(frozen=True)
class Listen:
    """One play. listened_sec is how long they actually stayed on the song."""

    user_id: str
    song_id: str
    played_at: datetime
    listened_sec: int


@dataclass
class Recommendation:
    song: Song
    score: float
    reasons: list[str]


@dataclass
class ListeningPattern:
    user_id: str
    listen_count: int
    completion_rate: float
    peak_hours: list[int]
    taste_by_context: dict[str, list[tuple[str, float]]]
    skipped_songs: list[str]


@dataclass
class _WeightBook:
    """Positive credit and skip counts, split by weekend/weekday and hour."""

    genre: dict[tuple[str, int], dict[str, float]] = field(default_factory=dict)
    artist: dict[tuple[str, int], dict[str, float]] = field(default_factory=dict)
    song: dict[tuple[str, int], dict[str, float]] = field(default_factory=dict)
    context_total: dict[tuple[str, int], float] = field(default_factory=dict)
    genre_all: dict[str, float] = field(default_factory=dict)
    artist_all: dict[str, float] = field(default_factory=dict)
    total: float = 0.0
    skips: dict[str, int] = field(default_factory=dict)
    plays: int = 0
    completed: int = 0
    recent: list[str] = field(default_factory=list)


class ListeningRecommender:
    """Score the catalog from how long, how often, and when a user listens."""

    def __init__(self, catalog: Iterable[Song]):
        self.catalog = {song.song_id: song for song in catalog}
        self._users: dict[str, _WeightBook] = {}

    def record(self, listen: Listen) -> None:
        song = self.catalog.get(listen.song_id)
        if song is None or song.duration_sec <= 0 or listen.listened_sec < 0:
            return
        book = self._users.setdefault(listen.user_id, _WeightBook())
        book.plays += 1
        book.recent.append(song.song_id)
        book.recent = book.recent[-8:]
        ratio = min(listen.listened_sec / song.duration_sec, 1.5)
        if ratio < 0.2:
            book.skips[song.song_id] = book.skips.get(song.song_id, 0) + 1
            return
        credit = 1.25 if ratio >= 0.75 else ratio
        if ratio >= 0.75:
            book.completed += 1
        self._add_credit(book, song, listen.played_at, credit)

    def record_many(self, listens: Iterable[Listen]) -> None:
        for listen in listens:
            self.record(listen)

    def study(self, user_id: str) -> ListeningPattern:
        book = self._users.get(user_id, _WeightBook())
        hours: dict[int, float] = {}
        for (day_kind, hour), total in book.context_total.items():
            hours[hour] = hours.get(hour, 0.0) + total
        peak = [hour for hour, _weight in sorted(hours.items(), key=lambda item: (-item[1], item[0]))[:3]]
        taste: dict[str, list[tuple[str, float]]] = {}
        grouped: dict[str, dict[str, float]] = {}
        grouped_total: dict[str, float] = {}
        for (day_kind, hour), genres in book.genre.items():
            label = f"{day_kind} {hour:02d}:00"
            bucket = grouped.setdefault(label, {})
            for genre, weight in genres.items():
                bucket[genre] = bucket.get(genre, 0.0) + weight
            grouped_total[label] = grouped_total.get(label, 0.0) + book.context_total.get((day_kind, hour), 0.0)
        for label, genres in grouped.items():
            total = grouped_total.get(label) or 1.0
            ranked = sorted(genres.items(), key=lambda item: (-item[1], item[0]))[:3]
            taste[label] = [(genre, round(weight / total, 3)) for genre, weight in ranked]
        skipped = [song_id for song_id, count in sorted(book.skips.items(), key=lambda item: -item[1]) if count >= 1]
        rate = (book.completed / book.plays) if book.plays else 0.0
        return ListeningPattern(
            user_id=user_id,
            listen_count=book.plays,
            completion_rate=round(rate, 3),
            peak_hours=peak,
            taste_by_context=taste,
            skipped_songs=skipped,
        )

    def recommend(
        self,
        user_id: str,
        at: datetime,
        limit: int = 10,
        avoid: Optional[Iterable[str]] = None,
    ) -> list[Recommendation]:
        limit = max(1, limit)
        blocked = set(avoid or [])
        book = self._users.get(user_id)
        ranked: list[Recommendation] = []
        for song in self.catalog.values():
            if song.song_id in blocked:
                continue
            score, reasons = self._score(book, song, at)
            ranked.append(Recommendation(song=song, score=round(score, 4), reasons=reasons))
        ranked.sort(key=lambda item: (-item.score, item.song.title))
        picked: list[Recommendation] = []
        artist_counts: dict[str, int] = {}
        for item in ranked:
            if artist_counts.get(item.song.artist, 0) >= 2:
                continue
            picked.append(item)
            artist_counts[item.song.artist] = artist_counts.get(item.song.artist, 0) + 1
            if len(picked) >= limit:
                break
        if len(picked) < limit:
            chosen = {item.song.song_id for item in picked}
            for item in ranked:
                if item.song.song_id in chosen:
                    continue
                picked.append(item)
                if len(picked) >= limit:
                    break
        return picked

    def _add_credit(self, book: _WeightBook, song: Song, played_at: datetime, credit: float) -> None:
        day_kind = _day_kind(played_at)
        hour = _hour_bucket(played_at.hour)
        # Neighboring hours share some credit so 21:00 still informs 22:00.
        for offset, share in ((0, 1.0), (-1, 0.35), (1, 0.35)):
            key = (day_kind, _hour_bucket(hour + offset))
            amount = credit * share
            book.context_total[key] = book.context_total.get(key, 0.0) + amount
            self._bump(book.genre.setdefault(key, {}), song.genre, amount)
            self._bump(book.artist.setdefault(key, {}), song.artist, amount)
            self._bump(book.song.setdefault(key, {}), song.song_id, amount)
        book.total += credit
        self._bump(book.genre_all, song.genre, credit)
        self._bump(book.artist_all, song.artist, credit)

    def _score(self, book: Optional[_WeightBook], song: Song, at: datetime) -> tuple[float, list[str]]:
        if book is None or book.total <= 0:
            return 0.01, ["no listening history yet"]
        day_kind = _day_kind(at)
        hour = _hour_bucket(at.hour)
        exact = (day_kind, hour)
        reasons: list[str] = []
        context_total = book.context_total.get(exact, 0.0)
        if context_total >= 2.0:
            genre_share = book.genre.get(exact, {}).get(song.genre, 0.0) / context_total
            artist_share = book.artist.get(exact, {}).get(song.artist, 0.0) / context_total
            song_share = book.song.get(exact, {}).get(song.song_id, 0.0) / context_total
            reasons.append(f"matches your {day_kind} {hour:02d}:00 taste")
            score = 3.0 * genre_share + 1.6 * artist_share + 0.5 * song_share
        else:
            genre_share = book.genre_all.get(song.genre, 0.0) / book.total
            artist_share = book.artist_all.get(song.artist, 0.0) / book.total
            reasons.append("not enough plays at this time, using overall taste")
            score = 2.0 * genre_share + 1.0 * artist_share
        skips = book.skips.get(song.song_id, 0)
        if skips:
            score -= min(1.5, 0.6 * skips)
            reasons.append(f"you often leave this song early ({skips} skips)")
        if book.recent and song.song_id == book.recent[-1]:
            score -= 1.0
            reasons.append("just played")
        elif song.song_id in book.recent[-3:]:
            score -= 0.35
            reasons.append("played a moment ago")
        return score, reasons

    @staticmethod
    def _bump(bucket: dict[str, float], key: str, amount: float) -> None:
        bucket[key] = bucket.get(key, 0.0) + amount
