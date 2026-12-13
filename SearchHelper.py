import yt_dlp
import threading
import os
import re
import time
import uuid
import subprocess
import tempfile
from typing import Dict, List, Optional
from fastapi import HTTPException
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
import yt_dlp
from fastapi import HTTPException

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(_BASE_DIR, 'cookies.txt')  # Get the authenticated cookies.txt file path

# Deno path configuration for yt-dlp JS challenges solver ( Security bypass )
_DENO_PATH = os.path.join(_BASE_DIR, 'venv', 'lib64', 'python3.12', 'site-packages', 'deno.exe')
if not os.path.exists(_DENO_PATH):
    _DENO_PATH = os.path.join(_BASE_DIR, 'venv', 'lib', 'python3.12', 'site-packages', 'deno.exe')
_VENV_BIN = os.path.join(_BASE_DIR, 'venv', 'bin')
if _VENV_BIN not in os.environ.get("PATH", ""):
    os.environ["PATH"] = f"{_VENV_BIN}{os.pathsep}{os.environ.get('PATH', '')}"


class SearchHelper:
    @staticmethod
    def format_duration_fast(seconds):
        if not seconds or seconds <= 0:
            return "0:00"
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        if hours > 0:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes}:{secs:02d}"

    @staticmethod
    def format_views_fast(view_count):
        if not view_count or view_count <= 0:
            return "0 views"
        if view_count >= 1_000_000_000:
            return f"{view_count / 1_000_000_000:.1f}B views"
        elif view_count >= 1_000_000:
            return f"{view_count / 1_000_000:.1f}M views"
        elif view_count >= 1_000:
            return f"{view_count / 1_000:.1f}K views"
        return f"{view_count:,} views"

    @staticmethod
    def get_common_headers():
        return {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-us,en;q=0.5',
            'Sec-Fetch-Mode': 'navigate',
            'Accept-Encoding': 'gzip, deflate',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        }

    @staticmethod
    def _get_cookie_opts() -> dict:
        if os.path.isfile(COOKIES_FILE):
            print(f"[CookieOpts] Using cookies from: {COOKIES_FILE}")
            return {'cookiefile': COOKIES_FILE}
        else:
            print(f"[CookieOpts] WARNING: cookies.txt not found at '{COOKIES_FILE}'.")
            return {}

    @staticmethod
    def is_valid_video(entry: Dict) -> bool:
        if not entry:
            return False
        video_id = entry.get('id', '')
        url = entry.get('url', '')
        if '/shorts/' in url or 'shorts' in video_id.lower():
            return False
        if not video_id or len(video_id) != 11:
            return False
        duration = entry.get('duration')
        if duration is not None and duration < 61:
            return False
        return True

    _REJECT_AUDIO = re.compile(
        r"("
        r"\bmusic\s*videos?\b|\bofficial\s+videos?\b|\bofficial\s+mvs?\b|"
        r"\bm\s*/\s*v\b|\(mv\)|\[mv\]|\bmv\b|"
        r"\bvideo\s+oficial\b|\bclip\s+officiel\b|\boffizielles\s+video\b|"
        r"\bvideoclip\b|\bvideo\s+musicale\b|\bclipe\s+oficial\b|"
        r"\blive\s+(at|from|in|on|performance|version|session|concert|clip|stage)\b|"
        r"[\(\[]\s*live\s*[\)\]]|"
        r"\ben\s+vivo\b|\bao\s+vivo\b|\bdal\s+vivo\b|\ben\s+concert\b|"
        r"\bconcert\b|\bconcierto\b|\bfan\s*cams?\b|\bfancams?\b|"
        r"\bdance\s+practice\b|\bdance\s+ver(?:sion)?\b|\bstage\s+mix\b|"
        r"\bperformance\s+video\b|\bfull\s+performance\b|"
        r"\bsped\s*up\b|\bnightcore\b|\bslowed\b|\breverb\b|\b8d\b|"
        r"\bcover\b|\bremix\b|\binstrumental\b|\bkaraoke\b|"
        r"뮤직비디오|뮤비|직캠|무대|라이브|공연|"
        r"ミュージックビデオ|ライブ|"
        r"音乐视频|官方\s*MV|现场版|現場版|演唱会|演唱會|直播|"
        r"فيديو\s*كليب"
        r")",
        re.IGNORECASE,
    )
    _OFFICIAL_AUDIO = (
        "official audio",
        "audio officiel",
        "audio oficial",
        "offizielles audio",
        "audio ufficiale",
        "官方音频",
        "官方音源",
        "公式音源",
        "公式オーディオ",
        "오디오",
    )
    _LYRICS = re.compile(
        r"(\blyrics?\b|\bletra\b|\bparoles\b|歌词|歌詞|가사)",
        re.IGNORECASE,
    )

    @classmethod
    def is_studio_audio(cls, title: str, uploader: str = "") -> bool:
        """Studio upload, not a music video or live performance."""
        text = f"{title or ''} {uploader or ''}"
        if cls._REJECT_AUDIO.search(text):
            return False
        return True

    @classmethod
    def _audio_rank(cls, title: str, uploader: str = "") -> int:
        title_l = (title or "").casefold()
        uploader_l = (uploader or "").casefold()
        if any(phrase in title_l for phrase in cls._OFFICIAL_AUDIO):
            return 0
        if uploader_l.endswith("- topic") or uploader_l.endswith(" topic"):
            return 1
        if re.search(r"\baudio\b", title_l) or "音源" in title:
            return 2
        if cls._LYRICS.search(title or ""):
            return 3
        return 4

    @classmethod
    def pick_studio_audio(
        cls,
        results: List[Dict],
        song_title: str = "",
        artist: str = "",
    ) -> Optional[Dict]:
        ranked = cls.rank_audio(results, song_title=song_title, artist=artist)
        if not ranked:
            return None
        return ranked[0]

    _AUDIO_NOISE_GROUP = re.compile(r"\s*[\(\[\{（【][^)\]\}）】]{0,80}[\)\]\}）】]")
    _AUDIO_NOISE = re.compile(
        r"official|audio|lyric|lyrics|mv|m\s*/\s*v|hd|4k|visualizer|karaoke|"
        r"music\s*video|오디오|音源|가사|歌词|歌詞|letra|paroles",
        re.IGNORECASE,
    )
    _HANGUL_OR_CJK = re.compile(r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF\u3040-\u30FF\u4E00-\u9FFF]")

    _LOOSE_EXTRA = re.compile(
        r"\b(?:\d+\s*hours?|hours?|playlist|compilation|mashup|tutorial|react(?:ing|ion)?|"
        r"interview|podcast|explained|karaoke|loop|extended|greatest\s+hits|lyrics?)\b",
        re.IGNORECASE,
    )

    @classmethod
    def rank_audio(
        cls,
        results: List[Dict],
        query: str = "",
        song_title: str = "",
        artist: str = "",
        artist_query: bool = False,
    ) -> List[Dict]:
        """The studio recording of this song first. Loops, talk, and lyric uploads sink."""
        ranked = []
        asked = query or f"{song_title} {artist}"
        for index, item in enumerate(results or []):
            title = item.get("title") or ""
            uploader = item.get("uploader") or ""
            if not cls.is_studio_audio(title, uploader):
                continue
            performer = cls.artist_from_result(title, uploader)
            if artist_query:
                named = cls._matching_side(title, asked)
                if named:
                    performer = named
            elif performer.casefold() == (uploader or "").strip().casefold():
                named = cls._artist_beside_title(title, asked, uploader)
                if named:
                    performer = named
            performer = cls._strip_index(performer)
            song = cls._strip_index(cls._song_title(title, performer))
            if " / " in song:
                head = song.split(" / ", 1)[0].strip()
                if head and cls._covers(head, cls._query_tokens(asked)):
                    song = head
            if " | " in song:
                head = song.split(" | ", 1)[0].strip()
                if len(cls._loose(head)) >= 2:
                    song = head
            song = re.sub(r"(?:\s+#\w+)+$", "", song).strip()
            wanted_title = cls.clean_audio_title(song_title) if song_title else ""
            if wanted_title and not cls._text_has(title, wanted_title):
                continue
            if artist and not cls._text_has(f"{title} {performer}", artist):
                continue
            rank = cls._audio_rank(title, uploader)
            missing, length_bucket, extra = cls._match_score(
                query, title, song, performer or uploader, item.get("duration")
            )
            named_artist = 1 if artist and not cls._text_has(performer or "", artist) else 0
            ranked.append((
                missing,
                named_artist,
                0 if rank <= 1 else 1,
                length_bucket,
                extra,
                rank,
                index,
                {
                    **item,
                    "title": song,
                    "uploader": performer or uploader,
                    "artist": performer or uploader,
                    "_audio_rank": rank,
                },
            ))
        if not ranked:
            return []
        best_missing = min(row[0] for row in ranked)
        if best_missing == 0:
            ranked = [row for row in ranked if row[0] == 0]
        songs = [row for row in ranked if row[3] == 0 and row[4] < 3]
        if songs and not artist_query:
            ranked = songs
        ranked.sort()
        return [row[-1] for row in ranked]

    @classmethod
    def _match_score(cls, query: str, raw_title: str, song: str, performer: str, duration) -> tuple:
        stop = {"official", "audio", "topic", "the", "by", "mv", "song", "ft", "feat"}
        tokens = [token for token in cls._loose(query).split() if token not in stop and len(token) > 1]
        hay = set(cls._loose(f"{raw_title} {performer}").split())
        missing = sum(1 for token in tokens if token not in hay) if tokens else 0
        title_words = [word for word in cls._loose(song).split() if word not in stop]
        query_words = set(tokens)
        extra = sum(1 for word in title_words if word not in query_words)
        asked = cls._loose(query)
        for junk in cls._LOOSE_EXTRA.findall(raw_title or ""):
            if cls._loose(junk) not in asked:
                extra += 3
        seconds = cls._duration_seconds(duration)
        if seconds is None or 90 <= seconds <= 480:
            bucket = 0
        elif seconds <= 900:
            bucket = 1
        else:
            bucket = 2
        return missing, bucket, extra

    @staticmethod
    def _duration_seconds(value) -> Optional[int]:
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
        parts = str(value or "").split(":")
        if not parts or not all(part.isdigit() for part in parts):
            return None
        numbers = [int(part) for part in parts]
        if len(numbers) == 2:
            return numbers[0] * 60 + numbers[1]
        if len(numbers) == 3:
            return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
        return None

    _WRAPPED_QUOTE = re.compile(
        r"^(?P<pre>.*?)(?:^|(?<=\s)|(?<=[\(\[（|]))['\"“‘「『](?P<body>[^'\"”’」』]{1,80})['\"”’」』]"
    )

    @classmethod
    def _wrapped_quote(cls, title: str) -> Optional[tuple]:
        """A real quoted title. An apostrophe inside God's Plan is not a quote."""
        match = cls._WRAPPED_QUOTE.search(title or "")
        if not match:
            return None
        return (match.group("pre") or "").strip(), (match.group("body") or "").strip()

    @classmethod
    def _strip_index(cls, value: str) -> str:
        return re.sub(r"^\d+\s*[.)]\s*", "", value or "").strip()

    @classmethod
    def _song_title(cls, title: str, artist: str) -> str:
        cleaned = cls.clean_audio_title(title)
        quoted = cls._wrapped_quote(cleaned)
        if quoted and quoted[1]:
            inner = cls.clean_audio_title(quoted[1]).strip(" -")
            if inner and cls._loose(inner) != cls._loose(artist):
                return inner
        artist_key = cls._loose(artist).replace(" ", "")
        if " - " in cleaned and len(artist_key) >= 3:
            left, right = [part.strip() for part in cleaned.split(" - ", 1)]
            left_key = cls._loose(left).replace(" ", "")
            right_key = cls._loose(right).replace(" ", "")
            if left_key and (left_key in artist_key or artist_key in left_key):
                return right or cleaned
            if right_key and (right_key in artist_key or artist_key in right_key):
                return left or cleaned
        if artist and re.match(rf"{re.escape(artist)}\s*[-–—|:]\s*\S", cleaned, flags=re.IGNORECASE):
            rest = re.sub(rf"^{re.escape(artist)}\s*[-–—|:]\s*", "", cleaned, flags=re.IGNORECASE).strip()
            if rest:
                return rest
        return cleaned

    @classmethod
    def audio_search_results(cls, results: List[Dict], query: str = "", artist_query: bool = False) -> List[Dict]:
        """Studio-audio hits only, best match first, with the performer instead of the YouTube channel."""
        return cls.rank_audio(results, query=query, artist_query=artist_query)

    _QUERY_STOP = {"official", "audio", "topic", "the", "by", "mv", "song", "ft", "feat"}

    @classmethod
    def _query_tokens(cls, query: str) -> List[str]:
        return [
            token for token in cls._loose(query).split()
            if token not in cls._QUERY_STOP and len(token) > 1
        ]

    @classmethod
    def _same_credit(cls, side: str, channel: str) -> bool:
        """The channel names this side. A short name does not match inside a longer word."""
        side_words = [word for word in cls._loose(side).split() if len(word) > 1]
        channel_words = [
            word for word in cls._loose(channel).split()
            if len(word) > 1 and word not in {"the", "official"}
        ]
        if not side_words or not channel_words:
            return False
        if all(word in side_words for word in channel_words):
            return True
        if len("".join(channel_words)) >= 4:
            side_key = "".join(side_words)
            channel_key = "".join(channel_words)
            return side_key in channel_key or channel_key in side_key
        return False

    @classmethod
    def _covers(cls, text: str, tokens: List[str]) -> bool:
        """Whole words. A short name such as IVE does not match inside 'live'."""
        if not tokens:
            return False
        words = cls._loose(text).split()
        word_set = set(words)
        if all(token in word_set for token in tokens):
            return True
        compact = "".join(words)
        if len(tokens) >= 2 and "".join(tokens) in compact:
            return True
        if len(tokens) == 1 and len(tokens[0]) >= 4 and tokens[0] in compact:
            return True
        return False

    @classmethod
    def _written_performer(cls, title: str) -> str:
        """Artist written in the title, before the channel name is considered."""
        quoted = cls._wrapped_quote(title or "")
        if quoted and quoted[0]:
            name = cls._latin_name(quoted[0])
            if name and cls._name_side(name):
                return name
        if " - " in (title or ""):
            left = cls._strip_index(cls.clean_audio_title(title.split(" - ", 1)[0])).strip()
            if cls._name_side(left):
                return left
        return ""

    @classmethod
    def _latin_name(cls, value: str) -> str:
        prefix = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", " ", value or "").strip()
        latin = []
        for token in prefix.split():
            if cls._HANGUL_OR_CJK.search(token):
                break
            latin.append(token)
        return " ".join(latin) or prefix

    @classmethod
    def query_is_artist(cls, query: str, results: List[Dict]) -> bool:
        """True when the query is the performer and the song title changes from video to video."""
        tokens = cls._query_tokens(query)
        if not tokens or len(tokens) > 4:
            return False
        artist_hits = 0
        song_hits = 0
        for item in results or []:
            title = item.get("title") or ""
            performer = cls._written_performer(title) or cls.artist_from_result(title, item.get("uploader") or "")
            song = cls._song_title(title, performer)
            performer_hit = cls._covers(performer, tokens)
            song_hit = cls._covers(song, tokens)
            if performer_hit and not song_hit:
                artist_hits += 1
            elif song_hit or (cls._covers(title, tokens) and not performer_hit):
                song_hits += 1
        return artist_hits >= 3 and artist_hits > song_hits

    @classmethod
    def _matching_side(cls, title: str, query: str) -> str:
        """The side of the title that is the artist the user typed."""
        tokens = cls._query_tokens(query)
        if not tokens:
            return ""
        quoted = cls._wrapped_quote(title or "")
        if quoted and quoted[0]:
            name = cls._latin_name(quoted[0])
            if name and cls._covers(name, tokens):
                return name
        if " - " in (title or ""):
            left, right = [cls.clean_audio_title(part).strip() for part in title.split(" - ", 1)]
            if cls._covers(left, tokens) and not cls._covers(right, tokens) and cls._name_side(left):
                return left
            if cls._covers(right, tokens) and not cls._covers(left, tokens) and cls._name_side(right):
                return right
        return ""

    @classmethod
    def prefer_artist_songs(cls, primary: List[Dict], extra: List[Dict], query: str) -> List[Dict]:
        """Studio songs by this artist, one row per song, channel uploads after."""
        tokens = cls._query_tokens(query)
        chosen = []
        seen_ids = set()
        seen_titles = set()
        query_key = cls._loose(query)
        for item in list(primary or []) + list(extra or []):
            artist = item.get("artist") or item.get("uploader") or ""
            if tokens and not cls._covers(artist, tokens):
                continue
            title = (item.get("title") or "").strip()
            title_key = cls._loose(title)
            video_id = item.get("videoId")
            if not video_id or not title_key or video_id in seen_ids or title_key in seen_titles:
                continue
            if title_key == query_key:
                continue
            seen_ids.add(video_id)
            seen_titles.add(title_key)
            chosen.append(item)
        return chosen

    @classmethod
    def prefer_song_takes(cls, primary: List[Dict], extra: List[Dict], query: str) -> List[Dict]:
        """Studio uploads of this song, official audio first. The channel stays out of the name."""
        tokens = cls._query_tokens(query)
        chosen = []
        seen_ids = set()
        for item in list(primary or []) + list(extra or []):
            video_id = item.get("videoId")
            if not video_id or video_id in seen_ids:
                continue
            blob = f"{item.get('title') or ''} {item.get('artist') or ''} {item.get('uploader') or ''}"
            if tokens and not cls._covers(blob, tokens):
                continue
            seen_ids.add(video_id)
            chosen.append(item)
        clean = [
            item for item in chosen
            if "|" not in (item.get("artist") or "") and len(item.get("artist") or "") <= 48
        ]
        return clean or chosen

    @classmethod
    def related_search_results(
        cls,
        results: List[Dict],
        query: str = "",
        exclude_ids: Optional[List[str]] = None,
    ) -> List[Dict]:
        """Same search, without the studio cutoff. Covers, videos, and lyric uploads stay."""
        excluded = {video_id for video_id in (exclude_ids or []) if video_id}
        stop = {"official", "audio", "topic", "the", "by", "mv", "song", "ft", "feat"}
        tokens = [token for token in cls._loose(query).split() if token not in stop and len(token) > 1]
        ranked = []
        seen = set()
        for index, item in enumerate(results or []):
            video_id = item.get("videoId")
            if not video_id or video_id in excluded or video_id in seen:
                continue
            title = item.get("title") or ""
            uploader = item.get("uploader") or ""
            blob = f"{title} {uploader}"
            if tokens:
                missing = sum(1 for token in tokens if not cls._covers(blob, [token]))
                if missing >= len(tokens):
                    continue
                if len(tokens) >= 4 and missing > len(tokens) // 2:
                    continue
            else:
                missing = 0
            seen.add(video_id)
            performer = cls.artist_from_result(title, uploader)
            seconds = cls._duration_seconds(item.get("duration"))
            if seconds is None or seconds <= 600:
                bucket = 0
            elif seconds <= 1200:
                bucket = 1
            else:
                bucket = 2
            ranked.append((missing, bucket, index, {**item, "artist": performer or uploader}))
        ranked.sort()
        return [row[-1] for row in ranked]

    @classmethod
    def _text_has(cls, haystack: str, needle: str) -> bool:
        hay = cls._loose(haystack)
        need = cls._loose(needle)
        if not need:
            return False
        if len(need) <= 3:
            return need in hay.split()
        return need.replace(" ", "") in hay.replace(" ", "")

    @classmethod
    def _query_matches(cls, haystack: str, query: str) -> bool:
        stop = {"official", "audio", "topic", "the", "by", "mv", "song"}
        tokens = [token for token in cls._loose(query).split() if token not in stop and len(token) > 1]
        if not tokens:
            return True
        hay = cls._loose(haystack)
        return all(token in hay for token in tokens)

    @staticmethod
    def _loose(value: str) -> str:
        text = (value or "").casefold()
        text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    def clean_audio_title(cls, title: str) -> str:
        def drop(match: re.Match) -> str:
            return " " if cls._AUDIO_NOISE.search(match.group(0)) else match.group(0)

        cleaned = cls._AUDIO_NOISE_GROUP.sub(drop, title or "")
        cleaned = re.sub(r"\s+\bmv\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"\s+(?:official\s+audio|audio\s+officiel|audio\s+oficial|offizielles\s+audio|audio\s+ufficiale)\s*$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" -")
        return cleaned or (title or "")

    @classmethod
    def artist_from_result(cls, title: str, uploader: str) -> str:
        """Performer named in the title. YouTube channels such as SMTOWN are not the artist."""
        channel = (uploader or "").strip()
        topic = re.sub(r"\s*-\s*topic$", "", channel, flags=re.IGNORECASE).strip()
        if topic and topic.casefold() != channel.casefold():
            return topic

        quoted = cls._wrapped_quote(title or "")
        if quoted and quoted[0]:
            name = cls._latin_name(quoted[0])
            if name:
                return name

        channel_name = re.sub(r"vevo$", "", channel, flags=re.IGNORECASE).strip()
        if " - " in (title or "") and len(cls._loose(channel_name)) >= 3:
            left, right = [part.strip() for part in title.split(" - ", 1)]
            other = {id(left): right, id(right): left}
            for side in (left, right):
                if cls._name_side(side):
                    continue
                if cls._same_credit(side, channel_name) and cls._name_side(other[id(side)]):
                    return cls.clean_audio_title(other[id(side)])
            for side in (left, right):
                if cls._same_credit(side, channel_name):
                    return cls.clean_audio_title(side)
        if " - " in (title or "") and cls._LYRICS.search(title or ""):
            left = title.split(" - ", 1)[0].strip()
            if 1 <= len(left.split()) <= 5:
                return cls.clean_audio_title(left)
        return channel

    _ARTIST_NOISE = re.compile(
        r"\b(?:official|audio|lyric|lyrics|video|topic|playlist|hours?|mv|hd|live|remix|cover|version)\b",
        re.IGNORECASE,
    )

    @classmethod
    def _name_side(cls, value: str) -> bool:
        if re.search(r"[|/]", value or ""):
            return False
        words = cls._loose(value).split()
        if not words or len(words) > 5:
            return False
        if any(any(ch.isdigit() for ch in word) for word in words):
            return False
        if cls._ARTIST_NOISE.search(value or ""):
            return False
        return True

    @classmethod
    def _artist_beside_title(cls, title: str, query: str, uploader: str = "") -> str:
        """Use Artist - Title when the query names only one side."""
        if " - " not in (title or ""):
            return ""
        left, right = [cls.clean_audio_title(part).strip() for part in title.split(" - ", 1)]
        stop = {"official", "audio", "topic", "the", "by", "mv", "song", "ft", "feat"}
        tokens = [
            token for token in cls._loose(query).split()
            if token not in stop and len(token) > 1
        ]
        channel = [
            token for token in cls._loose(uploader).split()
            if token not in stop and len(token) > 1
        ]

        def overlap(side: str) -> int:
            return len(set(cls._loose(side).split()) & set(tokens))

        def channel_role(side: str) -> str:
            side_tokens = [
                token for token in cls._loose(side).split()
                if token not in stop and len(token) > 1
            ]
            if not channel or not side_tokens:
                return ""
            if cls._covers(side, channel) and cls._covers(uploader, side_tokens):
                return "exact"
            if cls._covers(side, channel):
                return "contains"
            return ""

        left_hit, right_hit = overlap(left), overlap(right)
        if channel and left_hit and right_hit:
            left_role, right_role = channel_role(left), channel_role(right)
            if left_role == "exact" and cls._name_side(left):
                return left
            if right_role == "exact" and cls._name_side(right):
                return right
            if left_role == "contains" and right_role != "exact" and cls._name_side(right):
                return right
            if right_role == "contains" and left_role != "exact" and cls._name_side(left):
                return left
        if left_hit and right_hit:
            if cls._name_side(left):
                return left
            if cls._name_side(right):
                return right
        if right_hit > left_hit and left_hit == 0 and cls._name_side(left):
            return left
        if left_hit > right_hit and right_hit == 0 and cls._name_side(right):
            return right
        return ""

    @classmethod
    def _search_options(cls) -> dict:
        """Listing options only. Stream extraction (formats, JS runtimes) is not needed to search."""
        return {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': True,
            'skip_download': True,
            'ignoreerrors': True,
            'noplaylist': True,
            'socket_timeout': 6,
            'retries': 0,
            'extractor_retries': 0,
            'http_headers': cls.get_common_headers(),
            'nocheckcertificate': True,
            'no_color': True,
            'extractor_args': {
                'youtube': {'skip': ['hls', 'dash', 'translated_subs']}
            },
            **cls._get_cookie_opts(),
        }

    _YOUTUBE_SEARCH_URL = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
    _YOUTUBE_WALK = (
        "contents",
        "twoColumnSearchResultsRenderer",
        "primaryContents",
        "sectionListRenderer",
        "itemSectionRenderer",
        "onResponseReceivedCommands",
        "appendContinuationItemsAction",
        "continuationItems",
    )

    @classmethod
    def youtube_search_page(cls, query: str, continuation: str = "") -> tuple:
        """One page of YouTube search results and the token for the next page."""
        payload = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20241210.01.00",
                    "hl": "en",
                    "gl": "US",
                }
            }
        }
        if continuation:
            payload["continuation"] = continuation
        else:
            payload["query"] = (query or "").strip()
        response = requests.post(
            cls._YOUTUBE_SEARCH_URL,
            json=payload,
            headers={
                "User-Agent": cls.get_common_headers()["User-Agent"],
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=(2.5, 5),
        )
        response.raise_for_status()
        videos = []
        token = cls._collect_youtube_videos(response.json(), videos, set())
        return videos, token

    @classmethod
    def _collect_youtube_videos(cls, node, videos: list, seen: set, depth: int = 0) -> str:
        if depth > 12:
            return ""
        token = ""
        if isinstance(node, list):
            for item in node:
                found = cls._collect_youtube_videos(item, videos, seen, depth + 1)
                token = token or found
            return token
        if not isinstance(node, dict):
            return ""
        renderer = node.get("videoRenderer")
        if isinstance(renderer, dict):
            item = cls._video_from_renderer(renderer)
            video_id = item.get("videoId") if item else ""
            if video_id and video_id not in seen:
                seen.add(video_id)
                videos.append(item)
        command = (
            (node.get("continuationItemRenderer") or {}).get("continuationEndpoint") or {}
        ).get("continuationCommand") or {}
        if command.get("token"):
            token = command["token"]
        for key in cls._YOUTUBE_WALK:
            if key in node:
                found = cls._collect_youtube_videos(node[key], videos, seen, depth + 1)
                token = token or found
        return token

    @classmethod
    def _video_from_renderer(cls, video: dict) -> Optional[Dict]:
        video_id = video.get("videoId") or ""
        if len(video_id) != 11:
            return None
        for badge in video.get("badges") or []:
            label = ((badge.get("metadataBadgeRenderer") or {}).get("label") or "").upper()
            if label in {"LIVE", "SHORTS"}:
                return None
        length = ((video.get("lengthText") or {}).get("simpleText")) or ""
        seconds = cls._duration_seconds(length)
        if seconds is not None and seconds < 61:
            return None
        title_runs = (video.get("title") or {}).get("runs") or []
        title = "".join(part.get("text") or "" for part in title_runs) or (video.get("title") or {}).get("simpleText") or "No Title"
        owner_runs = (video.get("ownerText") or {}).get("runs") or (video.get("longBylineText") or {}).get("runs") or []
        uploader = (owner_runs[0].get("text") if owner_runs else "") or "Unknown"
        views = (
            (video.get("viewCountText") or {}).get("simpleText")
            or (video.get("shortViewCountText") or {}).get("simpleText")
            or "0 views"
        )
        return {
            "title": str(title)[:100],
            "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
            "videoId": video_id,
            "uploader": str(uploader)[:50],
            "duration": length or "Live/Unknown",
            "view_count": views,
            "url": f"https://www.youtube.com/watch?v={video_id}",
        }

    @classmethod
    def _youtube_results(cls, query: str, limit: int) -> List[Dict]:
        started = time.perf_counter()
        videos, token = cls.youtube_search_page(query)
        if token and len(videos) < limit:
            more, _next = cls.youtube_search_page(query, token)
            seen = {item.get("videoId") for item in videos}
            for item in more:
                video_id = item.get("videoId")
                if video_id and video_id not in seen:
                    seen.add(video_id)
                    videos.append(item)
                if len(videos) >= limit:
                    break
        print(f"[SEARCH] {len(videos[:limit])} videos in {time.perf_counter() - started:.2f}s")
        return videos[:limit]

    # Perform search based on keywords and return 20 results
    @classmethod
    def perform_search(cls, query: str, limit: Optional[int] = None) -> List[Dict]:
        if not query:
            return []
        target_limit = limit if limit else 20
        clean_query = query.strip()
        try:
            found = cls._youtube_results(clean_query, target_limit)
            if found:
                return found
        except Exception as exc:
            print(f"[SEARCH] Direct search failed for '{clean_query}': {exc}")
        return cls._ytdlp_search(clean_query, target_limit)

    @classmethod
    def _ytdlp_search(cls, query: str, limit: Optional[int] = None) -> List[Dict]:
        if not query:
            return []
        try:
            thread_name = threading.current_thread().name
            clean_query = query.strip()
            print(f"[{thread_name}] Searching for: '{clean_query}'")

            # One YouTube page is about 20 videos. Fetching twice the limit
            # waits on extra pages before any row can be returned.
            target_limit = limit if limit else 20
            with yt_dlp.YoutubeDL(cls._search_options()) as ydl:
                search_results = ydl.extract_info(
                    f"ytsearch{target_limit}:{clean_query}", download=False
                )

            if not search_results or 'entries' not in search_results:
                return []

            filtered = []
            seen = set()

            for entry in search_results.get('entries', []):
                if not entry or not cls.is_valid_video(entry):
                    continue
                vid = entry.get('id')
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                filtered.append({
                    'title':         str(entry.get('title', 'No Title'))[:100],
                    'thumbnail_url': f"https://img.youtube.com/vi/{vid}/maxresdefault.jpg",
                    'videoId':       vid,
                    'uploader':      str(entry.get('uploader', 'Unknown'))[:50],
                    'duration':      cls.format_duration_fast(entry.get('duration')) if entry.get('duration') else 'Live/Unknown',
                    'view_count':    cls.format_views_fast(entry.get('view_count')),
                    'url':           f"https://www.youtube.com/watch?v={vid}"
                })
                if len(filtered) >= target_limit:
                    break

            print(f"[{thread_name}] {len(filtered)} valid results")
            return filtered

        except Exception as e:
            print(f"[SEARCH] yt-dlp search failed: {e}")
            return []

    # Extract high quality AUDIO STREAM from a Youtube Video ID
    @classmethod
    def get_audio_stream_url(cls, video_id: str) -> Dict:
        thread_name = threading.current_thread().name
        youtube_url = f"https://www.youtube.com/watch?v={video_id}"
        print(f"[{thread_name}] Audio extract for {video_id}")

        base_opts = {
            'quiet': True,
            'no_warnings': True,
            'extractor_retries': 2,
            'fragment_retries': 2,
            'socket_timeout': 15,
            'http_headers': cls.get_common_headers(),
            'nocheckcertificate': True,
            'no_color': True,
            'js_runtimes': {
                'deno': {'path': _DENO_PATH},
                'node': {},
            },
            **cls._get_cookie_opts(),
        }

        format_strategies = [
            {
                'label': 'bestaudio (raw)',
                'opts': {**base_opts, 'format': 'bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio'}
            },
            {
                'label': 'bestaudio → mp3',
                'opts': {
                    **base_opts,
                    'format': 'bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio',
                    'postprocessors': [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '320'}],
                }
            },
        ]

        last_error = None
        for strategy in format_strategies:
            try:
                with yt_dlp.YoutubeDL(strategy['opts']) as ydl:
                    info = ydl.extract_info(youtube_url, download=False)
                    if info and info.get('url'):
                        quality_info = f"{info['abr']}kbps MP3" if info.get('abr') else "320kbps MP3"
                        return {
                            'stream_url':    info['url'],
                            'title':         info.get('title', 'Unknown Title'),
                            'artist':        info.get('artist') or '',
                            'song_name':     info.get('track') or '',
                            'uploader':      info.get('uploader') or info.get('channel') or '',
                            'duration':      info.get('duration', 0),
                            'thumbnail_url': f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                            'format':        'mp3',
                            'quality':       quality_info,
                            'headers':       info.get('http_headers') or cls.get_common_headers(),
                        }
            except Exception as e:
                last_error = str(e)
                if any(k in last_error.lower() for k in ('sign in', 'bot', 'private', 'unavailable', 'copyright')):
                    break

        error_msg = last_error or "No audio stream could be extracted"
        if 'bot' in error_msg.lower() or 'sign in' in error_msg.lower():
            raise HTTPException(status_code=503, detail="YouTube is temporarily blocking requests.")
        elif 'private' in error_msg.lower():
            raise HTTPException(status_code=403, detail="This video is private")
        elif 'unavailable' in error_msg.lower():
            raise HTTPException(status_code=404, detail="This video is not available")
        elif 'copyright' in error_msg.lower():
            raise HTTPException(status_code=451, detail="Not available due to copyright restrictions")
        else:
            raise HTTPException(status_code=500, detail=f"Failed to get audio stream: {error_msg}")

    # Extract high-quality video (and audio) stream URLs for a given YouTube video ID
    @classmethod
    def get_video_stream_url(cls, video_id: str) -> Dict:
        try:
            thread_name = threading.current_thread().name
            youtube_url = f"https://www.youtube.com/watch?v={video_id}"
            print(f"[{thread_name}] Video extract for {video_id}")

            opts = {
                'format': (
                    'bestvideo[height>=2160][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[height>=1440][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[height>=1080][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[height>=720][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo+bestaudio[ext=m4a]/'
                    'bestvideo+bestaudio/'
                    'best[ext=mp4][height>=1080]/'
                    'best[ext=mp4][height>=720]/'
                    'best[ext=mp4]/'
                    'best/'
                ),
                'quiet': True,
                'no_warnings': True,
                'extractor_retries': 2,
                'fragment_retries': 2,
                'merge_output_format': 'mp4',
                'socket_timeout': 20,
                'http_headers': cls.get_common_headers(),
                'nocheckcertificate': True,
                'no_color': True,
                'js_runtimes': {
                    'deno': {'path': _DENO_PATH},
                    'node': {},
                },
                **cls._get_cookie_opts(),
            }

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(youtube_url, download=False)
                if info:
                    if 'requested_formats' in info and info['requested_formats']:
                        video_url = audio_url = None
                        quality = "Unknown"
                        video_format = audio_format = None
                        for fmt in info['requested_formats']:
                            if fmt.get('vcodec') != 'none' and fmt.get('acodec') == 'none':
                                video_url = fmt.get('url')
                                video_format = fmt
                                quality = f"{fmt['height']}p" if fmt.get('height') else fmt.get('format_note', 'Unknown')
                            elif fmt.get('acodec') != 'none' and fmt.get('vcodec') == 'none':
                                audio_url = fmt.get('url')
                                audio_format = fmt
                        if video_url and audio_url:
                            fps = (video_format or {}).get('fps') or 30
                            vbr = (video_format or {}).get('vbr') or 0
                            quality_detail = quality + (f"{fps}fps" if fps > 30 else "") + (f" ({vbr}kbps)" if vbr > 0 else "")
                            return {
                                'video_url': video_url, 'audio_url': audio_url,
                                'title': info.get('title', 'Unknown Title'),
                                'duration': info.get('duration', 0),
                                'thumbnail_url': f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                                'quality': quality_detail, 'stream_type': 'separate'
                            }
                    if info.get('url') and info.get('vcodec') != 'none' and info.get('acodec') != 'none':
                        quality = f"{info['height']}p" if info.get('height') else info.get('format_note', 'Unknown')
                        return {
                            'video_url': info['url'],
                            'title': info.get('title', 'Unknown Title'),
                            'duration': info.get('duration', 0),
                            'thumbnail_url': f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                            'quality': quality, 'stream_type': 'combined'
                        }

            raise Exception("No suitable video stream found")

        except Exception as e:
            error_msg = str(e)
            if 'bot' in error_msg.lower() or 'sign in' in error_msg.lower():
                raise HTTPException(status_code=503, detail="YouTube is temporarily blocking requests.")
            elif 'private' in error_msg.lower():
                raise HTTPException(status_code=403, detail="This video is private")
            elif 'unavailable' in error_msg.lower():
                raise HTTPException(status_code=404, detail="This video is not available")
            else:
                raise HTTPException(status_code=500, detail=f"Failed to get video stream: {error_msg}")

    @staticmethod
    def _get_reconnect_flags() -> list:
        """
        Safe ffmpeg HTTP reconnect flags that work on all standard builds.
        """
        return [
            '-reconnect',           '1',
            '-reconnect_streamed',  '1',
            '-reconnect_delay_max', '3',
        ]

    # Merge video ( No sound ) with the audio using FFMPEG
    @staticmethod
    def merge_video_audio_ffmpeg_stream(video_url: str, audio_url: str) -> subprocess.Popen:
        """
        Returns an ffmpeg Popen whose stdout is a streaming fragmented MP4.
        """
        reconnect_flags = SearchHelper._get_reconnect_flags()

        cmd = [
            'ffmpeg', '-y', '-loglevel', 'error',
            *reconnect_flags, '-i', video_url,
            *reconnect_flags, '-i', audio_url,
            '-c:v', 'copy',
            '-c:a', 'copy',
            '-threads', '0',
            '-avoid_negative_ts',     'make_zero',
            '-fflags',                '+genpts+discardcorrupt',
            '-max_muxing_queue_size', '2048',
            '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
            '-f', 'mp4',
            'pipe:1',
        ]

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        print(f"[FFmpeg-STREAM] pid={proc.pid} started")
        return proc

    @classmethod
    def merge_video_audio_ffmpeg_to_path(cls, video_url: str, audio_url: str, output_path: str) -> None:
        """
        Download and merge video and audio streams to a specific file using ffmpeg.
        """
        reconnect_flags = cls._get_reconnect_flags()
        cmd = [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-probesize',       '10M',
            '-analyzeduration', '2000000',
            *reconnect_flags, '-thread_queue_size', '1024', '-i', video_url,
            *reconnect_flags, '-thread_queue_size', '1024', '-i', audio_url,
            '-c:v', 'copy', '-c:a', 'copy',
            '-threads', '0',
            '-avoid_negative_ts',     'make_zero',
            '-fflags',                '+genpts+discardcorrupt',
            '-max_muxing_queue_size', '2048',
            '-movflags', '+faststart',
            output_path,
        ]

        print(f"[FFmpeg-DISK] Merging → {output_path}")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)

        if result.returncode != 0:
            raise RuntimeError(
                f"ffmpeg failed (code {result.returncode}): {result.stderr.strip()}"
            )
        print(f"[FFmpeg-DISK] Done → {output_path} ({os.path.getsize(output_path):,} bytes)")

    @classmethod
    def merge_video_audio_ffmpeg(cls, video_url: str, audio_url: str, output_dir: str) -> str:
        """Merge to a UUID-named file in output_dir. Returns the output path."""
        os.makedirs(output_dir, exist_ok=True)
        out_path = os.path.join(output_dir, f"{uuid.uuid4().hex}.mp4")
        cls.merge_video_audio_ffmpeg_to_path(video_url, audio_url, out_path)
        return out_path

    @classmethod
    def get_mobile_video_stream_url(cls, video_id: str, merged_dir: Optional[str] = None) -> Dict:
        """
        Extract separate video + audio stream URLs for mobile clients.
        """
        try:
            thread_name = threading.current_thread().name
            youtube_url = f"https://www.youtube.com/watch?v={video_id}"
            print(f"[{thread_name}] Mobile extract for {video_id}")

            opts = {
                'format': (
                    'bestvideo[height>=2160][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[height>=1440][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[height>=1080][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[height>=720][ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo[ext=mp4]+bestaudio[ext=m4a]/'
                    'bestvideo+bestaudio[ext=m4a]/'
                    'bestvideo+bestaudio'
                ),
                'quiet': True,
                'no_warnings': True,
                'extractor_retries': 2,
                'fragment_retries': 2,
                'socket_timeout': 20,
                'http_headers': cls.get_common_headers(),
                'nocheckcertificate': True,
                'no_color': True,
                'js_runtimes': {
                    'deno': {'path': _DENO_PATH},
                    'node': {},
                },
                **cls._get_cookie_opts(),
            }

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(youtube_url, download=False)

                if not info:
                    raise Exception("No info returned from yt-dlp")

                video_url = audio_url = None
                quality = "Unknown"
                video_format = audio_format = None

                if 'requested_formats' in info and info['requested_formats']:
                    for fmt in info['requested_formats']:
                        if fmt.get('vcodec') != 'none' and fmt.get('acodec') == 'none':
                            video_url = fmt.get('url')
                            video_format = fmt
                            quality = f"{fmt['height']}p" if fmt.get('height') else fmt.get('format_note', 'Unknown')
                        elif fmt.get('acodec') != 'none' and fmt.get('vcodec') == 'none':
                            audio_url = fmt.get('url')
                            audio_format = fmt

                if not video_url or not audio_url:
                    raise Exception(
                        f"Could not extract separate streams — "
                        f"video={'found' if video_url else 'MISSING'}, "
                        f"audio={'found' if audio_url else 'MISSING'}"
                    )

                fps         = (video_format or {}).get('fps') or 30
                vbr         = (video_format or {}).get('vbr') or 0
                tbr         = (video_format or {}).get('tbr') or 0
                abr         = (audio_format or {}).get('abr') or 0
                quality_kbps = vbr if vbr > 0 else tbr
                quality_detail = (
                    quality
                    + (f"{int(fps)}fps" if fps > 30 else "")
                    + (f" ({quality_kbps:.3f}kbps)" if quality_kbps > 0 else "")
                )

                print(f"[{thread_name}] Streams — Video: {quality_detail}, Audio: {abr}kbps")

                return {
                    'video_url':     video_url,
                    'audio_url':     audio_url,
                    'title':         info.get('title', 'Unknown Title'),
                    'duration':      info.get('duration', 0),
                    'thumbnail_url': f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                    'quality':       quality_detail,
                    'stream_type':   'separate',
                }

        except Exception as e:
            error_msg = str(e)
            print(f"[MOBILE] Error: {error_msg}")
            if 'bot' in error_msg.lower() or 'sign in' in error_msg.lower():
                raise HTTPException(status_code=503, detail="YouTube is temporarily blocking requests.")
            elif 'private' in error_msg.lower():
                raise HTTPException(status_code=403, detail="This video is private")
            elif 'unavailable' in error_msg.lower():
                raise HTTPException(status_code=404, detail="This video is not available")
            elif 'copyright' in error_msg.lower():
                raise HTTPException(status_code=451, detail="Not available due to copyright restrictions")
            else:
                raise HTTPException(status_code=500, detail=f"Failed to get mobile video stream: {error_msg}")

    # Fast merging the audio and video and download it into a video before putting it into a proxy server       
    @classmethod
    def merge_video_audio_ytdlp_to_path(cls, video_id: str, output_path: str) -> None:
        import re

        # Strip .mp4 from output_path for outtmpl since yt-dlp adds the ext.
        outtmpl = re.sub(r'\.mp4$', '', output_path)

        opts = {
            'format': (
                'bestvideo[height>=1080][ext=mp4]+bestaudio[ext=m4a]/'
                'bestvideo[height>=720][ext=mp4]+bestaudio[ext=m4a]/'
                'bestvideo[ext=mp4]+bestaudio[ext=m4a]/'
                'bestvideo+bestaudio'
            ),
            'merge_output_format': 'mp4',
            'outtmpl': outtmpl + '.%(ext)s',
            'concurrent_fragment_downloads': 512,
            'retries': 5,
            'fragment_retries': 5,
            'noplaylist': True,
            'quiet': True,
            'no_warnings': True,
            'nocheckcertificate': True,
            'socket_timeout': 20,
            'http_headers': cls.get_common_headers(),
            'js_runtimes': {
                'deno': {'path': _DENO_PATH},
                'node': {},
            },
            'postprocessor_args': {
                'ffmpeg': ['-movflags', '+faststart']
            },
            **cls._get_cookie_opts(),
        }

        youtube_url = f"https://www.youtube.com/watch?v={video_id}"
        print(f"[YT-DLP-MERGE] Fast download → {output_path}")

        with yt_dlp.YoutubeDL(opts) as ydl:
            ret = ydl.download([youtube_url])

        if ret != 0:
            raise RuntimeError(f"yt-dlp download failed with return code {ret}")

        if not os.path.exists(output_path):
            candidate = outtmpl + '.mp4'
            if os.path.exists(candidate) and candidate != output_path:
                os.rename(candidate, output_path)
            else:
                raise RuntimeError(f"Expected output not found: {output_path}")

        print(f"[YT-DLP-MERGE] ✓ Done → {output_path} ({os.path.getsize(output_path):,} bytes)")

    @classmethod
    def perform_search_first_result(cls, query: str) -> Optional[str]:
        try:
            opts = {
                'quiet': True,
                'no_warnings': True,
                'extract_flat': 'in_playlist',
                'skip_download': True,
                'ignoreerrors': True,
                'geo_bypass': True,
                'noplaylist': True,
                'socket_timeout': 6,
                'retries': 1,
                'http_headers': cls.get_common_headers(),
                'nocheckcertificate': True,
                'no_color': True,
                'js_runtimes': {
                    'deno': {'path': _DENO_PATH},
                    'node': {},
                },
                'extractor_args': {
                    'youtube': {'skip': ['hls', 'dash', 'translated_subs']}
                },
                **cls._get_cookie_opts(),
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                results = ydl.extract_info(f"ytsearch3:{query}", download=False)
            if not results or 'entries' not in results:
                return None
            for entry in results.get('entries', []):
                if entry and cls.is_valid_video(entry):
                    return entry.get('id')
            return None
        except Exception as e:
            print(f"[FAST-SEARCH] '{query}' failed: {e}")
            return None