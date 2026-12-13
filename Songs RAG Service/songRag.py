"""Collect genre, danceability, and BPM for a played song and store them for later lookup."""

import array
import html
import math
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import requests
from sqlalchemy import bindparam, text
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
    "soty",
}
_GENRE_CANONICAL = {
    "kpop": "K-Pop",
    "jpop": "J-Pop",
    "cpop": "C-Pop",
    "rnb": "R&B",
    "rb": "R&B",
    "hiphop": "Hip-Hop",
    "raphiphop": "Hip-Hop",
    "filmsgames": "Soundtrack",
    "filmscores": "Soundtrack",
}
_BROAD_GENRES = {"asian music", "music", "various", "various artists"}
_NOISE_WORDS = {
    "lyrics", "lyric", "easy", "official", "audio", "video", "mv", "visualizer",
    "hd", "hq", "karaoke", "subtitles", "subtitle", "vietsub",
}
_EXACT_NOISE = _NOISE_WORDS | {
    "lirik", "terjemahan", "translation", "translated", "choreography",
    "practice", "nightcore", "sped", "slowed", "reverb", "remix",
    "live", "topic", "cover", "instrumental", "color", "coded",
    "ver", "version", "extended", "loop", "hours", "hour",
}
_UPLOADER_WORDS = {
    "lyric", "lyrics", "lirik", "terjemahan", "translation", "nightcore",
    "remix", "choreography", "official", "topic", "visualizer", "karaoke",
    "cover", "sped", "slowed", "audio", "video", "mv",
}
_GENRE_HINT = re.compile(
    r"pop|hop|rock|rap|jazz|soul|dance|electro|house|metal|folk|country|indie|"
    r"alternative|r&b|rnb|ballad|ost|soundtrack|classical|blues|funk|punk|reggae|"
    r"latin|k-?pop|j-?pop|trap|edm|synth|disco|ambient|hip",
    re.IGNORECASE,
)


class SongRag:
    """Store a playing song's genre and description, then retrieve similar catalog songs."""

    LASTFM_URL = "http://ws.audioscrobbler.com/2.0/"
    SONGFINDER_URL = "https://songfinder.dev"
    SONGFINDER_HEADERS = {
        "User-Agent": "songfinderdev/0.1.0 (+https://songfinder.dev)",
        "X-SongFinder-Client": "cli",
        "Accept": "application/json",
    }

    def __init__(self):
        self.api_key = os.getenv("LASTFM_API_KEY")
        self.itunes_base = os.getenv("ITUNES_BASE_URL", "https://itunes.apple.com")
        self._schema_ready = False
        self._lastfm_blocked = False
        self._itunes_memo = threading.local()
        self._itunes_terms = {}
        self._deezer_terms = {}
        self._deezer_albums = {}
        self._itunes_terms_lock = threading.Lock()

    FEATURE_FIELDS = (
        "energy",
        "danceability",
        "valence",
        "tempo",
        "acousticness",
        "instrumentalness",
        "speechiness",
        "liveness",
        "loudness",
    )

    def ensure_schema(self, db: Session) -> None:
        if self._schema_ready:
            return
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
        statements.append(
            """
            CREATE TABLE IF NOT EXISTS song_features (
                song_id INTEGER PRIMARY KEY REFERENCES songs(id) ON DELETE CASCADE,
                energy REAL,
                danceability REAL,
                valence REAL,
                tempo REAL,
                acousticness REAL,
                instrumentalness REAL,
                speechiness REAL,
                liveness REAL,
                loudness REAL,
                source VARCHAR(40),
                updated_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
        statements.append(
            """
            CREATE TABLE IF NOT EXISTS song_plays (
                id SERIAL PRIMARY KEY,
                song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
                youtube_video_id VARCHAR(20),
                played_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
        statements.append(
            "CREATE INDEX IF NOT EXISTS song_plays_played_at_idx ON song_plays (played_at DESC)"
        )
        statements.append(
            "CREATE INDEX IF NOT EXISTS song_plays_song_id_idx ON song_plays (song_id)"
        )
        for statement in statements:
            db.execute(text(statement))
        self._collapse_duplicate_genres(db)
        db.commit()
        self._schema_ready = True

    def apply_stored(self, db: Session, items: list[dict]) -> None:
        """Copy genre, description, and audio features already saved for these videos."""
        ids = [item.get("videoId") for item in items if item.get("videoId")]
        if not ids:
            return
        stored = self._views_by_video(db, ids)
        for item in items:
            view = stored.get(item.get("videoId"))
            if view:
                item.update(self.public_fields(view))

    def ensure_metadata(
        self,
        db: Session,
        title: str,
        artist: str,
        youtube_video_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        cover_url: Optional[str] = None,
    ) -> dict:
        """Look up genre and audio features, save them, and return the catalog row."""
        self._itunes_memo.cache = {}
        try:
            return self._ensure_metadata_locked(db, title, artist, youtube_video_id, duration_seconds, cover_url)
        finally:
            self._itunes_memo.cache = None

    def _ensure_metadata_locked(
        self,
        db: Session,
        title: str,
        artist: str,
        youtube_video_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        cover_url: Optional[str] = None,
    ) -> dict:
        self.ensure_schema(db)
        raw_title = (title or "").strip()
        title, artist, title_confirmed = self.resolve_identity(raw_title, artist)
        catalog_title = title
        if youtube_video_id:
            existing = self._views_by_video(db, [youtube_video_id]).get(youtube_video_id)
            if existing and existing.get("genres"):
                if not self._features_rich(existing.get("features")):
                    features = self._merge_features(
                        existing.get("features"),
                        self._features_for_song(
                            catalog_title, artist, duration_seconds, existing, raw_title
                        ),
                    )
                    if features and existing.get("id"):
                        self._upsert_features(db, existing["id"], features)
                        db.commit()
                        return self._song_view(db, existing["id"])
                return existing
        info = self.collect_info(catalog_title, artist)
        if duration_seconds:
            info["duration_seconds"] = duration_seconds
        if cover_url:
            info["cover_url"] = cover_url
        if youtube_video_id:
            info["youtube_video_id"] = youtube_video_id
        info["source_title"] = raw_title
        info["title_confirmed"] = title_confirmed
        song_id = self._store_song(db, info, played=False)
        db.commit()
        return self._song_view(db, song_id)

    def record_play(
        self,
        db: Session,
        title: str,
        artist: str,
        youtube_video_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        cover_url: Optional[str] = None,
    ) -> dict:
        """Save genre, danceability, and BPM for a played song, then log the play."""
        self._itunes_memo.cache = {}
        try:
            return self._record_play_locked(db, title, artist, youtube_video_id, duration_seconds, cover_url)
        finally:
            self._itunes_memo.cache = None

    def _record_play_locked(
        self,
        db: Session,
        title: str,
        artist: str,
        youtube_video_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        cover_url: Optional[str] = None,
    ) -> dict:
        self.ensure_schema(db)
        raw_title = (title or "").strip()
        title, artist, title_confirmed = self.resolve_identity(raw_title, artist)
        catalog_title = title
        existing = None
        if youtube_video_id:
            existing = self._views_by_video(db, [youtube_video_id]).get(youtube_video_id)
        if existing and existing.get("genres") and existing.get("id"):
            song_id = existing["id"]
            if not self._features_rich(existing.get("features")):
                features = self._merge_features(
                    existing.get("features"),
                    self._features_for_song(
                        catalog_title, artist, duration_seconds, existing, raw_title
                    ),
                )
                if features:
                    self._upsert_features(db, song_id, features)
            db.commit()
            return self._song_view(db, song_id)

        info = self.collect_info(catalog_title, artist)
        if duration_seconds:
            info["duration_seconds"] = duration_seconds
        if cover_url:
            info["cover_url"] = cover_url
        if youtube_video_id:
            info["youtube_video_id"] = youtube_video_id
        info["source_title"] = raw_title
        info["title_confirmed"] = title_confirmed
        song_id = self._store_song(db, info, played=False)
        db.commit()
        return self._song_view(db, song_id)

    def _insert_play(self, db: Session, song_id: int, youtube_video_id: Optional[str]) -> None:
        db.execute(
            text("""
                INSERT INTO song_plays (song_id, youtube_video_id)
                VALUES (:song_id, :youtube_video_id)
            """),
            {"song_id": song_id, "youtube_video_id": youtube_video_id},
        )

    @staticmethod
    def public_fields(view: dict) -> dict:
        features = view.get("features") or {}
        has_features = any(features.get(name) is not None for name in (
            "energy", "danceability", "valence", "tempo"
        ))
        genres = list(view.get("genres") or [])
        if len(genres) > 2:
            genres = []
        return {
            "genres": genres,
            "description": view.get("description"),
            "album": view.get("album"),
            "features": features if has_features else None,
        }

    def resolve_identity(self, title: str, artist: str) -> tuple[str, str, bool]:
        """Clean the YouTube title, then keep Deezer's name when the performer matches."""
        raw = (title or "").strip()
        given = (artist or "").strip()
        exact = self.exact_song(raw, given)
        if exact:
            self._log_identity(raw, given, exact[0], exact[1])
            return exact[0], exact[1], True
        catalog = self._catalog_title(raw, given)
        if given and self._itunes_song(catalog, given):
            return self._finish_identity(raw, given, catalog, given)
        if " - " in raw:
            left, right = [part.strip() for part in raw.split(" - ", 1)]
            if not (self._same_artist(given, left) or self._same_artist(given, right)):
                options = []
                if self._name_side(left) and not self._noise_side(right):
                    options.append((self._catalog_title(right, left), left))
                if self._name_side(right) and not self._noise_side(left):
                    options.append((self._catalog_title(left, right), right))
                for option_title, performer in options:
                    if option_title and performer and self._itunes_song(option_title, performer):
                        return self._finish_identity(raw, given, option_title, performer)
        found = self._identity_in_title(raw)
        if found:
            return self._finish_identity(raw, given, found[0], found[1])
        return self._finish_identity(raw, given, catalog, given)

    def _finish_identity(self, raw: str, given: str, title: str, artist: str) -> tuple[str, str, bool]:
        confirmed = self._confirmed_recording(title, artist, raw)
        if not confirmed:
            return title, artist, False
        self._log_identity(raw, given, confirmed[0], confirmed[1])
        return confirmed[0], confirmed[1], True

    def exact_song(self, title: str, channel: str = "") -> Optional[tuple[str, str]]:
        """Deezer's title and artist when the title itself names that performer.

        The channel is not searched. A hit is kept only when the catalog title
        equals the song written in the video title, so a remix does not replace it.
        """
        raw = (title or "").strip()
        if len(raw) < 2:
            return None
        seen = set()
        for song, person in self._exact_pairs(raw):
            song = self._song_core(song)
            person = self._lead_artist(self._person_core(person))
            song_key = self._normalize(song)
            person_key = self._normalize(person)
            if len(song_key) < 2 or len(re.sub(r"[^a-z0-9]", "", person_key)) < 3:
                continue
            if song_key == person_key or not self._name_in_text(person, raw):
                continue
            if channel and self._normalize(person) == self._normalize(channel) and person_key not in self._normalize(raw):
                continue
            key = (song_key, person_key)
            if key in seen:
                continue
            seen.add(key)
            chosen = self._exact_hit(
                self._deezer_results(f"{song} {person}".strip()[:80], quick=True),
                song,
                person,
                raw,
            )
            if chosen:
                return chosen
        return None

    def _exact_pairs(self, raw: str) -> list[tuple[str, str]]:
        pairs = []
        quoted = re.search(r"['\"“‘「『]([^'\"”’」』]{1,80})['\"”’」』]", raw)
        if quoted and quoted.group(1).strip():
            before = raw[:quoted.start()].strip(" -–—|: ")
            person = self._person_core(before)
            if self._person_side(person):
                pairs.append((quoted.group(1).strip(), person))
        parts = re.split(r"\s+[-–—]\s+", raw, maxsplit=1)
        if len(parts) == 2:
            left, right = parts[0].strip(), parts[1].strip()
            if self._person_side(left):
                pairs.append((right, self._person_core(left)))
            if self._person_side(right):
                pairs.append((left, self._person_core(right)))
        if not pairs:
            lead = re.match(
                r"^([^\-–—|•\(\)\[\]'\"“”‘’「」『』]{1,40}?)\s*[\(（][^)）]{1,40}[)）]",
                raw,
            )
            if lead:
                person = self._person_core(lead.group(1))
                rest = raw[lead.end():].strip()
                if rest and self._person_side(person):
                    pairs.append((rest, person))
        return pairs

    def _exact_hit(self, results: list, song: str, person: str, raw: str) -> Optional[tuple[str, str]]:
        song_key = self._normalize(song)
        matches = []
        for index, item in enumerate(results or []):
            track = (item.get("trackName") or "").strip()
            artist = (item.get("artistName") or "").strip()
            core = re.split(r"\s*[\(\[]", track, maxsplit=1)[0]
            core = re.split(r"\s+(?:feat\.?|ft\.?)\s+", core, maxsplit=1, flags=re.IGNORECASE)[0].strip()
            if not core or self._normalize(core) != song_key:
                continue
            if not self._artist_matches(person, artist):
                continue
            if not self._name_in_text(person, raw):
                continue
            lead = self._lead_artist(artist)
            if len(lead) < 2:
                continue
            matches.append((self._normalize(track) == song_key, index, core, lead, track))
        if not matches:
            return None
        matches.sort(key=lambda row: (row[0], -row[1]), reverse=True)
        full_exact, _index, core, lead, track = matches[0]
        return (track if full_exact else core), lead

    def _person_side(self, value: str) -> bool:
        cleaned = self._person_core(value)
        if not cleaned or re.search(r"[|•]", value or ""):
            return False
        words = cleaned.split()
        if not words or len(words) > 5:
            return False
        if any(word.casefold() in _UPLOADER_WORDS for word in words):
            return False
        return not self._noise_side(cleaned)

    def _person_core(self, value: str) -> str:
        raw = re.sub(r"\s*[\(\[（][^)\]）]*[\)\]）]", " ", value or "")
        raw = re.split(r"[|•]", raw, maxsplit=1)[0]
        return self._plain_name(raw)

    def _song_core(self, value: str) -> str:
        raw = (value or "").strip()
        match = re.search(r"['\"“‘「『]([^'\"”’」』]{1,80})['\"”’」』]", raw)
        if match and match.group(1).strip():
            raw = match.group(1).strip()
        raw = re.split(r"[|•]", raw, maxsplit=1)[0]
        raw = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", " ", raw)
        words = re.sub(r"\s+", " ", raw).strip(" -–—").split()
        while words and words[-1].casefold() in _EXACT_NOISE:
            words.pop()
        while words and words[0].casefold() in _EXACT_NOISE:
            words.pop(0)
        if not words or all(word.casefold() in _EXACT_NOISE for word in words):
            return ""
        return " ".join(words).strip()

    def _name_in_text(self, person: str, blob: str) -> bool:
        if self._phrase_in(person, blob):
            return True
        person_key = re.sub(r"[^a-z0-9]", "", self._normalize(person))
        blob_key = re.sub(r"[^a-z0-9]", "", self._normalize(blob))
        return len(person_key) >= 3 and person_key in blob_key

    def _artist_matches(self, left: str, right: str) -> bool:
        if self._same_artist(left, right):
            return True
        left_key = re.sub(r"[^a-z0-9]", "", self._normalize(left))
        right_key = re.sub(r"[^a-z0-9]", "", self._normalize(self._lead_artist(right)))
        if len(left_key) < 3 or len(right_key) < 3:
            return False
        return left_key in right_key or right_key in left_key

    def _confirmed_recording(self, title: str, artist: str, raw_title: str = "") -> Optional[tuple[str, str]]:
        """Deezer's title and lead artist, only when both appear in the video text."""
        title = (title or "").strip()
        artist = (artist or "").strip()
        if len(title) < 2 or len(artist) < 2:
            return None
        seen = set()
        queries = []
        for term in (f"{title} {self._lead_artist(artist)}".strip(), raw_title or ""):
            term = re.sub(r"\s+", " ", term).strip()[:80]
            if term and term.casefold() not in seen:
                seen.add(term.casefold())
                queries.append(term)
        blob = raw_title or title
        for term in queries:
            chosen = self._pick_genre_hit(self._deezer_results(term, quick=True), blob, artist)
            if not chosen:
                continue
            track = (chosen.get("trackName") or "").strip()
            person = self._lead_artist((chosen.get("artistName") or "").strip())
            if len(track) >= 2 and len(person) >= 2:
                return track, person
        return None

    def _video_kind(self, title: str) -> str:
        text_value = title or ""
        if re.search(r"lyric|가사|歌词|歌詞", text_value, re.IGNORECASE):
            return "lyrics"
        if re.search(r"\blive\b|라이브|ライブ|现场|現場", text_value, re.IGNORECASE):
            return "live"
        if re.search(r"\bmv\b|music\s*video|official\s+video|뮤직비디오", text_value, re.IGNORECASE):
            return "video"
        return "studio"

    def _recording_key(self, title: str, artist: str) -> tuple[str, str]:
        cleaned = self._catalog_title(title or "", artist or "")
        title_key = self._normalize(cleaned)
        artist_key = re.sub(r"[^a-z0-9]", "", self._normalize(self._lead_artist(artist or "")))
        return title_key, artist_key

    def _log_identity(self, raw: str, given: str, title: str, artist: str) -> None:
        if title.casefold() != raw.casefold() or artist.casefold() != (given or "").casefold():
            print(f"[SONG RAG] Song identity '{raw}' / '{given}' -> '{title}' / '{artist}'")

    def _identity_in_title(self, title: str) -> Optional[tuple[str, str]]:
        """Match 'Katy Perry Roar' when the channel name is not the performer."""
        try:
            response = requests.get(
                f"{self.itunes_base}/search",
                params={"term": title, "entity": "song", "limit": 5},
                timeout=8,
            )
            response.raise_for_status()
            results = response.json().get("results") or []
        except requests.RequestException:
            return None
        haystack = self._normalize(title)
        best = None
        for item in results:
            track = (item.get("trackName") or "").strip()
            person = (item.get("artistName") or "").strip()
            track_key = self._normalize(track)
            person_key = self._normalize(person)
            if len(track_key) < 3 or len(person_key) < 3:
                continue
            if track_key not in haystack or person_key not in haystack:
                continue
            leftover = re.sub(r"\s+", " ", haystack.replace(person_key, " ")).strip()
            if leftover == track_key or haystack == track_key:
                return track, person
            if best is None or len(track_key) > len(self._normalize(best[0])):
                best = (track, person)
        return best

    def _side_words(self, value: str) -> list[str]:
        return re.sub(r"[^\w\s]", " ", value or "", flags=re.UNICODE).casefold().split()

    def _noise_side(self, value: str) -> bool:
        words = self._side_words(value)
        noise = {"official", "audio", "video", "lyric", "lyrics", "topic", "mv", "visualizer", "hd", "hq"}
        return bool(words) and all(word in noise or word.isdigit() for word in words)

    def _name_side(self, value: str) -> bool:
        words = (value or "").split()
        return 1 <= len(words) <= 6 and not self._noise_side(value)

    def _catalog_title(self, title: str, artist: str) -> str:
        raw = (title or "").strip()
        match = re.search(r"['\"“‘「『]([^'\"”’」』]{1,80})['\"”’」』]", raw)
        if match and match.group(1).strip():
            raw = match.group(1).strip()
        elif " - " in raw:
            left, right = raw.rsplit(" - ", 1)
            name = (artist or "").strip()
            left_key = self._normalize(left)
            artist_key = self._normalize(name)
            if right.strip() and (
                not artist_key
                or artist_key in left_key
                or left_key in artist_key
            ):
                raw = right.strip()
        name = (artist or "").strip()
        if name:
            raw = re.sub(rf"^{re.escape(name)}\s*[-–—|:]\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", " ", raw)
        raw = re.sub(r"\s+", " ", raw).strip(" -")
        return raw or (title or "").strip()

    @staticmethod
    def _normalize(value: str) -> str:
        text = (value or "").casefold()
        text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
        return re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _saved_features(features: Optional[dict]) -> bool:
        if not features:
            return False
        return any(features.get(name) is not None for name in (
            "energy", "danceability", "valence", "tempo"
        ))

    @staticmethod
    def _features_rich(features: Optional[dict]) -> bool:
        if not features:
            return False
        return any(features.get(name) is not None for name in ("energy", "danceability", "valence"))

    def _identity_candidates(self, title: str, artist: str, existing: Optional[dict]) -> list:
        """Resolved names first, then the names already stored for this video."""
        seen = set()
        pairs = []

        def add(candidate_title, candidate_artist) -> None:
            candidate_title = (candidate_title or "").strip()
            candidate_artist = (candidate_artist or "").strip()
            if len(candidate_title) < 2 or len(candidate_artist) < 2:
                return
            key = (candidate_title.casefold(), candidate_artist.casefold())
            if key in seen:
                return
            seen.add(key)
            pairs.append((candidate_title, candidate_artist))

        add(title, artist)
        if existing:
            stored_title = existing.get("title")
            stored_artist = existing.get("artist")
            add(stored_title, stored_artist)
            add(stored_artist, stored_title)
        return pairs

    def _merge_features(self, current: Optional[dict], incoming: Optional[dict]) -> Optional[dict]:
        """Keep catalog values already stored, and fill the gaps from the new reading."""
        if not self._saved_features(incoming):
            return current if self._saved_features(current) else None
        if not self._saved_features(current):
            return incoming
        merged = {
            name: current.get(name) if current.get(name) is not None else incoming.get(name)
            for name in self.FEATURE_FIELDS
        }
        merged["source"] = incoming.get("source") if not self._features_rich(current) else current.get("source")
        return merged

    def _features_for_song(
        self,
        title: str,
        artist: str,
        duration_seconds: Optional[int],
        existing: Optional[dict],
        raw_title: Optional[str] = None,
    ) -> Optional[dict]:
        genres = (existing or {}).get("genres")
        for index, (candidate_title, candidate_artist) in enumerate(
            self._identity_candidates(title, artist, existing)
        ):
            features = self._audio_features(
                candidate_title,
                candidate_artist,
                duration_seconds,
                genres,
                raw_title if index == 0 else None,
            )
            if not self._saved_features(features):
                continue
            if candidate_title.casefold() != (title or "").casefold() or candidate_artist.casefold() != (artist or "").casefold():
                print(
                    f"[SONG RAG] Audio features matched '{candidate_title}' / '{candidate_artist}'"
                )
            return features
        return None

    def _audio_features(
        self,
        title: str,
        artist: str,
        duration_seconds: Optional[int],
        genres: Optional[list] = None,
        alternate_title: Optional[str] = None,
    ) -> Optional[dict]:
        """Energy, danceability, and related measures. Only a close title and artist match is kept."""
        return self._recording(title, artist, duration_seconds, genres, alternate_title).get("features")

    def _prefers_songfinder(self, genres: Optional[list]) -> bool:
        for name in genres or []:
            if self._compact_genre(name) in {"kpop", "jpop", "cpop"}:
                return True
        return False

    def _recording(
        self,
        title: str,
        artist: str,
        duration_seconds: Optional[int],
        genres: Optional[list] = None,
        alternate_title: Optional[str] = None,
    ) -> dict:
        """Use the catalog that actually carries this song. K-Pop is rarely in the first one."""
        empty = {"features": None, "genres": [], "album": None, "cover_url": None}
        order = ("songfinder", "reccobeats") if self._prefers_songfinder(genres) else ("reccobeats", "songfinder")
        fallback = None
        for source in order:
            if source == "reccobeats":
                features = self._reccobeats_features(title, artist, duration_seconds, alternate_title)
                candidate = None
                if features:
                    features["source"] = "reccobeats"
                    candidate = {**empty, "features": features}
            else:
                candidate = self._songfinder_recording(title, artist, duration_seconds, alternate_title)
            if not candidate or not self._saved_features(candidate.get("features")):
                continue
            if self._features_rich(candidate.get("features")):
                return candidate
            if fallback is None:
                fallback = candidate
        return fallback or empty

    def _reccobeats_search(self, query: str) -> list:
        response = requests.get(
            "https://api.reccobeats.com/v1/track/search",
            params={"searchText": query, "size": 8},
            headers={"User-Agent": "HanyaMusic/1.0"},
            timeout=6,
        )
        response.raise_for_status()
        return response.json().get("content") or []

    def _title_variants(self, title: str, artist: str, alternate: Optional[str] = None) -> list:
        """Specific titles first. A shortened name such as Nanana misses the real recording."""
        seen = set()
        found = []

        def add(value: str) -> None:
            value = re.sub(r"\s+", " ", value or "").strip(" -")
            if len(value) < 2:
                return
            key = value.casefold()
            if key in seen or self._same_artist(value, artist):
                return
            seen.add(key)
            found.append(value)

        for raw in (alternate, title):
            if not raw:
                continue
            add(raw)
            if " - " in raw:
                left, right = [part.strip() for part in raw.split(" - ", 1)]
                add(left)
                add(right)
            add(self._catalog_title(raw, artist))
        found.sort(key=len, reverse=True)
        return found[:4]

    def _reccobeats_features(
        self,
        title: str,
        artist: str,
        duration_seconds: Optional[int],
        alternate_title: Optional[str] = None,
    ) -> Optional[dict]:
        variants = self._title_variants(title, artist, alternate_title)
        if not variants:
            variants = [title]
        tracks = []
        chosen = None
        for query in variants[:3]:
            try:
                tracks.extend(self._reccobeats_search(query))
            except requests.RequestException as exc:
                print(f"[SONG RAG] Audio feature search failed for {title} / {artist}: {exc.__class__.__name__}")
                continue
            for wanted in variants:
                chosen = self._pick_track(
                    tracks,
                    wanted,
                    artist,
                    duration_seconds,
                    title_of=lambda track: track.get("trackTitle") or "",
                    artists_of=lambda track: [person.get("name") or "" for person in track.get("artists") or []],
                    duration_of=lambda track: track.get("durationMs"),
                )
                if chosen:
                    break
            if chosen:
                break
        if not chosen:
            return None
        try:
            feature_response = requests.get(
                f"https://api.reccobeats.com/v1/track/{chosen['id']}/audio-features",
                headers={"User-Agent": "HanyaMusic/1.0"},
                timeout=6,
            )
            feature_response.raise_for_status()
            payload = feature_response.json()
        except requests.RequestException as exc:
            print(f"[SONG RAG] Audio feature read failed for {title} / {artist}: {exc.__class__.__name__}")
            return None
        return self._features_from_payload(payload, "reccobeats")

    def _songfinder_get(self, path: str, params: dict, timeout: int = 6, retry_errors: bool = True) -> Optional[dict]:
        for attempt in (1, 2):
            try:
                response = requests.get(
                    f"{self.SONGFINDER_URL}{path}",
                    params=params,
                    headers=self.SONGFINDER_HEADERS,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                if attempt == 1 and retry_errors:
                    continue
                print(f"[SONG RAG] Track request failed for {params}: {exc.__class__.__name__}")
                return None
            if response.status_code == 429 and attempt == 1:
                time.sleep(0.4)
                continue
            if response.status_code in (500, 502, 503, 504) and attempt == 1 and retry_errors:
                time.sleep(0.4)
                continue
            try:
                response.raise_for_status()
            except requests.RequestException as exc:
                if attempt == 1 and retry_errors:
                    continue
                print(f"[SONG RAG] Track request failed for {params}: {exc.__class__.__name__}")
                return None
            return response.json()
        return None

    def _songfinder_search(self, query: str) -> list:
        payload = self._songfinder_get("/api/track/search", {"q": query})
        if not payload:
            return []
        return payload.get("data") or []

    def _songfinder_recording(
        self,
        title: str,
        artist: str,
        duration_seconds: Optional[int],
        alternate_title: Optional[str] = None,
    ) -> Optional[dict]:
        lead = self._lead_artist(artist) or (artist or "").strip()
        queries = []
        for variant in self._title_variants(title, artist, alternate_title) or [title]:
            for query in (f"{variant} {lead}".strip(), f"{lead} {variant}".strip()):
                if query and query not in queries:
                    queries.append(query)
        seen = set()
        matches = []
        for query in queries[:3]:
            tracks = self._songfinder_search(query)
            for wanted in self._title_variants(title, artist, alternate_title) or [title]:
                for track in self._matching_tracks(
                    tracks,
                    wanted,
                    artist,
                    duration_seconds,
                    title_of=lambda item: item.get("title") or "",
                    artists_of=lambda item: [item.get("artist") or ""],
                    duration_of=lambda item: item.get("durationMs"),
                    allow_title_artist=True,
                ):
                    isrc = track.get("isrc")
                    if not isrc or isrc in seen:
                        continue
                    seen.add(isrc)
                    matches.append(track)
            if any(self._duration_distance(track.get("durationMs"), duration_seconds) <= 30 for track in matches):
                break
        if not matches:
            return None
        matches.sort(key=lambda track: self._duration_distance(track.get("durationMs"), duration_seconds))
        best = None
        for track in matches[:2]:
            payload = self._songfinder_get(
                "/api/track/detail", {"isrc": track["isrc"]}, timeout=4, retry_errors=False
            )
            detail = (payload or {}).get("data") or {}
            if not detail:
                continue
            packaged = self._package_songfinder(detail, track)
            if not packaged:
                continue
            if self._features_rich(packaged.get("features")):
                return packaged
            if best is None:
                best = packaged
        return best

    def _package_songfinder(self, detail: dict, chosen: dict) -> Optional[dict]:
        features = self._features_from_payload(detail.get("features") or {}, "songfinder")
        if not features:
            return None
        genre = detail.get("genre") or {}
        names = []
        if genre.get("primary"):
            names.append(genre["primary"])
        names.extend(genre.get("styles") or [])
        track = detail.get("track") or chosen
        return {
            "features": features,
            "genres": self._clean_genres(names),
            "album": (track.get("album") or "").strip() or None,
            "cover_url": track.get("artworkUrl") or None,
        }

    def _features_from_payload(self, payload: dict, source: str) -> Optional[dict]:
        features = {}
        for name in self.FEATURE_FIELDS:
            value = payload.get(name)
            if value is None or value == "":
                features[name] = None
                continue
            try:
                features[name] = float(value)
            except (TypeError, ValueError):
                features[name] = None
        if not self._saved_features(features):
            return None
        features["source"] = source
        return features

    def _measure_url(self, url: str, headers: Optional[dict] = None, seconds: int = 20) -> Optional[dict]:
        """Tempo and energy from the audio itself when no catalog reading exists."""
        if not url:
            return None
        command = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-user_agent", "Mozilla/5.0",
        ]
        header_lines = []
        for key in ("Referer", "Origin", "User-Agent", "Accept-Language"):
            value = (headers or {}).get(key)
            if value:
                header_lines.append(f"{key}: {str(value).replace(chr(10), ' ').replace(chr(13), ' ')}")
        if header_lines:
            command.extend(["-headers", "\r\n".join(header_lines) + "\r\n"])
        command.extend(["-i", url, "-t", str(seconds), "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"])
        try:
            completed = subprocess.run(command, capture_output=True, timeout=12)
        except (subprocess.SubprocessError, OSError) as exc:
            print(f"[SONG RAG] Audio measure failed: {exc.__class__.__name__}")
            return None
        raw = completed.stdout or b""
        if len(raw) < 8000 * 2 * 5:
            return None
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) // 2 * 2])
        hop = 160
        rate = 8000
        bass_mix = 1 - math.exp(-2 * math.pi * 180 / rate)
        mid_mix = 1 - math.exp(-2 * math.pi * 1600 / rate)
        bass_state = mid_state = 0.0
        bass_energy = mid_energy = high_energy = 0.0
        crossings = 0
        previous = 0
        frames = []
        bass_frames = []
        square_total = 0.0
        for index in range(0, len(samples) - hop, hop):
            square = 0
            bass_square = 0.0
            for sample in samples[index:index + hop]:
                square += sample * sample
                bass_state += bass_mix * (sample - bass_state)
                mid_state += mid_mix * (sample - mid_state)
                bass_energy += bass_state * bass_state
                mid_energy += (mid_state - bass_state) * (mid_state - bass_state)
                high_energy += (sample - mid_state) * (sample - mid_state)
                bass_square += bass_state * bass_state
                if (sample >= 0) != (previous >= 0):
                    crossings += 1
                previous = sample
            frames.append(math.sqrt(square / hop))
            bass_frames.append(math.sqrt(bass_square / hop))
            square_total += square / hop
        if len(frames) < 80:
            return None
        onset = [0.0]
        for index in range(1, len(frames)):
            onset.append(max(0.0, frames[index] - frames[index - 1]))
        peak = max(onset) or 1.0
        onset = [value / peak for value in onset]
        frame_rate = 8000 / hop

        def autocorrelation(period: float) -> float:
            if period < 1 or period * 2 >= len(onset) - 1:
                return 0.0
            score = 0.0
            count = 0
            index = 0.0
            while index + period * 2 < len(onset) - 1:
                first = int(index)
                second = int(index + period)
                third = int(index + period * 2)
                score += onset[first] * onset[second] + 0.6 * onset[first] * onset[third]
                count += 1
                index += 1
            return score / count if count else 0.0

        scored = []
        for bpm in range(60, 190):
            period = frame_rate * 60 / bpm
            scored.append((autocorrelation(period) + 0.35 * autocorrelation(period * 2), bpm))
        if not any(score for score, _bpm in scored):
            return None
        best_score, best_bpm = max(scored)
        if best_bpm < 90:
            doubled = [item for item in scored if abs(item[1] - (best_bpm * 2)) <= 2]
            if doubled and max(doubled)[0] >= best_score * 0.8:
                best_bpm = max(doubled)[1]
        loud_frames = sorted(frames)
        level = loud_frames[int(len(loud_frames) * 0.85)]
        overall = math.sqrt(square_total / len(frames))
        if level <= 1 or overall <= 1:
            return None
        loudness = 20 * math.log10(overall / 32768)
        energy = max(0.0, min(1.0, (20 * math.log10(level / 32768) + 28) / 24))
        tone = bass_energy + mid_energy + high_energy + 1e-9
        vocal_share = mid_energy / tone
        brightness = high_energy / tone
        score_values = [score for score, _bpm in scored]
        median_score = sorted(score_values)[len(score_values) // 2] or 1e-9
        pulse = max(best_score / median_score, self._pulse(bass_frames, rate / hop))
        danceability = max(0.2, min(0.92, 0.38 + 0.08 * (pulse - 1)))
        major, minor = self._key_mode(samples, rate)
        valence = max(0.05, min(0.92, 0.46 + (major - minor) * 4 + 0.2 * (energy - 0.5)))
        acousticness = max(0.01, min(0.9, vocal_share * 0.72 * (1 - min(brightness * 12, 0.85))))
        instrumentalness = max(0.0, min(0.95, 0.58 - vocal_share * 1.25))
        speechiness = max(0.02, min(0.66, crossings / max(len(samples), 1) * 0.62))
        quiet = loud_frames[max(0, int(len(loud_frames) * 0.1))]
        liveness = max(0.02, min(0.95, (quiet / level) * 0.9))
        return {
            "energy": round(energy, 3),
            "danceability": round(danceability, 3),
            "valence": round(valence, 3),
            "tempo": float(best_bpm),
            "acousticness": round(acousticness, 3),
            "instrumentalness": round(instrumentalness, 3),
            "speechiness": round(speechiness, 3),
            "liveness": round(liveness, 3),
            "loudness": round(loudness, 3),
            "source": "audio",
        }

    @staticmethod
    def _pulse(envelope: list, frame_rate: float) -> float:
        """How strongly a steady beat stands out in this envelope."""
        if len(envelope) < 40:
            return 1.0
        peak = max(envelope) or 1.0
        scaled = [value / peak for value in envelope]
        onset = [0.0]
        for index in range(1, len(scaled)):
            onset.append(max(0.0, scaled[index] - scaled[index - 1]))
        onset_peak = max(onset) or 1.0
        onset = [value / onset_peak for value in onset]

        def autocorrelation(period: float) -> float:
            if period < 1 or period * 2 >= len(onset) - 1:
                return 0.0
            score = 0.0
            count = 0
            index = 0.0
            while index + period * 2 < len(onset) - 1:
                score += onset[int(index)] * onset[int(index + period)]
                count += 1
                index += 1
            return score / count if count else 0.0

        scores = []
        for bpm in range(70, 180, 2):
            scores.append(autocorrelation(frame_rate * 60 / bpm))
        best = max(scores) if scores else 0.0
        median = sorted(scores)[len(scores) // 2] if scores else 1e-9
        if median <= 0:
            return 1.0
        return best / median

    @staticmethod
    def _key_mode(samples: array.array, rate: int) -> tuple:
        """Correlation with a major and a minor profile. Used for the valence estimate."""
        major_profile = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
        minor_profile = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)
        chroma = [0.0] * 12
        fundamentals = [130.81 * (2 ** (index / 12)) for index in range(12)]
        window = 4000
        for start in range(0, len(samples) - window, window):
            frame = samples[start:start + window]
            for index, frequency in enumerate(fundamentals):
                chroma[index] += SongRag._goertzel(frame, frequency, rate)
                chroma[index] += 0.5 * SongRag._goertzel(frame, frequency * 2, rate)

        def correlation(profile, shift: int) -> float:
            paired = 0.0
            left_energy = 0.0
            right_energy = 0.0
            for index, weight in enumerate(profile):
                value = chroma[(index + shift) % 12]
                paired += value * weight
                left_energy += value * value
                right_energy += weight * weight
            return paired / math.sqrt(left_energy * right_energy + 1e-9)

        major = max(correlation(major_profile, shift) for shift in range(12))
        minor = max(correlation(minor_profile, shift) for shift in range(12))
        return major, minor

    @staticmethod
    def _goertzel(frame, frequency: float, rate: int) -> float:
        coefficient = 2 * math.cos(2 * math.pi * frequency / rate)
        first = second = 0.0
        for sample in frame:
            current = sample + coefficient * first - second
            second = first
            first = current
        return max(0.0, first * first + second * second - coefficient * first * second)

    def save_video_features(self, db: Session, video_id: str, features: Optional[dict]) -> dict:
        """Store a measured reading without wiping catalog values already on the song."""
        if not video_id or not self._saved_features(features):
            return {}
        self.ensure_schema(db)
        existing = self._views_by_video(db, [video_id]).get(video_id)
        if not existing or not existing.get("id"):
            return {}
        if self._features_rich(existing.get("features")) and (existing.get("features") or {}).get("source") in {"reccobeats", "songfinder"}:
            return self.public_fields(self._song_view(db, existing["id"]))
        self._fill_missing_features(db, existing["id"], features)
        db.commit()
        return self.public_fields(self._song_view(db, existing["id"]))

    def _fill_missing_features(self, db: Session, song_id: int, features: dict) -> None:
        """Fill empty measurements. A catalog reading already stored is left as it is."""
        db.execute(
            text("""
                INSERT INTO song_features (
                    song_id, energy, danceability, valence, tempo, acousticness,
                    instrumentalness, speechiness, liveness, loudness, source
                )
                VALUES (
                    :song_id, :energy, :danceability, :valence, :tempo, :acousticness,
                    :instrumentalness, :speechiness, :liveness, :loudness, :source
                )
                ON CONFLICT (song_id) DO UPDATE SET
                    energy = COALESCE(song_features.energy, EXCLUDED.energy),
                    danceability = COALESCE(song_features.danceability, EXCLUDED.danceability),
                    valence = COALESCE(song_features.valence, EXCLUDED.valence),
                    tempo = COALESCE(song_features.tempo, EXCLUDED.tempo),
                    acousticness = COALESCE(song_features.acousticness, EXCLUDED.acousticness),
                    instrumentalness = COALESCE(song_features.instrumentalness, EXCLUDED.instrumentalness),
                    speechiness = COALESCE(song_features.speechiness, EXCLUDED.speechiness),
                    liveness = COALESCE(song_features.liveness, EXCLUDED.liveness),
                    loudness = COALESCE(song_features.loudness, EXCLUDED.loudness),
                    source = CASE
                        WHEN song_features.source IN ('reccobeats', 'songfinder') THEN song_features.source
                        ELSE EXCLUDED.source
                    END,
                    updated_at = NOW()
            """),
            {
                "song_id": song_id,
                "source": features.get("source") or "audio",
                **{name: features.get(name) for name in self.FEATURE_FIELDS},
            },
        )

    @staticmethod
    def _duration_distance(duration_ms, duration_seconds: Optional[int]) -> float:
        if not duration_seconds or not duration_ms:
            return 10_000
        return abs((float(duration_ms) / 1000) - duration_seconds)

    def _matching_tracks(self, tracks, title, artist, duration_seconds, title_of, artists_of, duration_of, allow_title_artist=False):
        wanted = self._normalize(title)
        title_blob = self._normalize(f"{title} {artist}")
        matches = []
        for track in tracks:
            names = artists_of(track)
            found = self._normalize(title_of(track))
            if not wanted or not found or (wanted not in found and found not in wanted):
                continue
            artist_ok = any(self._same_artist(name, artist) for name in names)
            if not artist_ok and allow_title_artist:
                artist_ok = any(self._normalize(name) and self._normalize(name) in title_blob for name in names)
            if not artist_ok:
                continue
            matches.append(track)
        if not matches or not duration_seconds:
            return matches
        close = [
            track for track in matches
            if self._duration_distance(duration_of(track), duration_seconds) <= 30
        ]
        return close or matches

    def _pick_track(self, tracks, title, artist, duration_seconds, title_of, artists_of, duration_of, allow_title_artist=False):
        matches = self._matching_tracks(
            tracks, title, artist, duration_seconds, title_of, artists_of, duration_of, allow_title_artist
        )
        return matches[0] if matches else None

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
        cache = getattr(self._itunes_memo, "cache", None)
        itunes_key = ((title or "").casefold().strip(), (artist or "").casefold().strip())
        cached_itunes = cache.get(itunes_key) if cache is not None and itunes_key in cache else None
        itunes_known = cache is not None and itunes_key in cache
        with ThreadPoolExecutor(max_workers=3) as pool:
            lastfm_future = pool.submit(self._lastfm_track, title, artist)
            itunes_future = None if itunes_known else pool.submit(self._fetch_itunes_song, title, artist)
            genre_future = pool.submit(self.lookup_genres, title, artist, True)
            lastfm = lastfm_future.result()
            itunes = cached_itunes if itunes_known else itunes_future.result()
            genres = genre_future.result() or []
        if cache is not None and not itunes_known:
            cache[itunes_key] = itunes
        description = None
        album = None
        duration_seconds = None
        cover_url = None

        if lastfm and self._same_artist(lastfm.get("artist", ""), artist):
            if not genres:
                genres.extend(lastfm.get("tags") or [])
            description = lastfm.get("description")
            album = lastfm.get("album")
            duration_seconds = lastfm.get("duration_seconds")

        if itunes:
            if not genres:
                genre = itunes.get("genre")
                if genre and genre.lower() not in {item.lower() for item in genres}:
                    genres.insert(0, genre)
            album = album or itunes.get("album")
            cover_url = itunes.get("cover_url")
            duration_seconds = duration_seconds or itunes.get("duration_seconds")

        recording = self._recording(title, artist, duration_seconds)
        if not genres:
            for genre in recording.get("genres") or []:
                if genre.lower() not in {item.lower() for item in genres}:
                    genres.append(genre)
        album = album or recording.get("album")
        cover_url = cover_url or recording.get("cover_url")
        genres = self._clean_genres(genres)
        if not description:
            genre_text = ", ".join(genres) if genres else "Unknown genre"
            album_text = f" Album: {album}." if album else ""
            description = f"{title} by {artist}. Genre: {genre_text}.{album_text}"

        features = recording.get("features")
        return {
            "title": title,
            "artist": artist,
            "album": album,
            "genres": genres,
            "description": description.strip(),
            "duration_seconds": duration_seconds,
            "cover_url": cover_url,
            "youtube_video_id": None,
            "features": features,
        }

    def _lastfm_track(self, title: str, artist: str) -> Optional[dict]:
        if not self.api_key or self._lastfm_blocked:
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
            response = requests.get(
                self.LASTFM_URL,
                params=params,
                headers={"User-Agent": "HanyaMusic/1.0"},
                timeout=8,
            )
            if response.status_code == 403:
                self._lastfm_blocked = True
                print("[SONG RAG] Last.fm track lookup is unavailable. Genre falls back to the other catalogs.")
                return None
            response.raise_for_status()
            track = response.json().get("track") or {}
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            print(f"[SONG RAG] Last.fm lookup failed for {title} / {artist}: {status or exc.__class__.__name__}")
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
        cache = getattr(self._itunes_memo, "cache", None)
        key = ((title or "").casefold().strip(), (artist or "").casefold().strip())
        if cache is not None and key in cache:
            return cache[key]
        found = self._fetch_itunes_song(title, artist)
        if cache is not None:
            cache[key] = found
        return found

    def _itunes_results(self, term: str) -> list:
        term = re.sub(r"\s+", " ", (term or "")).strip()[:160]
        if not term:
            return []
        with self._itunes_terms_lock:
            cached = self._itunes_terms.get(term)
        if cached is not None:
            return cached
        try:
            response = requests.get(
                f"{self.itunes_base}/search",
                params={"term": term, "entity": "song", "limit": 8},
                headers={"User-Agent": "HanyaMusic/1.0"},
                timeout=6,
            )
            response.raise_for_status()
            results = response.json().get("results") or []
        except requests.RequestException as exc:
            print(f"[SONG RAG] iTunes lookup failed for '{term}': {exc.__class__.__name__}")
            return []
        with self._itunes_terms_lock:
            self._itunes_terms[term] = results
        return results

    def _fetch_itunes_song(self, title: str, artist: str) -> Optional[dict]:
        results = self._itunes_results(f"{title} {artist}")
        title_key = title.lower().strip()
        artist_key = artist.lower().strip()
        chosen = None
        for item in results:
            item_title = (item.get("trackName") or "").lower()
            item_artist = (item.get("artistName") or "").lower()
            if title_key in item_title and artist_key in item_artist:
                chosen = item
                break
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

    def lookup_genres(self, title: str, artist: str, quick: bool = False) -> list[str]:
        """A genre is kept only when the song and the performer both match."""
        genres, _match = self._match_genre(title, artist, quick=quick)
        return genres

    def ensure_genre(
        self,
        db: Session,
        title: str,
        artist: str,
        youtube_video_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        cover_url: Optional[str] = None,
        preset: Optional[list] = None,
    ) -> list[str]:
        """Store a genre for this video without the slow audio-feature lookup."""
        self.ensure_schema(db)
        title = (title or "").strip()
        artist = (artist or "").strip()
        existing = None
        if youtube_video_id:
            existing = self._views_by_video(db, [youtube_video_id]).get(youtube_video_id)
            if existing and existing.get("genres") and len(existing["genres"]) <= 2:
                return list(existing["genres"])
        genres = [name for name in (preset or []) if name][:2]
        if not genres:
            if title and artist:
                genres = self.lookup_genres(title, artist, quick=True)
        if existing and existing.get("id") and (genres or len(existing.get("genres") or []) > 2):
            self._replace_genres(db, existing["id"], genres)
            db.commit()
            return genres
        if not genres:
            return []
        self._store_song(
            db,
            {
                "title": title,
                "artist": artist,
                "album": None,
                "genres": genres,
                "description": None,
                "duration_seconds": duration_seconds,
                "cover_url": cover_url,
                "youtube_video_id": youtube_video_id,
                "features": None,
            },
            played=False,
        )
        db.commit()
        return genres

    def refresh_unreliable_genres(self, db: Session) -> dict:
        """Replace tag dumps with one matched genre pair. A dump with no match is cleared."""
        self.ensure_schema(db)
        rows = db.execute(
            text("""
                SELECT s.id, s.title, COALESCE(a.name, '') AS artist
                FROM songs s
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                JOIN song_genres sg ON sg.song_id = s.id
                GROUP BY s.id, s.title, a.name
                HAVING COUNT(*) > 2
                ORDER BY s.id
            """)
        ).fetchall()
        replaced = []
        cleared = []
        for row in rows:
            genres = self.lookup_genres(row.title, row.artist) if row.title and row.artist else []
            self._replace_genres(db, row.id, genres)
            db.commit()
            item = {"id": row.id, "title": row.title, "artist": row.artist, "genres": genres}
            if genres:
                replaced.append(item)
            else:
                cleared.append(item)
        return {"checked": len(rows), "replaced": replaced, "cleared": cleared}

    def _replace_genres(self, db: Session, song_id: int, genres: list[str]) -> None:
        db.execute(
            text("DELETE FROM song_genres WHERE song_id = :song_id"),
            {"song_id": song_id},
        )
        self._write_genres(db, song_id, genres)

    def _write_genres(self, db: Session, song_id: int, genres: list[str]) -> None:
        for name in genres:
            genre_id = self._upsert_genre(db, name)
            db.execute(
                text("""
                    INSERT INTO song_genres (song_id, genre_id)
                    VALUES (:song_id, :genre_id)
                    ON CONFLICT DO NOTHING
                """),
                {"song_id": song_id, "genre_id": genre_id},
            )

    def _match_genre(self, title: str, artist: str, quick: bool = False) -> tuple[list[str], Optional[tuple[str, str]]]:
        title = (title or "").strip()
        artist = (artist or "").strip()
        if not title:
            return [], None
        for term in self._genre_queries(title, artist, quick=quick):
            chosen = self._pick_genre_hit(self._deezer_results(term, quick=quick), title, artist)
            if not chosen:
                continue
            genres = self._deezer_album_genres(chosen.get("albumId"), quick=quick)
            if genres:
                return genres, (chosen.get("trackName") or "", chosen.get("artistName") or "")
        return [], None

    def _genre_queries(self, title: str, artist: str, quick: bool = False) -> list[str]:
        cleaned = self._strip_noise_words(title)[:80]
        name = self._lead_artist(artist) if quick else self._plain_name(artist)
        if quick and name:
            combined = f"{cleaned} {name}".strip()[:80]
            return [combined] if combined else []
        queries = []
        if cleaned:
            queries.append(cleaned)
        if name and 0 < len(self._words(name)) <= 6:
            combined = f"{cleaned} {name}".strip()[:80]
            if combined and combined not in queries:
                queries.append(combined)
        if " - " in (title or ""):
            left, right = [self._strip_noise_words(part) for part in title.split(" - ", 1)]
            swap = f"{right} {left}".strip()[:80]
            if swap and swap not in queries:
                queries.append(swap)
        return [query for query in queries if query][:2]

    def _strip_noise_words(self, value: str) -> str:
        text_value = self._catalog_title(value or "", "")
        text_value = re.sub(r"^\d+\s*[.)-]\s*", "", text_value)
        text_value = re.split(r"[|•]", text_value, maxsplit=1)[0]
        kept = [word for word in text_value.split() if word.casefold() not in _NOISE_WORDS]
        return re.sub(r"\s+", " ", " ".join(kept)).strip()

    def _lead_artist(self, artist: str) -> str:
        """The first credited performer. A duo credit was burying the real track."""
        parts = re.split(
            r"\s*(?:,|&|/| x | feat\.?| ft\.?| featuring )\s*",
            artist or "",
            flags=re.IGNORECASE,
        )
        for part in parts:
            name = self._plain_name(part)
            if len("".join(self._words(name))) >= 3:
                return name
        return self._plain_name(artist)

    def _plain_name(self, value: str) -> str:
        raw = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", value or "")
        raw = re.sub(r"[^\w\s'’&.-]", " ", raw, flags=re.UNICODE)
        return re.sub(r"\s+", " ", raw).strip(" -")

    def _deezer_results(self, term: str, quick: bool = False) -> list:
        term = re.sub(r"\s+", " ", (term or "")).strip()
        if not term:
            return []
        with self._itunes_terms_lock:
            cached = self._deezer_terms.get(term)
        if cached is not None:
            return cached
        payload = self._deezer_get(
            "https://api.deezer.com/search",
            {"q": term, "limit": 5 if quick else 8},
            timeout=2.0 if quick else 6,
            attempts=1 if quick else 2,
        )
        if payload is None:
            print(f"[SONG RAG] Deezer lookup failed for '{term}'")
            return []
        payload = payload.get("data") or []
        results = []
        for track in payload:
            results.append({
                "trackName": track.get("title") or "",
                "artistName": (track.get("artist") or {}).get("name") or "",
                "albumId": (track.get("album") or {}).get("id"),
            })
        if results:
            with self._itunes_terms_lock:
                self._deezer_terms[term] = results
        return results

    def _deezer_get(self, url: str, params: Optional[dict] = None, timeout: float = 6, attempts: int = 2) -> Optional[dict]:
        for _attempt in range(max(1, attempts)):
            with self._itunes_terms_lock:
                wait = getattr(self, "_deezer_next", 0) - time.time()
                self._deezer_next = max(getattr(self, "_deezer_next", 0), time.time()) + 0.04
            if wait > 0:
                time.sleep(wait)
            try:
                response = requests.get(url, params=params, timeout=timeout)
                if response.status_code in (403, 429):
                    time.sleep(0.5)
                    continue
                response.raise_for_status()
                body = response.json()
            except requests.RequestException:
                time.sleep(0.4)
                continue
            if isinstance(body, dict) and body.get("error"):
                time.sleep(0.4)
                continue
            return body
        return None

    def _deezer_album_genres(self, album_id: Optional[int], quick: bool = False) -> list[str]:
        if not album_id:
            return []
        with self._itunes_terms_lock:
            cached = self._deezer_albums.get(album_id)
        if cached is not None:
            return cached
        body = self._deezer_get(
            f"https://api.deezer.com/album/{album_id}",
            timeout=2.0 if quick else 6,
            attempts=1 if quick else 2,
        )
        if not body:
            print(f"[SONG RAG] Deezer album failed for {album_id}")
            return []
        rows = ((body.get("genres") or {}).get("data") or [])
        names = [
            row.get("name") or ""
            for row in rows
            if (row.get("name") or "").strip().casefold() not in _BROAD_GENRES
        ]
        genres = self._clean_genres(names, trusted=True)[:2]
        with self._itunes_terms_lock:
            self._deezer_albums[album_id] = genres
        return genres

    def fill_missing_genres(self, db: Session, workers: int = 8, save: bool = True) -> dict:
        """Give every untagged song a genre when the title names the song and the performer."""
        self.ensure_schema(db)
        rows = db.execute(
            text("""
                SELECT s.id, s.title, COALESCE(a.name, '') AS artist
                FROM songs s
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                WHERE NOT EXISTS (
                    SELECT 1 FROM song_genres sg WHERE sg.song_id = s.id
                )
                ORDER BY s.id
            """)
        ).fetchall()

        def resolve(row):
            genres, match = self._match_genre(row.title, row.artist)
            return {
                "id": row.id,
                "title": row.title,
                "artist": row.artist,
                "genres": genres,
                "match": match,
            }

        if not rows:
            return {"checked": 0, "assigned": [], "missed": []}
        pool_size = max(1, min(workers, len(rows)))
        with ThreadPoolExecutor(max_workers=pool_size) as pool:
            found = list(pool.map(resolve, rows))
        assigned = [item for item in found if item["genres"]]
        missed = [item for item in found if not item["genres"]]
        assigned.extend(self._copy_matched_genre(missed, assigned))
        missed = [item for item in found if not item["genres"]]
        if save:
            for item in assigned:
                for name in item["genres"]:
                    genre_id = self._upsert_genre(db, name)
                    db.execute(
                        text("""
                            INSERT INTO song_genres (song_id, genre_id)
                            VALUES (:song_id, :genre_id)
                            ON CONFLICT DO NOTHING
                        """),
                        {"song_id": item["id"], "genre_id": genre_id},
                    )
            db.commit()
        return {"checked": len(rows), "assigned": assigned, "missed": missed}

    def _copy_matched_genre(self, missed: list, assigned: list) -> list[dict]:
        """Reuse a genre already matched when this video names that same song and performer."""
        seeds = []
        for item in assigned:
            track, person = item["match"]
            seeds.append((track, person, tuple(item["genres"])))
        copied = []
        for item in missed:
            blob = f"{item['title']} {item['artist']}"
            hits = []
            for track, person, genres in seeds:
                if self._title_in_text(track, blob) and self._artist_mentioned(person, blob, item["artist"]):
                    hits.append((len(self._words(track)), genres, track, person))
            if not hits:
                continue
            hits.sort(reverse=True)
            best = [hit for hit in hits if hit[0] == hits[0][0]]
            if any(hit[1] != best[0][1] for hit in best):
                continue
            item["genres"] = list(best[0][1])
            item["match"] = (best[0][2], best[0][3])
            copied.append(item)
        return copied

    def _pick_genre_hit(self, results: list, title: str, artist: str) -> Optional[dict]:
        blob = f"{title} {artist}"
        catalog = self._strip_noise_words(title) or title
        ranked = []
        exact = []
        for item in results:
            track = (item.get("trackName") or "").strip()
            person = (item.get("artistName") or "").strip()
            if not track or not person or not self._track_mentioned(track, title, artist):
                continue
            if self._words(track) == self._words(catalog) or self._words(track)[:len(self._words(catalog))] == self._words(catalog):
                exact.append(item)
            if not self._artist_mentioned(person, blob, artist):
                continue
            score = 0
            if self._words(track) == self._words(catalog):
                score += 100
            elif self._words(track)[:len(self._words(catalog))] == self._words(catalog):
                score += 40
            if len(self._normalize(artist)) >= 3 and (
                self._normalize(artist) in self._normalize(person)
                or self._normalize(person) in self._normalize(artist)
            ):
                score += 50
            score += max(0, 6 - len(self._words(track)))
            ranked.append((score, item))
        if ranked:
            ranked.sort(key=lambda pair: pair[0], reverse=True)
            return ranked[0][1]
        if re.search(r"[A-Za-z]", artist or ""):
            return None
        people = {self._normalize(item.get("artistName") or "") for item in exact}
        people.discard("")
        if len(people) == 1 and exact:
            return exact[0]
        return None

    def _words(self, value: str) -> list[str]:
        return self._normalize(value).split()

    def _title_in_text(self, track: str, blob: str) -> bool:
        if self._phrase_in(track, blob):
            return True
        core = re.split(r"\s*(?:\(|\[|feat\.?|ft\.?)\s*", track or "", maxsplit=1, flags=re.IGNORECASE)[0]
        if core and core != track and self._phrase_in(core, blob):
            return True
        track_key = re.sub(r"[^a-z0-9]", "", self._normalize(track))
        blob_key = re.sub(r"[^a-z0-9]", "", self._normalize(blob))
        return len(track_key) >= 6 and track_key in blob_key

    def _phrase_in(self, phrase: str, blob: str) -> bool:
        phrase_words = self._words(phrase)
        blob_words = self._words(blob)
        if not phrase_words or len(phrase_words) > len(blob_words):
            return False
        width = len(phrase_words)
        return any(blob_words[index:index + width] == phrase_words for index in range(len(blob_words) - width + 1))

    def _artist_mentioned(self, person: str, blob: str, given: str) -> bool:
        given_key = self._normalize(given)
        person_key = self._normalize(person)
        if len(given_key) >= 3 and (given_key in person_key or person_key in given_key):
            return True
        parts = re.split(
            r"\s*(?:,|&|/| x | feat\.?| ft\.?| featuring )\s*",
            person or "",
            flags=re.IGNORECASE,
        )
        for part in parts:
            if len("".join(self._words(part))) >= 3 and self._phrase_in(part, blob):
                return True
        return False

    def _track_mentioned(self, track: str, title: str, artist: str) -> bool:
        words = self._words(track)
        if not words or len("".join(words)) < 3:
            return False
        noise = {"official", "audio", "video", "lyric", "lyrics", "topic", "mv", "visualizer", "remix", "live"}
        if all(word in noise for word in words):
            return False
        if len(words) == 1 and words[0].isdigit() and len(words[0]) == 4:
            return False
        weak = {"rain", "love", "baby", "rock", "night", "girl", "girls", "song", "music", "dance", "cover", "intro", "move"}
        if len(words) == 1 and words[0] in weak:
            return False
        blob = f"{title} {artist}"
        if self._title_in_text(track, blob):
            return True
        catalog = self._strip_noise_words(title)
        catalog_words = self._words(catalog)
        return bool(catalog_words and self._words(track)[:len(catalog_words)] == catalog_words)

    def _store_song(self, db: Session, info: dict, played: bool) -> int:
        artist_id = self._upsert_artist(db, info["artist"])
        album_id = None
        if info.get("album"):
            album_id = self._upsert_album(db, info["album"], artist_id, info.get("cover_url"))
        song_id = self._find_song(db, info["title"], artist_id, info.get("youtube_video_id"))
        if song_id is None:
            song_id = self._song_id_for_recording(db, info["title"], info["artist"])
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
                    SET title = CASE
                            WHEN :title_confirmed AND NULLIF(:title, '') IS NOT NULL THEN :title
                            ELSE title
                        END,
                        description = CASE
                            WHEN :description IS NOT NULL
                                 AND (description IS NULL OR description ILIKE '%Unknown genre%')
                            THEN :description
                            ELSE COALESCE(description, :description)
                        END,
                        duration_seconds = COALESCE(:duration_seconds, duration_seconds),
                        cover_url = COALESCE(:cover_url, cover_url),
                        album_id = COALESCE(:album_id, album_id),
                        youtube_video_id = COALESCE(youtube_video_id, :youtube_video_id),
                        play_count = play_count + :played,
                        updated_at = NOW()
                    WHERE id = :song_id
                """),
                {
                    "song_id": song_id,
                    "title": info.get("title"),
                    "title_confirmed": bool(info.get("title_confirmed")),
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
                ON CONFLICT (song_id, artist_id) DO UPDATE SET role = 'primary'
            """),
            {"song_id": song_id, "artist_id": artist_id},
        )
        db.execute(
            text("""
                UPDATE song_artists
                SET role = 'channel'
                WHERE song_id = :song_id AND role = 'primary' AND artist_id <> :artist_id
            """),
            {"song_id": song_id, "artist_id": artist_id},
        )
        genres = [name for name in (info.get("genres") or []) if name][:2]
        if genres:
            current = db.execute(
                text("SELECT COUNT(*) FROM song_genres WHERE song_id = :song_id"),
                {"song_id": song_id},
            ).scalar()
            if not current or current > 2:
                self._replace_genres(db, song_id, genres)
            else:
                self._write_genres(db, song_id, genres)
        self._attach_video(db, song_id, info)
        self._upsert_features(db, song_id, info.get("features"))
        return song_id

    def _song_view(self, db: Session, song_id: int) -> dict:
        song = db.execute(
            text("""
                SELECT s.id, s.title, s.description, s.duration_seconds, s.cover_url,
                       s.youtube_video_id, s.play_count, a.name AS artist, al.title AS album,
                       f.energy, f.danceability, f.valence, f.tempo, f.acousticness,
                       f.instrumentalness, f.speechiness, f.liveness, f.loudness
                FROM songs s
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                LEFT JOIN albums al ON al.id = s.album_id
                LEFT JOIN song_features f ON f.song_id = s.id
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
            "album": song.album,
            "description": song.description,
            "genres": [row.name for row in genres],
            "duration_seconds": song.duration_seconds,
            "cover_url": song.cover_url,
            "youtube_video_id": song.youtube_video_id,
            "play_count": song.play_count,
            "features": {name: getattr(song, name) for name in self.FEATURE_FIELDS},
        }

    def _views_by_video(self, db: Session, video_ids: list[str]) -> dict:
        rows = db.execute(
            text("""
                SELECT s.id, s.youtube_video_id, s.title, s.description, al.title AS album,
                       a.name AS artist, g.name AS genre, f.song_id AS feature_song_id,
                       f.energy, f.danceability, f.valence, f.tempo, f.acousticness,
                       f.instrumentalness, f.speechiness, f.liveness, f.loudness
                FROM songs s
                LEFT JOIN albums al ON al.id = s.album_id
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                LEFT JOIN song_genres sg ON sg.song_id = s.id
                LEFT JOIN genres g ON g.id = sg.genre_id
                LEFT JOIN song_features f ON f.song_id = s.id
                WHERE s.youtube_video_id IN :ids
                UNION
                SELECT s.id, v.youtube_video_id, s.title, s.description, al.title AS album,
                       a.name AS artist, g.name AS genre, f.song_id AS feature_song_id,
                       f.energy, f.danceability, f.valence, f.tempo, f.acousticness,
                       f.instrumentalness, f.speechiness, f.liveness, f.loudness
                FROM song_videos v
                JOIN songs s ON s.id = v.song_id
                LEFT JOIN albums al ON al.id = s.album_id
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                LEFT JOIN song_genres sg ON sg.song_id = s.id
                LEFT JOIN genres g ON g.id = sg.genre_id
                LEFT JOIN song_features f ON f.song_id = s.id
                WHERE v.youtube_video_id IN :ids
            """).bindparams(bindparam("ids", expanding=True)),
            {"ids": video_ids},
        ).fetchall()
        grouped = {}
        for row in rows:
            item = grouped.setdefault(row.youtube_video_id, {
                "id": row.id,
                "title": row.title,
                "artist": row.artist,
                "description": row.description,
                "album": row.album,
                "genres": [],
                "feature_song_id": row.feature_song_id,
                "features": {name: getattr(row, name) for name in self.FEATURE_FIELDS},
            })
            if row.genre and row.genre not in item["genres"]:
                item["genres"].append(row.genre)
        return grouped

    def _upsert_features(self, db: Session, song_id: int, features: Optional[dict]) -> None:
        if not features:
            return
        db.execute(
            text("""
                INSERT INTO song_features (
                    song_id, energy, danceability, valence, tempo, acousticness,
                    instrumentalness, speechiness, liveness, loudness, source
                )
                VALUES (
                    :song_id, :energy, :danceability, :valence, :tempo, :acousticness,
                    :instrumentalness, :speechiness, :liveness, :loudness, :source
                )
                ON CONFLICT (song_id) DO UPDATE SET
                    energy = EXCLUDED.energy,
                    danceability = EXCLUDED.danceability,
                    valence = EXCLUDED.valence,
                    tempo = EXCLUDED.tempo,
                    acousticness = EXCLUDED.acousticness,
                    instrumentalness = EXCLUDED.instrumentalness,
                    speechiness = EXCLUDED.speechiness,
                    liveness = EXCLUDED.liveness,
                    loudness = EXCLUDED.loudness,
                    source = EXCLUDED.source,
                    updated_at = NOW()
            """),
            {
                "song_id": song_id,
                "source": features.get("source") or "reccobeats",
                **{name: features.get(name) for name in self.FEATURE_FIELDS},
            },
        )

    def _attach_video(self, db: Session, song_id: int, info: dict) -> None:
        video_id = info.get("youtube_video_id")
        if not video_id:
            return
        kind = self._video_kind(info.get("source_title") or info.get("title") or "")
        exists = db.execute(
            text("""
                SELECT id FROM song_videos
                WHERE youtube_video_id = :youtube_video_id
                ORDER BY CASE WHEN song_id = :song_id THEN 0 ELSE 1 END, id
                LIMIT 1
            """),
            {"song_id": song_id, "youtube_video_id": video_id},
        ).scalar()
        if exists is None:
            db.execute(
                text("""
                    INSERT INTO song_videos (song_id, youtube_video_id, thumbnail_url, duration_seconds, kind)
                    VALUES (:song_id, :youtube_video_id, :thumbnail_url, :duration_seconds, :kind)
                """),
                {
                    "song_id": song_id,
                    "youtube_video_id": video_id,
                    "thumbnail_url": info.get("cover_url"),
                    "duration_seconds": info.get("duration_seconds"),
                    "kind": kind,
                },
            )
            return
        db.execute(
            text("""
                UPDATE song_videos
                SET song_id = :song_id,
                    kind = CASE WHEN kind IS NULL OR kind = 'official' THEN :kind ELSE kind END
                WHERE id = :id
            """),
            {"song_id": song_id, "kind": kind, "id": exists},
        )

    def _song_id_for_video(self, db: Session, youtube_video_id: str) -> Optional[int]:
        found = db.execute(
            text("SELECT id FROM songs WHERE youtube_video_id = :youtube_video_id"),
            {"youtube_video_id": youtube_video_id},
        ).scalar()
        if found:
            return found
        return db.execute(
            text("SELECT song_id FROM song_videos WHERE youtube_video_id = :youtube_video_id ORDER BY id LIMIT 1"),
            {"youtube_video_id": youtube_video_id},
        ).scalar()

    def _song_id_for_recording(self, db: Session, title: str, artist: str) -> Optional[int]:
        title_key, artist_key = self._recording_key(title, artist)
        if len(title_key) < 4 or len(artist_key) < 3:
            return None
        rows = db.execute(
            text("""
                SELECT s.id, s.title, a.name AS artist
                FROM songs s
                JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                JOIN artists a ON a.id = sa.artist_id
            """)
        ).fetchall()
        for row in rows:
            if self._recording_key(row.title, row.artist) == (title_key, artist_key):
                return row.id
        return None

    def merge_duplicate_recordings(self, db: Session) -> dict:
        """Keep one row per recording. Extra YouTube uploads stay attached as videos."""
        self.ensure_schema(db)
        rows = db.execute(
            text("""
                SELECT s.id, s.title, COALESCE(a.name, '') AS artist, s.duration_seconds,
                       s.youtube_video_id, s.cover_url, f.source
                FROM songs s
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
                LEFT JOIN song_features f ON f.song_id = s.id
            """)
        ).fetchall()
        groups = {}
        for row in rows:
            key = self._recording_key(row.title, row.artist)
            if len(key[0]) < 4 or len(key[1]) < 3:
                continue
            groups.setdefault(key, []).append(row)
        merged = []
        for items in groups.values():
            if len(items) < 2:
                continue

            def rank(item):
                source = item.source or ""
                duration = item.duration_seconds or 0
                return (
                    0 if source in {"reccobeats", "songfinder"} else 1,
                    0 if self._video_kind(item.title) == "studio" else 1,
                    0 if 90 <= duration <= 480 else 1,
                    item.id,
                )

            ordered = sorted(items, key=rank)
            keeper = ordered[0]
            removed = []
            for extra in ordered[1:]:
                self._retarget_song(db, extra.id, keeper.id)
                db.execute(text("DELETE FROM songs WHERE id = :song_id"), {"song_id": extra.id})
                removed.append({"id": extra.id, "title": extra.title, "artist": extra.artist})
            confirmed = self._confirmed_recording(keeper.title, keeper.artist, keeper.title)
            if confirmed:
                db.execute(
                    text("UPDATE songs SET title = :title, updated_at = NOW() WHERE id = :song_id"),
                    {"title": confirmed[0][:255], "song_id": keeper.id},
                )
            merged.append({
                "song_id": keeper.id,
                "title": confirmed[0] if confirmed else keeper.title,
                "artist": keeper.artist,
                "removed": removed,
            })
        merged.extend(self._link_confirmed_copies(db))
        db.execute(
            text("""
                DELETE FROM song_videos older
                USING song_videos newer
                WHERE older.youtube_video_id IS NOT NULL
                  AND older.youtube_video_id = newer.youtube_video_id
                  AND older.id > newer.id
            """)
        )
        db.commit()
        return {"groups": len(merged), "removed": sum(len(item["removed"]) for item in merged), "merged": merged}

    def _link_confirmed_copies(self, db: Session) -> list:
        """Attach uploads whose channel is not the performer, once Deezer names the song."""
        rows = db.execute(
            text("""
                SELECT s.id, s.title, COALESCE(a.name, '') AS artist
                FROM songs s
                LEFT JOIN song_artists sa ON sa.song_id = s.id AND sa.role = 'primary'
                LEFT JOIN artists a ON a.id = sa.artist_id
            """)
        ).fetchall()
        linked = []
        for row in rows:
            title = row.title or ""
            if " + " in title or self._same_artist(row.artist, title):
                continue
            if " - " not in title and " by " not in title.casefold():
                continue
            still = db.execute(text("SELECT id FROM songs WHERE id = :song_id"), {"song_id": row.id}).scalar()
            if not still:
                continue
            confirmed = self._confirmed_recording(title, row.artist, title)
            if not confirmed:
                continue
            target = self._song_id_for_recording(db, confirmed[0], confirmed[1])
            if not target or target == row.id:
                continue
            self._retarget_song(db, row.id, target)
            db.execute(text("DELETE FROM songs WHERE id = :song_id"), {"song_id": row.id})
            linked.append({
                "song_id": target,
                "title": confirmed[0],
                "artist": confirmed[1],
                "removed": [{"id": row.id, "title": title, "artist": row.artist}],
            })
        return linked

    def _retarget_song(self, db: Session, duplicate_id: int, keeper_id: int) -> None:
        row = db.execute(
            text("""
                SELECT title, youtube_video_id, cover_url, duration_seconds
                FROM songs WHERE id = :song_id
            """),
            {"song_id": duplicate_id},
        ).fetchone()
        if row and row.youtube_video_id:
            self._attach_video(db, keeper_id, {
                "title": row.title,
                "source_title": row.title,
                "youtube_video_id": row.youtube_video_id,
                "cover_url": row.cover_url,
                "duration_seconds": row.duration_seconds,
            })
        for table in ("song_plays", "song_likes", "song_audio", "song_videos"):
            db.execute(
                text(f"UPDATE {table} SET song_id = :keeper WHERE song_id = :duplicate"),
                {"keeper": keeper_id, "duplicate": duplicate_id},
            )
        keeper_features = db.execute(
            text("SELECT song_id FROM song_features WHERE song_id = :song_id"),
            {"song_id": keeper_id},
        ).scalar()
        if keeper_features:
            db.execute(
                text("DELETE FROM song_features WHERE song_id = :song_id"),
                {"song_id": duplicate_id},
            )
        else:
            db.execute(
                text("UPDATE song_features SET song_id = :keeper WHERE song_id = :duplicate"),
                {"keeper": keeper_id, "duplicate": duplicate_id},
            )
        keeper_genres = db.execute(
            text("SELECT COUNT(*) FROM song_genres WHERE song_id = :song_id"),
            {"song_id": keeper_id},
        ).scalar()
        if not keeper_genres:
            db.execute(
                text("""
                    INSERT INTO song_genres (song_id, genre_id)
                    SELECT :keeper, genre_id FROM song_genres WHERE song_id = :duplicate
                    ON CONFLICT DO NOTHING
                """),
                {"keeper": keeper_id, "duplicate": duplicate_id},
            )
        db.execute(text("DELETE FROM song_genres WHERE song_id = :song_id"), {"song_id": duplicate_id})
        db.execute(text("DELETE FROM song_artists WHERE song_id = :song_id"), {"song_id": duplicate_id})

    def _find_song(self, db: Session, title: str, artist_id: int, youtube_video_id: Optional[str]) -> Optional[int]:
        if youtube_video_id:
            found = self._song_id_for_video(db, youtube_video_id)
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

    def _compact_genre(self, name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", (name or "").casefold())

    def _canonical_genre(self, name: str) -> str:
        cleaned = re.sub(r"\s+", " ", name or "").strip()
        compact = self._compact_genre(cleaned)
        return _GENRE_CANONICAL.get(compact, cleaned)

    def _collapse_duplicate_genres(self, db: Session) -> None:
        """One row per genre. Kpop and K-Pop are the same name."""
        rows = db.execute(text("SELECT id, name FROM genres ORDER BY id")).fetchall()
        groups = {}
        for row in rows:
            groups.setdefault(self._compact_genre(row.name), []).append(row)
        for compact, items in groups.items():
            canonical = _GENRE_CANONICAL.get(compact)
            if not compact or (canonical is None and len(items) < 2):
                continue
            if canonical is None:
                canonical = items[0].name
            keeper = next((item for item in items if item.name == canonical), items[0])
            if keeper.name != canonical:
                db.execute(
                    text("UPDATE genres SET name = :name WHERE id = :id"),
                    {"name": canonical[:100], "id": keeper.id},
                )
            for item in items:
                if item.id == keeper.id:
                    continue
                db.execute(
                    text("""
                        INSERT INTO song_genres (song_id, genre_id)
                        SELECT song_id, :keeper
                        FROM song_genres
                        WHERE genre_id = :duplicate
                        ON CONFLICT DO NOTHING
                    """),
                    {"keeper": keeper.id, "duplicate": item.id},
                )
                db.execute(
                    text("DELETE FROM song_genres WHERE genre_id = :duplicate"),
                    {"duplicate": item.id},
                )
                db.execute(
                    text("DELETE FROM genres WHERE id = :duplicate"),
                    {"duplicate": item.id},
                )

    def _upsert_genre(self, db: Session, name: str) -> int:
        canonical = self._canonical_genre(name)[:100]
        compact = self._compact_genre(canonical)
        rows = db.execute(text("SELECT id, name FROM genres")).fetchall()
        matches = [row for row in rows if self._compact_genre(row.name) == compact]
        if matches:
            keeper = next((row for row in matches if row.name == canonical), matches[0])
            if len(matches) > 1 or keeper.name != canonical:
                self._collapse_duplicate_genres(db)
                found = db.execute(
                    text("SELECT id FROM genres WHERE name = :name"),
                    {"name": canonical},
                ).scalar()
                if found:
                    return found
            return keeper.id
        return db.execute(
            text("""
                INSERT INTO genres (name) VALUES (:name)
                ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
                RETURNING id
            """),
            {"name": canonical},
        ).scalar()

    def _clean_genres(self, genres: list[str], trusted: bool = False) -> list[str]:
        cleaned = []
        seen = set()
        vague = {"music", "songs", "other", "various", "misc", "miscellaneous"}
        for genre in genres:
            name = self._canonical_genre(genre)
            key = name.lower()
            compact = re.sub(r"[^a-z0-9]", "", key)
            if not name or key in _SKIP_TAGS or compact in seen or compact in vague:
                continue
            if re.fullmatch(r"\d{4}", name):
                continue
            if " " in name and not trusted and not _GENRE_HINT.search(name):
                continue
            seen.add(compact)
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
