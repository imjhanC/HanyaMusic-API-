import re
from urllib.parse import quote

import requests


_TIMESTAMP = re.compile(r"\[(\d+):(\d{2})(?:\.(\d{1,3}))?\]")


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

        record = self._find_record(song_name, artist)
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
                song_name=record.get("trackName") or song_name,
                artist=record.get("artistName") or artist,
                time_synced=True,
                source="lrclib",
                lyrics=plain or "\n".join(line["text"] for line in lines if line["text"]),
                lines=lines,
            )

        lyrics = self._lyrics_ovh(song_name, artist)
        if lyrics:
            return self._result(
                song_name=song_name,
                artist=artist,
                time_synced=False,
                source="lyrics.ovh",
                lyrics=lyrics,
                lines=[],
            )

        if plain:
            return self._result(
                song_name=record.get("trackName") or song_name,
                artist=record.get("artistName") or artist,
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

    def _find_record(self, song_name: str, artist: str) -> dict | None:
        try:
            record = self._get_exact(song_name, artist)
            if record and (record.get("syncedLyrics") or "").strip():
                return record
            return self._search_synced(song_name, artist) or record
        except ConnectionError:
            return None

    def _lyrics_ovh(self, song_name: str, artist: str) -> str | None:
        url = f"{self.LYRICS_OVH_URL}/{quote(artist)}/{quote(song_name)}"
        try:
            response = requests.get(url, timeout=15)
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

    def _search_synced(self, song_name: str, artist: str) -> dict | None:
        response = self._request(
            f"{self.BASE_URL}/search",
            {"track_name": song_name, "artist_name": artist},
        )
        if response.status_code == 404:
            return None
        results = self._read_json(response)
        if not isinstance(results, list):
            return None
        for item in results:
            if (item.get("syncedLyrics") or "").strip():
                return item
        return None

    def _request(self, url: str, params: dict) -> requests.Response:
        try:
            return requests.get(url, params=params, headers=self._HEADERS, timeout=15)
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
