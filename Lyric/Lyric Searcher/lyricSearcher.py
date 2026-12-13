import re
from urllib.parse import quote

import requests


_TIMESTAMP = re.compile(r"\[(\d+):(\d{2})(?:\.(\d{1,3}))?\]")
_QUOTED = re.compile(
    r"'([^']{2,})'|\"([^\"]{2,})\"|“([^”]{2,})”|‘([^’]{2,})’|「([^」]{2,})」|『([^』]{2,})』"
)
_GROUP = re.compile(r"\s*[(\[\{（【][^)\]\}）】]{0,80}[)\]\}）】]")
_NOISE = re.compile(
        r"official|audio|lyric|lyrics|video|mv|m\s*/\s*v|hd|4k|visualizer|karaoke|feat\.?|ft\.?|featuring|"
    r"color\s*coded|live|remaster|explicit|clean|performance|music\s*video|"
    r"clip\s+officiel|video\s+oficial|offizielles|"
    r"뮤직비디오|뮤비|직캠|가사|오디오|音源|公式|官方|现场|現場|ライブ|letra|paroles",
    re.IGNORECASE,
)
_ARTIST_SPLIT = re.compile(
    r"\s*(?:,|&|/| x |×| feat\.? | ft\.? | featuring |、)\s*",
    re.IGNORECASE,
)
_ARTIST_EXTRA = re.compile(r"[(\[（【]([^)\]）】]+)[)\]）】]")
_VERSION = re.compile(
    r"\b(english|eng|japanese|korean|chinese|instrumental|acoustic|remix)\b(?:\s*(?:ver(?:sion)?|mix))?",
    re.IGNORECASE,
)
_VERSION_NAME = {
    "eng": "english",
    "english": "english",
    "japanese": "japanese",
    "korean": "korean",
    "chinese": "chinese",
    "instrumental": "instrumental",
    "acoustic": "acoustic",
    "remix": "remix",
}


class LyricSearcher:
    """Prefer time-synced lyrics, then fall back to plain lyrics.ovh text."""

    BASE_URL = "https://lrclib.net/api"
    LYRICS_OVH_URL = "https://api.lyrics.ovh/v1"
    _HEADERS = {"User-Agent": "HanyaMusic/1.0 (lyrics lookup)"}

    def get_lyrics(self, song_name: str, artist: str) -> dict | None:
        song_name = (song_name or "").strip()
        artist = (artist or "").strip()
        if not song_name or not artist:
            raise ValueError("song_name and artist are required")

        found = self._lookup(song_name, artist)
        if found:
            return found
        named = self._title_artist(song_name, artist)
        if named and self._normalize(named) != self._normalize(artist):
            return self._lookup(song_name, named)
        return None

    def _lookup(self, song_name: str, artist: str) -> dict | None:
        title = self.clean_title(song_name, artist)
        artists = self.split_artists(artist)
        versions = self._versions(song_name) | self._versions(title)
        record = self._find_record(song_name, title, artists, versions)
        lines = []
        plain = ""
        if record:
            lines = self._parse_synced(
                (record.get("syncedLyrics") or "").strip(),
                record.get("duration"),
            )
            plain = (record.get("plainLyrics") or "").strip()

        if lines:
            return self._result(
                song_name=record.get("trackName") or title,
                artist=record.get("artistName") or artists[0],
                time_synced=True,
                source="lrclib",
                lyrics=plain or "\n".join(line["text"] for line in lines if line["text"]),
                lines=lines,
            )

        lyrics = self._lyrics_ovh_variants(song_name, title, artists)
        if lyrics:
            return self._result(
                song_name=title,
                artist=artists[0],
                time_synced=False,
                source="lyrics.ovh",
                lyrics=lyrics,
                lines=[],
            )

        if plain:
            return self._result(
                song_name=record.get("trackName") or title,
                artist=record.get("artistName") or artists[0],
                time_synced=False,
                source="lrclib",
                lyrics=plain,
                lines=[],
            )
        return None

    @staticmethod
    def _result(song_name: str, artist: str, time_synced: bool, source: str, lyrics: str, lines: list) -> dict:
        return {
            "song_name": song_name,
            "artist": artist,
            "time_synced": time_synced,
            "synced": time_synced,
            "source": source,
            "lyrics": lyrics,
            "lines": lines,
        }

    def clean_title(self, song_name: str, artist: str) -> str:
        """Drop video labels, quotes, and a leading artist so the catalog title remains."""
        raw = (song_name or "").strip()
        quoted = [
            piece.strip()
            for match in _QUOTED.finditer(raw)
            for piece in match.groups()
            if piece and piece.strip()
        ]
        opener = next(
            (index for index, char in enumerate(raw) if char == "'" and (index == 0 or not raw[index - 1].isalnum())),
            None,
        )
        if opener is not None and raw.rfind("'") > opener:
            inner = raw[opener + 1:raw.rfind("'")].strip()
            if len(inner) >= 2:
                quoted.append(inner)
        title = max(quoted, key=len) if quoted else raw
        title = self._strip_noise(title)
        names = [name for name in self.split_artists(artist) if name]
        for name in names:
            title = re.sub(rf"^{re.escape(name)}\s*[-–—|:]\s*", "", title, flags=re.IGNORECASE)
            title = re.sub(rf"\s*[-–—|:]\s*{re.escape(name)}$", "", title, flags=re.IGNORECASE)
        if " - " in title:
            left, right = title.rsplit(" - ", 1)
            left_key = self._normalize(left)
            if right.strip() and any(self._normalize(name) in left_key for name in names):
                title = right.strip()
        title = re.sub(r"\s+", " ", title).strip(" -–—|")
        return title or raw

    def split_artists(self, artist: str) -> list[str]:
        """Main artist first, then featured and parenthetical names."""
        raw = (artist or "").strip()
        extras = [part.strip() for part in _ARTIST_EXTRA.findall(raw)]
        base = _ARTIST_EXTRA.sub(" ", raw)
        names = []
        seen = set()
        for part in _ARTIST_SPLIT.split(base) + extras:
            name = part.strip(" -–—|")
            key = self._normalize(name)
            if not key or key in seen:
                continue
            seen.add(key)
            names.append(name)
        return names or [raw]

    def _title_artist(self, song_name: str, artist: str) -> str:
        """Artist written before the title, as in 'LISA - SaWaDiKa'."""
        if " - " not in song_name:
            return artist
        left, right = [part.strip() for part in song_name.split(" - ", 1)]
        if not left or not right or len(left.split()) > 6:
            return artist
        if self._normalize(artist) and self._normalize(artist) in self._normalize(left):
            return artist
        return left

    def _find_record(self, song_name: str, title: str, artists: list[str], versions: set[str]) -> dict | None:
        try:
            base = self._search_title(title)
            pool = []
            exact = self._get_exact(base, artists[0])
            if exact:
                pool.append(exact)
                if not versions and self._score(exact, base, artists, versions) >= 140:
                    return exact

            pool.extend(self._search_fields(base, artists[0]))
            pool.extend(self._search_query(f"{base} {artists[0]}"))
            if versions:
                pool.extend(self._search_query(f"{base} {' '.join(sorted(versions))} {artists[0]}"))
            if len(artists) > 1:
                second = self._get_exact(base, artists[1])
                if second:
                    pool.append(second)
            best = self._pick(pool, base, artists, versions)
            if best:
                return best

            if self._normalize(base) != self._normalize(song_name):
                pool.extend(self._search_query(f"{song_name} {artists[0]}"))
                return self._pick(pool, base, artists, versions)
            return None
        except ConnectionError:
            return None

    def _lyrics_ovh_variants(self, song_name: str, title: str, artists: list[str]) -> str | None:
        pairs = [(title, artists[0])]
        if len(artists) > 1:
            pairs.append((title, artists[1]))
        if self._normalize(title) != self._normalize(song_name):
            pairs.append((song_name, artists[0]))
        seen = set()
        for track, name in pairs:
            key = (self._normalize(track), self._normalize(name))
            if key in seen:
                continue
            seen.add(key)
            lyrics = self._lyrics_ovh(track, name)
            if lyrics:
                return lyrics
        return None

    def _lyrics_ovh(self, song_name: str, artist: str) -> str | None:
        url = f"{self.LYRICS_OVH_URL}/{quote(artist)}/{quote(song_name)}"
        try:
            response = requests.get(url, timeout=2.5)
        except requests.RequestException as exc:
            raise ConnectionError(f"lyrics.ovh request failed: {exc}") from exc

        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise ConnectionError(f"lyrics.ovh returned an invalid response: {exc}") from exc

        lyrics = (payload.get("lyrics") or "").strip()
        return lyrics or None

    def _get_exact(self, song_name: str, artist: str) -> dict | None:
        response = self._request(
            f"{self.BASE_URL}/get",
            {"track_name": song_name, "artist_name": artist},
        )
        if response.status_code == 404:
            return None
        return self._read_json(response)

    def _search_fields(self, song_name: str, artist: str) -> list:
        return self._search({"track_name": song_name, "artist_name": artist})

    def _search_query(self, query: str) -> list:
        return self._search({"q": query})

    def _search(self, params: dict) -> list:
        response = self._request(f"{self.BASE_URL}/search", params)
        if response.status_code == 404:
            return []
        results = self._read_json(response)
        return results if isinstance(results, list) else []

    def _pick(self, records: list, title: str, artists: list[str], versions: set[str] | None = None) -> dict | None:
        best = None
        best_score = 0
        seen = set()
        versions = versions or set()
        for record in records:
            if not isinstance(record, dict):
                continue
            key = record.get("id") or (record.get("trackName"), record.get("artistName"))
            if key in seen:
                continue
            seen.add(key)
            score = self._score(record, title, artists, versions)
            if score > best_score:
                best = record
                best_score = score
        return best if best_score >= 100 else None

    def _score(self, record: dict, title: str, artists: list[str], versions: set[str] | None = None) -> int:
        found_title = self._base_title(record.get("trackName") or "")
        wanted = self._base_title(title)
        if not found_title or not wanted:
            return -1
        if found_title == wanted:
            title_score = 100
        else:
            shorter, longer = sorted((found_title, wanted), key=len)
            if len(shorter) >= 4 and shorter in longer and len(shorter) / len(longer) >= 0.6:
                title_score = 70
            else:
                return -1

        found_artist = self._normalize(record.get("artistName") or "")
        artist_score = 0
        for name in artists:
            wanted_artist = self._normalize(name)
            if wanted_artist and (wanted_artist in found_artist or found_artist in wanted_artist):
                artist_score = 30
                break
        if artist_score == 0:
            return -1
        synced = 10 if (record.get("syncedLyrics") or "").strip() else 0
        return title_score + artist_score + synced + self._version_score(record, versions or set())

    def _versions(self, title: str) -> set[str]:
        return {
            _VERSION_NAME[match.group(1).lower()]
            for match in _VERSION.finditer(title or "")
        }

    def _search_title(self, title: str) -> str:
        """Title used for catalog search. Apostrophes stay, version labels do not."""
        def drop(match: re.Match) -> str:
            return " " if _VERSION.search(match.group(0)) else match.group(0)

        text = _GROUP.sub(drop, title or "")
        text = _VERSION.sub(" ", text)
        text = re.sub(r"\bver(?:sion)?\b", " ", text, flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", text).strip(" -–—|")

    def _base_title(self, title: str) -> str:
        def drop(match: re.Match) -> str:
            return " " if _VERSION.search(match.group(0)) else match.group(0)

        text = _GROUP.sub(drop, title or "")
        text = _VERSION.sub(" ", text)
        text = re.sub(r"\bver(?:sion)?\b", " ", text, flags=re.IGNORECASE)
        return self._normalize(text)

    def _version_score(self, record: dict, versions: set[str]) -> int:
        found = self._versions(record.get("trackName") or "")
        lyrics = f"{record.get('plainLyrics') or ''}\n{record.get('syncedLyrics') or ''}"
        wanted = versions & {"english", "japanese", "korean", "chinese"}
        if wanted:
            if "remix" in found and "remix" not in versions:
                return -30
            lyric_language = self._lyric_language(lyrics)
            if lyric_language in wanted and lyric_language in found:
                return 50
            if lyric_language in wanted:
                return 20
            if lyric_language and lyric_language not in wanted:
                return -40
            if found & wanted:
                return 15
            return 0
        if "remix" in versions:
            return 40 if "remix" in found else -20
        if found & {"english", "japanese", "korean", "chinese", "remix", "instrumental", "acoustic"}:
            return -25
        return 10

    @staticmethod
    def _lyric_language(text: str) -> str | None:
        kana = hangul = cjk = latin = 0
        for char in text or "":
            code = ord(char)
            if 0x3040 <= code <= 0x30FF:
                kana += 1
            elif 0xAC00 <= code <= 0xD7AF:
                hangul += 1
            elif 0x4E00 <= code <= 0x9FFF:
                cjk += 1
            elif char.isascii() and char.isalpha():
                latin += 1
        total = kana + hangul + cjk + latin
        if total < 20:
            return None
        if hangul / total >= 0.08 and hangul >= kana:
            return "korean"
        if kana / total >= 0.05:
            return "japanese"
        if cjk / total >= 0.08:
            return "chinese"
        if latin / total >= 0.85 and kana + hangul + cjk == 0:
            return "english"
        return None

    def _strip_noise(self, title: str) -> str:
        def drop(match: re.Match) -> str:
            return " " if _NOISE.search(match.group(0)) else match.group(0)

        cleaned = _GROUP.sub(drop, title)
        cleaned = re.sub(
            r"\s+(?:feat|ft|featuring)\.?\s+.+$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        return re.sub(r"\s+", " ", cleaned).strip()

    @staticmethod
    def _normalize(value: str) -> str:
        text = (value or "").casefold()
        text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
        return re.sub(r"\s+", " ", text).strip()

    def _request(self, url: str, params: dict) -> requests.Response:
        try:
            return requests.get(url, params=params, headers=self._HEADERS, timeout=2.5)
        except requests.RequestException as exc:
            raise ConnectionError(f"LRCLIB request failed: {exc}") from exc

    def _read_json(self, response: requests.Response):
        try:
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            raise ConnectionError(f"LRCLIB returned an invalid response: {exc}") from exc

    @staticmethod
    def _timestamp_ms(match: re.Match) -> int:
        minutes = int(match.group(1))
        seconds = int(match.group(2))
        fraction = match.group(3) or "0"
        if len(fraction) == 1:
            millis = int(fraction) * 100
        elif len(fraction) == 2:
            millis = int(fraction) * 10
        else:
            millis = int(fraction[:3])
        return (minutes * 60 + seconds) * 1000 + millis

    def _parse_synced(self, lrc: str, duration) -> list[dict]:
        if not lrc:
            return []

        lines = []
        for raw in lrc.splitlines():
            stamps = list(_TIMESTAMP.finditer(raw))
            if not stamps:
                continue
            text = raw[stamps[-1].end():].strip()
            for stamp in stamps:
                lines.append({"start_ms": self._timestamp_ms(stamp), "text": text})

        lines.sort(key=lambda line: line["start_ms"])
        for index, line in enumerate(lines):
            if index + 1 < len(lines):
                line["end_ms"] = lines[index + 1]["start_ms"]
            else:
                line["end_ms"] = self._duration_ms(duration, line["start_ms"])
        return lines

    @staticmethod
    def _duration_ms(duration, start_ms: int) -> int | None:
        if not isinstance(duration, (int, float)):
            return None
        millis = int(duration * 1000) if duration < 100_000 else int(duration)
        if millis > start_ms:
            return millis
        return None
