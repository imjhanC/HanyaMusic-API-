from fastapi import FastAPI, HTTPException, Query, BackgroundTasks, Request, File, UploadFile, Form, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import uvicorn
from typing import List, Dict, Optional, Tuple, AsyncGenerator
import asyncio
import concurrent.futures
from pydantic import BaseModel
import hashlib
from datetime import datetime
import gc
import subprocess
from datetime import datetime, time
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import create_engine, text
import os
import importlib.util
from dotenv import load_dotenv
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Credentials", ".env")
load_dotenv(dotenv_path=_env_path if os.path.exists(_env_path) else None)
import base64

REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
POOL_WORKERS = int(os.getenv("POOL_WORKERS", "4"))
YTDLP_AUTO_UPDATE = os.getenv("YTDLP_AUTO_UPDATE", "0") == "1"
MERGE_LOCK_TTL = 300

# Import from SQLAuth
from SQLAuth import router as auth_router, get_current_user, get_optional_user
from SQLPlaylist import router as playlists_router

# Classes 
from AdvancedCache import AdvancedCache
from RedisCache import RedisCache
from RequestDeduplicator import RequestDeduplicator
from SearchHelper import SearchHelper
from LastFM import LastFMClient
from ITunesAPI import ITunes
from SQLconn import get_db, engine, SessionLocal
from sqlalchemy.orm import Session
from passlib.context import CryptContext
import bcrypt as bcrypt_lib
from jose import JWTError, jwt
from datetime import timedelta

# Shared across replicas when Redis is up. Keyed by the caller nginx recorded,
# so the whole cluster does not share one bucket under nginx's container IP.
RATE_LIMIT = os.getenv("RATE_LIMIT", "300/minute")

def _client_ip(request: Request) -> str:
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)

def _make_limiter() -> Limiter:
    try:
        import redis as redis_lib
        client = redis_lib.Redis(host=REDIS_HOST, port=REDIS_PORT, socket_connect_timeout=1)
        client.ping()
        return Limiter(
            key_func=_client_ip,
            default_limits=[RATE_LIMIT],
            storage_uri=f"redis://{REDIS_HOST}:{REDIS_PORT}",
        )
    except Exception:
        return Limiter(key_func=_client_ip, default_limits=[RATE_LIMIT])

limiter = _make_limiter()
app = FastAPI(title="HanyaMusic Music Streaming API", version="3.0.0")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(SlowAPIMiddleware)
# Bearer-token API: credentials are not cookies, so * origins is safe without allow_credentials.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include auth router
app.include_router(auth_router)
# Include playlists router
app.include_router(playlists_router)
from RadioQueue import router as queue_router
app.include_router(queue_router)
from Listening import blocks_router, likes_router, plays_router, recommendations_router, searches_router
app.include_router(plays_router)
app.include_router(recommendations_router)
app.include_router(likes_router)
app.include_router(blocks_router)
app.include_router(searches_router)

_lyrics_path = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "Lyric",
    "Lyric Searcher",
    "lyricSearcherEndpoints.py",
)
_lyrics_spec = importlib.util.spec_from_file_location("lyricSearcherEndpoints", _lyrics_path)
_lyrics_module = importlib.util.module_from_spec(_lyrics_spec)
_lyrics_spec.loader.exec_module(_lyrics_module)
app.include_router(_lyrics_module.router)

_rag_path = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "Songs RAG Service",
    "songRag.py",
)
_rag_spec = importlib.util.spec_from_file_location("songRag", _rag_path)
_rag_module = importlib.util.module_from_spec(_rag_spec)
_rag_spec.loader.exec_module(_rag_module)
song_rag = _rag_module.SongRag()

_genre_path = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "Songs RAG Service",
    "genreSearcher.py",
)
_genre_spec = importlib.util.spec_from_file_location("genreSearcher", _genre_path)
_genre_module = importlib.util.module_from_spec(_genre_spec)
_genre_spec.loader.exec_module(_genre_module)
app.include_router(_genre_module.router)

# Pydantic Models for music endpoints
class AudioLyricLine(BaseModel):
    start_ms: int
    end_ms: Optional[int] = None
    text: str

class SongFeatures(BaseModel):
    energy: Optional[float] = None
    danceability: Optional[float] = None
    valence: Optional[float] = None
    tempo: Optional[float] = None
    acousticness: Optional[float] = None
    instrumentalness: Optional[float] = None
    speechiness: Optional[float] = None
    liveness: Optional[float] = None
    loudness: Optional[float] = None

class SearchResult(BaseModel):
    title: str
    thumbnail_url: str
    videoId: str
    uploader: str
    artist: Optional[str] = None
    duration: str
    view_count: str
    url: str
    song_name: Optional[str] = None
    time_synced: Optional[bool] = None
    lyrics: Optional[str] = None
    lyric_lines: Optional[List[AudioLyricLine]] = None
    genres: Optional[List[str]] = None
    description: Optional[str] = None
    album: Optional[str] = None
    features: Optional[SongFeatures] = None

class StreamResponse(BaseModel):
    stream_url: str
    title: str
    duration: int
    thumbnail_url: str
    format: str
    quality: str
    artist: Optional[str] = None
    song_name: Optional[str] = None
    time_synced: Optional[bool] = None
    lyrics: Optional[str] = None
    lyric_lines: Optional[List[AudioLyricLine]] = None
    genres: Optional[List[str]] = None
    description: Optional[str] = None
    album: Optional[str] = None
    features: Optional[SongFeatures] = None
    cached: Optional[bool] = False
    play_id: Optional[int] = None

class VideoStreamResponse(BaseModel):
    video_url: str
    audio_url: Optional[str] = None
    title: str
    duration: int
    thumbnail_url: str
    quality: str
    stream_type: str
    music_video: bool = True
    cached: Optional[bool] = False

class VideoStreamMobileResponse(BaseModel):
    stream_url: str
    video_url: str
    audio_url: str
    title: str
    duration: int
    thumbnail_url: str
    quality: str
    stream_type: str
    music_video: bool = True
    cached: Optional[bool] = False

# ─── Caches & Infrastructure ─────────────────────────────────────────────────

search_cache       = RedisCache(host=REDIS_HOST, port=REDIS_PORT, prefix="hanya:search:")
audio_cache        = RedisCache(host=REDIS_HOST, port=REDIS_PORT, prefix="hanya:audio:")
video_cache        = RedisCache(host=REDIS_HOST, port=REDIS_PORT, prefix="hanya:video:")
video_mobile_cache = RedisCache(host=REDIS_HOST, port=REDIS_PORT, prefix="hanya:video_mobile:")
merge_locks        = RedisCache(host=REDIS_HOST, port=REDIS_PORT, prefix="hanya:lock:")

request_deduplicator = RequestDeduplicator()
lastfm_client        = LastFMClient()
itunes_client        = ITunes()

def create_cache_key(func_name: str, *args, **kwargs) -> str:
    key_data = f"{func_name}:{str(args)}:{str(sorted(kwargs.items()))}"
    return hashlib.md5(key_data.encode()).hexdigest()

search_executor = concurrent.futures.ThreadPoolExecutor(max_workers=POOL_WORKERS, thread_name_prefix="Search")
audio_executor  = concurrent.futures.ThreadPoolExecutor(max_workers=POOL_WORKERS, thread_name_prefix="Audio")
video_executor  = concurrent.futures.ThreadPoolExecutor(max_workers=POOL_WORKERS, thread_name_prefix="Video")

# ─── Merged-video dir ────────────────────────────────────────────────────────
_MERGED_DIR = os.getenv(
    "MERGED_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "Server Temp Storage", "merged_videos"),
)
os.makedirs(_MERGED_DIR, exist_ok=True)
app.mount("/merged", StaticFiles(directory=_MERGED_DIR), name="merged_videos")

# ─── In-progress merge deduplication (local Event + Redis lock across replicas)
_merge_in_progress: Dict[str, asyncio.Event] = {}
_merge_lock = asyncio.Lock()


def _merged_file_ready(path: str) -> bool:
    return os.path.exists(path) and os.path.getsize(path) > 1_000_000


async def _wait_for_merged_file(merged_path: str, timeout: float = MERGE_LOCK_TTL) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if _merged_file_ready(merged_path):
            return True
        await asyncio.sleep(0.4)
    return False


async def _claim_merge(video_id: str):
    """Return ('owner', event) | ('wait_local', event) | ('wait_remote', None)."""
    async with _merge_lock:
        if video_id in _merge_in_progress:
            return "wait_local", _merge_in_progress[video_id]
        acquired = merge_locks.try_acquire_lock(f"merge:{video_id}", MERGE_LOCK_TTL)
        if acquired is False:
            return "wait_remote", None
        event = asyncio.Event()
        _merge_in_progress[video_id] = event
        return "owner", event


async def _finish_merge(video_id: str, event: Optional[asyncio.Event]) -> None:
    if event is not None:
        event.set()
    async with _merge_lock:
        _merge_in_progress.pop(video_id, None)
    merge_locks.release_lock(f"merge:{video_id}")

# ─── Background tasks ────────────────────────────────────────────────────────

async def run_yt_dlp_update():
    print("[YT-DLP] Running yt-dlp update...")
    try:
        result = subprocess.run(
            ["python", "-m", "pip", "install", "-U", "https://github.com/yt-dlp/yt-dlp/archive/master.zip"],
            check=True, capture_output=True, text=True
        )
        print("[YT-DLP] Update completed successfully.")
        if result.stdout:
            print(f"[YT-DLP] Output: {result.stdout}")
        return True
    except subprocess.CalledProcessError as e:
        print(f"[YT-DLP] Update failed: {e}")
        if e.stderr:
            print(f"[YT-DLP] Error: {e.stderr}")
        return False

async def update_yt_dlp_daily():
    await asyncio.sleep(2)
    print("[STARTUP] Running initial yt-dlp update in background...")
    await run_yt_dlp_update()
    while True:
        now = datetime.now()
        target = datetime.combine(now.date(), time(0, 0))
        if now >= target:
            target = target + timedelta(days=1)
        wait_seconds = (target - now).total_seconds()
        print(f"[CRON] Next yt-dlp update in {wait_seconds/3600:.2f} hours")
        await asyncio.sleep(wait_seconds)
        await run_yt_dlp_update()

async def periodic_cache_cleanup():
    while True:
        await asyncio.sleep(300)
        try:
            print("[CACHE] Redis handles expiration automatically")
            gc.collect()
            print("[GC] Garbage collection completed")
        except Exception as e:
            print(f"[CACHE] Cleanup error: {e}")

async def periodic_merged_cleanup():
    """Delete merged MP4 files older than 2 hours to save disk space."""
    import time as _time
    while True:
        await asyncio.sleep(3600)
        try:
            now = _time.time()
            removed = 0
            for fname in os.listdir(_MERGED_DIR):
                fpath = os.path.join(_MERGED_DIR, fname)
                if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > 7200:
                    os.remove(fpath)
                    removed += 1
            if removed:
                print(f"[MERGE-CLEANUP] Removed {removed} old merged MP4 file(s)")
        except Exception as e:
            print(f"[MERGE-CLEANUP] Error: {e}")

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(periodic_cache_cleanup())
    asyncio.create_task(periodic_merged_cleanup())
    if YTDLP_AUTO_UPDATE:
        asyncio.create_task(update_yt_dlp_daily())
    print("🚀 HanyaMusic API started — eager pre-merge enabled for fast first-play!")

@app.on_event("shutdown")
async def shutdown_event():
    print("Shutting down thread pools...")
    for executor in (search_executor, audio_executor, video_executor):
        executor.shutdown(wait=True)
    print("All thread pools shut down successfully")

# ─── Cached helpers ───────────────────────────────────────────────────────────

async def cached_search(query: str, limit: Optional[int] = None) -> Tuple[List[SearchResult], bool]:
    cache_key = create_cache_key("search", query, limit)
    cached_result = search_cache.get(cache_key)
    if cached_result:
        print(f"[SEARCH] Cache HIT for query: {query}")
        return cached_result, True

    print(f"[SEARCH] Cache MISS for query: {query}")

    async def execute_search():
        executor = search_executor
        loop = asyncio.get_event_loop()
        results = await loop.run_in_executor(executor, SearchHelper.perform_search, query.strip(), limit)
        if results:
            search_cache.set(cache_key, results, ttl_minutes=15)
        return results

    results = await request_deduplicator.get_or_execute(cache_key, execute_search)
    return results, False


async def cached_audio_stream(video_id: str) -> Tuple[Dict, bool]:
    cache_key = create_cache_key("audio_mp3", video_id)
    cached_result = audio_cache.get(cache_key)
    if cached_result:
        print(f"[AUDIO] Cache HIT for video_id: {video_id} (MP3)")
        cached_result['cached'] = True
        return cached_result, True

    print(f"[AUDIO] Cache MISS for video_id: {video_id} (MP3)")

    async def execute_audio_stream():
        executor = audio_executor
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(executor, SearchHelper.get_audio_stream_url, video_id)
        result['headers'] = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://www.youtube.com/',
            'Origin': 'https://www.youtube.com',
            'Accept': '*/*',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'identity',
            'DNT': '1',
        }
        audio_cache.set(cache_key, result, ttl_minutes=60)
        return result

    result = await request_deduplicator.get_or_execute(cache_key, execute_audio_stream)
    result['cached'] = False
    return result, False


async def cached_video_stream(video_id: str) -> Tuple[VideoStreamResponse, bool]:
    cache_key = create_cache_key("video", video_id)
    cached_result = video_cache.get(cache_key)
    if cached_result:
        print(f"[VIDEO] Cache HIT for video_id: {video_id}")
        cached_result['cached'] = True
        return cached_result, True

    print(f"[VIDEO] Cache MISS for video_id: {video_id}")

    async def execute_video_stream():
        executor = video_executor
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(executor, SearchHelper.get_video_stream_url, video_id)
        video_cache.set(cache_key, result, ttl_minutes=45)
        return result

    result = await request_deduplicator.get_or_execute(cache_key, execute_video_stream)
    result['cached'] = False
    return result, False


async def cached_video_mobile_stream(
    video_id: str,
    base_url: str = ""
) -> Tuple[VideoStreamMobileResponse, bool]:
    """
    Cache stores only the raw video_url + audio_url from yt-dlp.
    Actual merging is handled by /video/proxy/{video_id}.
    """
    cache_key = create_cache_key("video_mobile_v3", video_id)

    cached_result = video_mobile_cache.get(cache_key)
    if cached_result:
        print(f"[VIDEO-MOBILE] Cache HIT for video_id: {video_id}")
        cached_result['cached'] = True
        return cached_result, True

    print(f"[VIDEO-MOBILE] Cache MISS for video_id: {video_id}")

    async def execute_video_mobile_stream():
        executor = video_executor
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            executor,
            SearchHelper.get_mobile_video_stream_url,
            video_id,
        )
        result['stream_url'] = f"{base_url}/video/proxy/{video_id}"
        video_mobile_cache.set(cache_key, result, ttl_minutes=45)
        return result

    result = await request_deduplicator.get_or_execute(cache_key, execute_video_mobile_stream)
    result['cached'] = False
    return result, False


# ─── Eager pre-merge helper ───────────────────────────────────────────────────

async def trigger_pre_merge(video_id: str, video_url: str = "", audio_url: str = "") -> None:
    merged_path = os.path.join(_MERGED_DIR, f"{video_id}.mp4")

    if _merged_file_ready(merged_path):
        print(f"[PRE-MERGE] Already exists for {video_id}, skipping")
        return

    role, merge_event = await _claim_merge(video_id)
    if role != "owner":
        print(f"[PRE-MERGE] Merge already in progress for {video_id} ({role}), skipping")
        return

    print(f"[PRE-MERGE] Starting fast yt-dlp merge for {video_id}")
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(
            video_executor,
            lambda: SearchHelper.merge_video_audio_ytdlp_to_path(video_id, merged_path)
        )
        print(f"[PRE-MERGE] ✓ Done for {video_id} ({os.path.getsize(merged_path):,} bytes)")
    except Exception as e:
        print(f"[PRE-MERGE] ✗ Failed for {video_id}: {e}")
        if video_url and audio_url:
            try:
                print(f"[PRE-MERGE] Falling back to ffmpeg for {video_id}")
                await loop.run_in_executor(
                    video_executor,
                    lambda: SearchHelper.merge_video_audio_ffmpeg_to_path(
                        video_url, audio_url, merged_path
                    )
                )
                print(f"[PRE-MERGE] ✓ Fallback succeeded for {video_id}")
            except Exception as e2:
                print(f"[PRE-MERGE] ✗ Fallback also failed for {video_id}: {e2}")
                try:
                    if os.path.exists(merged_path):
                        os.remove(merged_path)
                except Exception:
                    pass
        else:
            try:
                if os.path.exists(merged_path):
                    os.remove(merged_path)
            except Exception:
                pass
    finally:
        await _finish_merge(video_id, merge_event)


# ─── Fast fragmented-MP4 streaming endpoint (non-seekable, legacy) ───────────

@app.get("/video/stream/{video_id}")
async def stream_mobile_video(video_id: str, request: Request):
    """
    Pipes a merged MP4 directly via ffmpeg stdout. Does NOT support seeking.
    Use /video/proxy/{video_id} for a fully seekable player.
    """
    cache_key = create_cache_key("video_mobile_v3", video_id)
    cached = video_mobile_cache.get(cache_key)

    if cached:
        video_url = cached['video_url']
        audio_url = cached['audio_url']
    else:
        executor = video_executor
        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(
            executor,
            SearchHelper.get_mobile_video_stream_url,
            video_id,
        )
        video_url = data['video_url']
        audio_url = data['audio_url']
        base_url  = str(request.base_url).rstrip('/')
        data['stream_url'] = f"{base_url}/video/proxy/{video_id}"
        video_mobile_cache.set(cache_key, data, ttl_minutes=45)

    proc = SearchHelper.merge_video_audio_ffmpeg_stream(video_url, audio_url)

    async def generate() -> AsyncGenerator[bytes, None]:
        loop = asyncio.get_event_loop()
        try:
            while True:
                chunk: bytes = await loop.run_in_executor(None, proc.stdout.read, 65536)
                if not chunk:
                    break
                yield chunk
        except asyncio.CancelledError:
            proc.kill()
            raise
        finally:
            try:
                proc.stdout.close()
                stderr_output = proc.stderr.read()
                if stderr_output:
                    print(f"[STREAM][ffmpeg] {stderr_output.decode(errors='replace').strip()}")
                proc.stderr.close()
            except Exception:
                pass
            proc.wait()

    return StreamingResponse(
        generate(),
        media_type="video/mp4",
        headers={
            "Content-Disposition": f"inline; filename={video_id}.mp4",
            "Cache-Control": "no-cache",
        },
    )


# ─── Seekable proxy — merges to disk, serves with full 206 range support ─────

@app.get("/video/proxy/{video_id}")
async def proxy_video(video_id: str, request: Request):
    import aiofiles

    # ── 1. Resolve stream URLs ────────────────────────────────────────────────
    cache_key = create_cache_key("video_mobile_v3", video_id)
    cached = video_mobile_cache.get(cache_key)

    if not cached:
        executor = video_executor
        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(
            executor, SearchHelper.get_mobile_video_stream_url, video_id
        )
        base_url = str(request.base_url).rstrip('/')
        data['stream_url'] = f"{base_url}/video/proxy/{video_id}"
        video_mobile_cache.set(cache_key, data, ttl_minutes=45)
        cached = data

    video_url   = cached['video_url']
    audio_url   = cached['audio_url']
    merged_path = os.path.join(_MERGED_DIR, f"{video_id}.mp4")

    # ── 2. Helper: serve file with full 206 range support ────────────────────
    async def serve_merged_file():
        file_size    = os.path.getsize(merged_path)
        range_header = request.headers.get("range")
        start, end   = 0, file_size - 1

        if range_header and range_header.startswith("bytes="):
            try:
                parts = range_header[6:].split("-")
                start = int(parts[0]) if parts[0] else 0
                end   = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
            except ValueError:
                pass

        end        = min(end, file_size - 1)
        chunk_size = end - start + 1

        async def file_generator():
            async with aiofiles.open(merged_path, "rb") as f:
                await f.seek(start)
                remaining = chunk_size
                while remaining > 0:
                    data = await f.read(min(65536, remaining))
                    if not data:
                        break
                    yield data
                    remaining -= len(data)

        return StreamingResponse(
            file_generator(),
            status_code=206 if range_header else 200,
            media_type="video/mp4",
            headers={
                "Content-Range":       f"bytes {start}-{end}/{file_size}",
                "Content-Length":      str(chunk_size),
                "Accept-Ranges":       "bytes",
                "Cache-Control":       "public, max-age=3600",
                "Content-Disposition": f"inline; filename={video_id}.mp4",
            },
        )

    # ── 3. Fast path: pre-merge already finished ──────────────────────────────
    if _merged_file_ready(merged_path):
        print(f"[PROXY] ✓ Pre-merged file ready for {video_id} (instant serve)")
        return await serve_merged_file()

    # ── 4. Slow path: merge not yet done ─────────────────────────────────────
    role, merge_event = await _claim_merge(video_id)

    if role == "wait_local":
        print(f"[PROXY] Pre-merge running for {video_id}, waiting on shared Event...")
        try:
            await asyncio.wait_for(merge_event.wait(), timeout=MERGE_LOCK_TTL)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Video merge timed out")
        if _merged_file_ready(merged_path):
            return await serve_merged_file()
        raise HTTPException(status_code=500, detail="Video merge failed. Please retry.")

    if role == "wait_remote":
        print(f"[PROXY] Merge running on another replica for {video_id}, waiting on disk...")
        if await _wait_for_merged_file(merged_path):
            return await serve_merged_file()
        raise HTTPException(status_code=504, detail="Video merge timed out")

    # ── 4b. We are the merger (no pre-merge was triggered) ───────────────────
    print(f"[PROXY] No pre-merge found for {video_id}, merging now (fast yt-dlp)...")
    merge_succeeded = False
    try:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            video_executor,
            lambda: SearchHelper.merge_video_audio_ytdlp_to_path(video_id, merged_path)
        )
        merge_succeeded = True
    except Exception as e:
        print(f"[PROXY] yt-dlp merge failed ({e}), falling back to ffmpeg...")
        try:
            await loop.run_in_executor(
                video_executor,
                lambda: SearchHelper.merge_video_audio_ffmpeg_to_path(
                    video_url, audio_url, merged_path
                )
            )
            merge_succeeded = True
        except Exception as e2:
            print(f"[PROXY] ✗ Both merge methods failed for {video_id}: {e2}")
    finally:
        await _finish_merge(video_id, merge_event)

    if merge_succeeded:
        return await serve_merged_file()

    # ── 4c. Merge failed — fall back to non-seekable pipe ────────────────────
    print(f"[PROXY] Falling back to pipe stream for {video_id} (no seeking)")
    proc = SearchHelper.merge_video_audio_ffmpeg_stream(video_url, audio_url)

    async def generate_fallback() -> AsyncGenerator[bytes, None]:
        loop = asyncio.get_event_loop()
        try:
            while True:
                chunk = await loop.run_in_executor(None, proc.stdout.read, 65536)
                if not chunk:
                    break
                yield chunk
        except asyncio.CancelledError:
            proc.kill()
            raise
        finally:
            try:
                proc.stdout.close()
                proc.stderr.read()
                proc.stderr.close()
            except Exception:
                pass
            proc.wait()

    return StreamingResponse(
        generate_fallback(),
        media_type="video/mp4",
        headers={
            "Content-Disposition": f"inline; filename={video_id}.mp4",
            "Cache-Control": "no-cache",
        },
    )


# ─── Music endpoints ──────────────────────────────────────────────────────────

@app.get("/")
async def root(request: Request):
    return {
        "message": "HanyaMusic — Seekable MP4 with eager pre-merge for instant first-play!",
        "performance": {
            "search_threads": POOL_WORKERS,
            "audio_stream_threads": POOL_WORKERS,
            "video_stream_threads": POOL_WORKERS,
            "total_threads": POOL_WORKERS * 3,
            "audio_format": "MP3 ONLY (320kbps preferred)",
            "video_mobile": "Seekable MP4 via disk merge + 206 range support",
            "pre_merge": "Disk merge starts immediately after search resolves video_id",
        }
    }


def _lookup_lyrics(title: str, artist: str):
    try:
        return _lyrics_module.searcher.get_lyrics(title, artist)
    except Exception as exc:
        print(f"[LYRICS] lookup failed for '{title}' / '{artist}': {exc}")
        return None


async def _attach_lyrics(payload: dict) -> dict:
    """Lyrics for the chosen studio track, using the performer parsed from the title."""
    title = payload.get("title") or ""
    artist = payload.get("artist") or payload.get("uploader") or ""
    payload["time_synced"] = False
    payload["lyrics"] = None
    payload["lyric_lines"] = []
    if not title or not artist:
        return payload
    loop = asyncio.get_running_loop()
    lyrics = await loop.run_in_executor(None, _lookup_lyrics, title, artist)
    if not lyrics:
        return payload
    payload["song_name"] = lyrics.get("song_name") or title
    payload["artist"] = lyrics.get("artist") or artist
    if "uploader" in payload:
        payload["uploader"] = payload["artist"]
    payload["time_synced"] = bool(lyrics.get("time_synced"))
    payload["lyrics"] = lyrics.get("lyrics") or ""
    payload["lyric_lines"] = lyrics.get("lines") or []
    return payload


def _duration_seconds(value) -> Optional[int]:
    if isinstance(value, (int, float)):
        return int(value)
    text_value = str(value or "")
    parts = text_value.split(":")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    return None


def _stored_song_metadata(items: list) -> None:
    db = SessionLocal()
    try:
        song_rag.ensure_schema(db)
        song_rag.apply_stored(db, items)
    except Exception as exc:
        print(f"[SONG RAG] Stored metadata lookup failed: {exc}")
    finally:
        db.close()


def _store_song_metadata(payload: dict) -> dict:
    title = payload.get("song_name") or payload.get("title") or ""
    artist = payload.get("artist") or payload.get("uploader") or ""
    if not title or not artist:
        return {}
    db = SessionLocal()
    try:
        view = song_rag.ensure_metadata(
            db,
            title=title,
            artist=artist,
            youtube_video_id=payload.get("videoId"),
            duration_seconds=_duration_seconds(payload.get("duration")),
            cover_url=payload.get("thumbnail_url"),
        )
        return song_rag.public_fields(view)
    except Exception as exc:
        db.rollback()
        print(f"[SONG RAG] Metadata lookup failed for '{title}' / '{artist}': {exc}")
        return {}
    finally:
        db.close()


async def _attach_metadata(payload: dict) -> dict:
    if payload.get("genres") and payload.get("features"):
        return payload
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _apply_saved_metadata, payload)
    return payload


_metadata_executor = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="song-info")


def _remember_search(current_user, query: str) -> None:
    """Save a signed-in search without holding the result list."""
    if current_user is None:
        return
    from Listening import record_search
    asyncio.get_running_loop().run_in_executor(
        None, record_search, int(current_user.id), query.strip()
    )


def _release_search_task(task: asyncio.Task) -> None:
    """Stop waiting on a search that the response will not use."""
    def _consume(finished: asyncio.Task) -> None:
        if finished.cancelled():
            return
        finished.exception()

    if task.done():
        _consume(task)
        return
    task.cancel()
    task.add_done_callback(_consume)


def _apply_saved_metadata(item: dict) -> None:
    fields = _store_song_metadata(item)
    if not fields:
        return
    for key in ("genres", "description", "album", "features"):
        value = fields.get(key)
        if value:
            item[key] = value


def _ensure_song_genre(item: dict) -> None:
    """Genre only. Audio features stay off this path so search is not waiting on them."""
    title = item.get("title") or ""
    artist = item.get("artist") or item.get("uploader") or ""
    if not title or not artist:
        return
    db = SessionLocal()
    try:
        genres = song_rag.ensure_genre(
            db,
            title,
            artist,
            youtube_video_id=item.get("videoId"),
            duration_seconds=_duration_seconds(item.get("duration")),
            cover_url=item.get("thumbnail_url"),
            preset=item.get("genres"),
        )
        if genres:
            item["genres"] = genres
    except Exception as exc:
        db.rollback()
        print(f"[SONG RAG] Genre lookup failed for '{title}' / '{artist}': {exc}")
    finally:
        db.close()


def _fill_song_info(items: list, timeout: float = 12) -> None:
    """Look up genre and audio features. Callers decide how long the response waits."""
    missing = [
        item for item in items
        if item.get("videoId") and (not item.get("genres") or not item.get("features"))
    ]
    if not missing:
        return
    futures = [_metadata_executor.submit(_apply_saved_metadata, item) for item in missing]
    concurrent.futures.wait(futures, timeout=timeout)


def _finish_quietly(future) -> None:
    if future.cancelled():
        return
    try:
        exc = future.exception()
    except asyncio.CancelledError:
        return
    if exc:
        print(f"[SONG RAG] Genre task failed: {exc}")


_CATALOG_KEYS = ("genres", "description", "album", "features")


def _copy_catalog_fields(source: dict, dest: dict) -> None:
    for key in _CATALOG_KEYS:
        if source.get(key):
            dest[key] = source[key]


async def _enrich_result(item: dict, lyrics_task: Optional[asyncio.Task] = None, wait: float = 1.2) -> dict:
    """Keep a short budget for lyrics. Genre is attached on its own, without the feature lookup."""
    pending = set()
    if lyrics_task is not None:
        pending.add(lyrics_task)
    if pending:
        await asyncio.wait(pending, timeout=wait)
    if lyrics_task is not None and lyrics_task.done() and not lyrics_task.cancelled():
        try:
            lyrics = lyrics_task.result()
        except Exception as exc:
            print(f"[LYRICS] lookup failed: {exc}")
            lyrics = None
        if lyrics:
            for key in ("song_name", "artist", "time_synced", "lyrics", "lyric_lines"):
                if key == "artist" and item.get("artist"):
                    continue
                if lyrics.get(key) not in (None, "", []):
                    item[key] = lyrics[key]
            if lyrics.get("artist") and not item.get("artist"):
                item["uploader"] = lyrics["artist"]
    elif lyrics_task is not None and not lyrics_task.done():
        lyrics_task.add_done_callback(_finish_quietly)
    return item


@app.get("/search", response_model=List[SearchResult])
async def search_music(
    request: Request,
    query: str = Query(..., alias="q", description="Search query for music"),
    limit: Optional[int] = Query(None, description="Limit number of results"),
    current_user=Depends(get_optional_user),
):
    if not query or len(query.strip()) < 2:
        raise HTTPException(status_code=400, detail="Query must be at least 2 characters")
    try:
        strict_count = 10
        related_count = 20
        if limit is not None:
            if limit <= strict_count:
                strict_count = max(limit, 0)
                related_count = 0
            else:
                related_count = min(related_count, limit - strict_count)
        pool = max(strict_count + related_count + (10 if related_count else 0), 1)
        ready_key = create_cache_key(
            "search_ready", query.strip().casefold(), strict_count, related_count, "studio-all"
        )
        ready = search_cache.get(ready_key)
        if ready:
            print(f"[SEARCH] {len(ready)} results (ready)")
            _remember_search(current_user, query)
            return ready
        loop = asyncio.get_running_loop()
        raw_key = create_cache_key("search_direct", query.strip().casefold(), pool, "studio-all")
        raw_results = search_cache.get(raw_key) or []
        genre_future = None
        lyrics_task = None
        early_top = None
        artist_query = False
        studio_page = []
        if not raw_results:
            try:
                page, token = await loop.run_in_executor(
                    search_executor, SearchHelper.youtube_search_page, query.strip(), ""
                )
            except Exception as exc:
                print(f"[SEARCH] Direct lookup failed for '{query}': {exc}")
                page, token = [], ""
            raw_results = list(page or [])
            artist_query = SearchHelper.query_is_artist(query, raw_results)
            early = SearchHelper.audio_search_results(
                raw_results, query, artist_query=artist_query
            ) if raw_results else []
            studio_task = None
            if artist_query or len(early) < strict_count:
                studio_task = loop.run_in_executor(
                    search_executor,
                    SearchHelper.youtube_search_page,
                    f"{query.strip()} official audio",
                    "",
                )
            elif early:
                early_top = dict(early[0])
                lyrics_task = asyncio.create_task(_attach_lyrics(dict(early_top)))
                genre_future = loop.run_in_executor(None, _ensure_song_genre, early_top)
            if token and len(raw_results) < pool:
                try:
                    more, _next = await loop.run_in_executor(
                        search_executor, SearchHelper.youtube_search_page, query.strip(), token
                    )
                except Exception as exc:
                    print(f"[SEARCH] Next page failed for '{query}': {exc}")
                    more = []
                seen_ids = {item.get("videoId") for item in raw_results}
                for item in more or []:
                    video_id = item.get("videoId")
                    if video_id and video_id not in seen_ids:
                        seen_ids.add(video_id)
                        raw_results.append(item)
            if len(raw_results) < 8:
                extra, _cached = await cached_search(query, pool)
                seen_ids = {item.get("videoId") for item in raw_results}
                for item in extra or []:
                    video_id = item.get("videoId")
                    if video_id and video_id not in seen_ids:
                        seen_ids.add(video_id)
                        raw_results.append(item)
            if studio_task is not None:
                try:
                    studio_page, _studio_token = await studio_task
                except Exception as exc:
                    print(f"[SEARCH] Artist audio lookup failed for '{query}': {exc}")
                    studio_page = []
            if raw_results:
                search_cache.set(raw_key, raw_results[:pool], ttl_minutes=15)
        else:
            artist_query = SearchHelper.query_is_artist(query, raw_results)
            direct_ranked = SearchHelper.audio_search_results(
                raw_results, query, artist_query=artist_query
            )
            if artist_query or len(direct_ranked) < strict_count:
                try:
                    studio_page, _studio_token = await loop.run_in_executor(
                        search_executor,
                        SearchHelper.youtube_search_page,
                        f"{query.strip()} official audio",
                        "",
                    )
                except Exception as exc:
                    print(f"[SEARCH] Artist audio lookup failed for '{query}': {exc}")
                    studio_page = []
        audio_results = SearchHelper.audio_search_results(
            raw_results, query, artist_query=artist_query
        )
        if studio_page:
            studio_ranked = SearchHelper.audio_search_results(
                studio_page, query, artist_query=artist_query
            )
            if artist_query:
                picked = SearchHelper.prefer_artist_songs(studio_ranked, audio_results, query)
            else:
                picked = SearchHelper.prefer_song_takes(studio_ranked, audio_results, query)
            if picked:
                audio_results = picked
        if not audio_results:
            official, _cached = await cached_search(f"{query} official audio", 8)
            seen_ids = {item.get("videoId") for item in raw_results}
            for item in official or []:
                video_id = item.get("videoId")
                if video_id and video_id not in seen_ids:
                    seen_ids.add(video_id)
                    raw_results.append(item)
            audio_results = SearchHelper.audio_search_results(
                raw_results, query, artist_query=artist_query
            )
        strict_results = audio_results[:strict_count]
        related_results = []
        if related_count:
            strict_ids = [item.get("videoId") for item in audio_results]
            related_results = SearchHelper.related_search_results(
                raw_results, query, exclude_ids=strict_ids
            )
            if len(related_results) < related_count:
                seen_related = {item.get("videoId") for item in related_results}
                for item in audio_results[strict_count:]:
                    video_id = item.get("videoId")
                    if not video_id or video_id in seen_related:
                        continue
                    related_results.append(item)
                    if len(related_results) >= related_count:
                        break
            related_results = related_results[:related_count]
        audio_results = strict_results + related_results
        if audio_results:
            await loop.run_in_executor(None, _stored_song_metadata, audio_results)
            top = audio_results[0]
            same_top = bool(early_top and early_top.get("videoId") == top.get("videoId"))
            if not same_top:
                if lyrics_task is not None:
                    _release_search_task(lyrics_task)
                lyrics_task = asyncio.create_task(_attach_lyrics(dict(top)))
                if not top.get("genres"):
                    genre_future = loop.run_in_executor(None, _ensure_song_genre, top)
            elif not top.get("genres") and genre_future is None:
                genre_future = loop.run_in_executor(None, _ensure_song_genre, top)
            pending = set()
            if genre_future is not None and not genre_future.done():
                pending.add(genre_future)
            if lyrics_task is not None and not lyrics_task.done():
                pending.add(lyrics_task)
            if pending:
                await asyncio.wait(pending, timeout=1.2)
            if same_top and early_top and early_top.get("genres") and not top.get("genres"):
                top["genres"] = early_top["genres"]
            if genre_future is not None:
                if genre_future.done():
                    _finish_quietly(genre_future)
                else:
                    genre_future.add_done_callback(_finish_quietly)
            if lyrics_task is not None:
                audio_results[0] = await _enrich_result(top, lyrics_task, wait=0)
            for item in audio_results[1:6]:
                if not item.get("genres"):
                    loop.run_in_executor(None, _ensure_song_genre, item).add_done_callback(_finish_quietly)
        print(f"[SEARCH] {len(strict_results)} studio, {len(related_results)} related")
        snapshot = [
            {key: value for key, value in item.items() if not str(key).startswith("_")}
            for item in audio_results
        ]
        genre_settled = genre_future is None or genre_future.done()
        top_has_genre = bool(snapshot and snapshot[0].get("genres"))
        if snapshot and (top_has_genre or genre_settled):
            search_cache.set(ready_key, snapshot, ttl_minutes=15)
        _remember_search(current_user, query)
        return snapshot
    except Exception as e:
        print(f"[SEARCH] Error during search for '{query}': {e}")
        raise HTTPException(status_code=500, detail="Search failed")


@app.get("/search/exact", response_model=StreamResponse)
async def search_exact_music(
    request: Request,
    song_title: str = Query(...),
    artist: str = Query(...)
):
    if not song_title or len(song_title.strip()) < 2:
        raise HTTPException(status_code=400, detail="Song title must be at least 2 characters")
    if not artist or len(artist.strip()) < 2:
        raise HTTPException(status_code=400, detail="Artist name must be at least 2 characters")

    lyrics_task = asyncio.create_task(_attach_lyrics({"title": song_title, "artist": artist}))
    genre_future = asyncio.get_running_loop().run_in_executor(
        None, lambda: song_rag.lookup_genres(song_title, artist, quick=True)
    )
    try:
        combined_query = f"{song_title} {artist}"
        queries = [
            f"{combined_query} official audio",
            combined_query,
            f"{combined_query} topic",
        ]
        batches = await asyncio.gather(*(cached_search(query, limit=8) for query in queries))
        found = []
        for results, _cached in batches:
            found.extend(results or [])
        chosen = SearchHelper.pick_studio_audio(found, song_title, artist)
        if not chosen:
            _release_search_task(lyrics_task)
            raise HTTPException(status_code=404, detail="No studio audio match found")

        video_id = chosen["videoId"]
        stream_result, stream_from_cache = await cached_audio_stream(video_id)
        if isinstance(stream_result, dict):
            stream_result["title"] = chosen.get("title") or stream_result.get("title")
            stream_result["artist"] = chosen.get("artist") or artist
            stream_result["videoId"] = video_id
            await asyncio.get_running_loop().run_in_executor(
                None, _stored_song_metadata, [stream_result]
            )
            if not stream_result.get("genres"):
                if not genre_future.done():
                    await asyncio.wait({genre_future}, timeout=0.4)
                genres = []
                if genre_future.done():
                    try:
                        genres = genre_future.result() or []
                    except Exception as exc:
                        print(f"[SONG RAG] Genre lookup failed for '{song_title}' / '{artist}': {exc}")
                        genres = []
                    _finish_quietly(genre_future)
                else:
                    genre_future.add_done_callback(_finish_quietly)
                if genres:
                    stream_result["genres"] = genres
                    asyncio.get_running_loop().run_in_executor(
                        None,
                        _ensure_song_genre,
                        {
                            "title": chosen.get("title") or song_title,
                            "artist": chosen.get("artist") or artist,
                            "videoId": video_id,
                            "thumbnail_url": stream_result.get("thumbnail_url"),
                            "duration": stream_result.get("duration"),
                            "genres": genres,
                        },
                    )
            stream_result = await _enrich_result(stream_result, lyrics_task, wait=0.6)
            await _attach_played_features(video_id, stream_result)
        else:
            _release_search_task(lyrics_task)
        return stream_result

    except HTTPException:
        raise
    except Exception as e:
        print(f"[SEARCH-EXACT] Error: {e}")
        raise HTTPException(status_code=500, detail="Exact search failed")


async def _itunes_song_thumbnail(song_title: str, artist: str) -> str:
    loop = asyncio.get_running_loop()
    try:
        artwork = await loop.run_in_executor(
            None, itunes_client.get_song_artwork, song_title, artist
        )
        return artwork or ""
    except Exception as e:
        print(f"[ITUNES] Song thumbnail failed: {e}")
        return ""


def _music_video_fallback(song_title: str, artist: str, thumbnail_url: str, mobile: bool = False) -> dict:
    payload = {
        "video_url": "",
        "audio_url": "",
        "title": f"{song_title} - {artist}",
        "duration": 0,
        "thumbnail_url": thumbnail_url,
        "quality": "",
        "stream_type": "",
        "music_video": False,
        "cached": False,
    }
    if mobile:
        payload["stream_url"] = ""
    return payload


async def _search_mv_video_id(song_title: str, artist: str) -> Optional[str]:
    """Try every music-video query at once, and keep the same priority order."""
    combined_query = f"{song_title} {artist}"
    search_terms = [
        f"{combined_query} official music video",
        f"{combined_query} music video",
        f"{combined_query} mv",
        f"{combined_query} color coded",
        f"{combined_query} visualizer",
        f"{combined_query} lyrics video",
        f"{combined_query} official video",
        f"{combined_query} audio",
    ]
    tasks = [asyncio.create_task(cached_search(term, limit=3)) for term in search_terms]
    pending = set(tasks)
    finished = {}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    try:
        while pending and loop.time() < deadline:
            done, pending = await asyncio.wait(
                pending,
                timeout=deadline - loop.time(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                try:
                    finished[task] = task.result()
                except Exception:
                    finished[task] = ([], False)
            for task, term in zip(tasks, search_terms):
                if task not in finished:
                    break
                results, _cached = finished[task]
                if results:
                    video_id = results[0]["videoId"]
                    print(f"[SEARCH-EXACTMV] Match via '{term}': {video_id}")
                    return video_id
            else:
                return None
        return None
    finally:
        for task in tasks:
            if not task.done():
                _release_search_task(task)


@app.get("/search/exactwithMV", response_model=VideoStreamResponse)
async def search_exact_music_with_mv(
    request: Request,
    song_title: str = Query(...),
    artist: str = Query(...)
):
    if not song_title or len(song_title.strip()) < 2:
        raise HTTPException(status_code=400, detail="Song title must be at least 2 characters")
    if not artist or len(artist.strip()) < 2:
        raise HTTPException(status_code=400, detail="Artist name must be at least 2 characters")

    thumbnail_task = asyncio.create_task(_itunes_song_thumbnail(song_title, artist))
    video_id = None
    try:
        video_id = await asyncio.wait_for(_search_mv_video_id(song_title, artist), timeout=5)
    except asyncio.TimeoutError:
        print(f"[SEARCH-EXACTMV] No music video within 5s for '{song_title}' by '{artist}'")
    except Exception as e:
        print(f"[SEARCH-EXACTMV] Error: {e}")
        thumbnail_task.cancel()
        raise HTTPException(status_code=500, detail=f"Exact MV search failed: {str(e)}")

    if not video_id:
        return _music_video_fallback(song_title, artist, await thumbnail_task)

    thumbnail_task.cancel()
    try:
        stream_result, _ = await cached_video_stream(video_id)
        if isinstance(stream_result, dict):
            stream_result["music_video"] = True
        return stream_result
    except HTTPException:
        raise
    except Exception as e:
        print(f"[SEARCH-EXACTMV] Error: {e}")
        raise HTTPException(status_code=500, detail=f"Exact MV search failed: {str(e)}")


@app.get("/search/exactwithMVMobile/", response_model=VideoStreamMobileResponse)
async def search_exact_music_with_mv_mobile(
    request: Request,
    song_title: str = Query(...),
    artist: str = Query(...)
):
    if not song_title or len(song_title.strip()) < 2:
        raise HTTPException(status_code=400, detail="Song title must be at least 2 characters")
    if not artist or len(artist.strip()) < 2:
        raise HTTPException(status_code=400, detail="Artist name must be at least 2 characters")

    combined_query = f"{song_title} {artist}"

    # ── STEP 1: Parallel search across all terms simultaneously ───────────────
    # Priority order — we pick the FIRST non-None result in this exact order.
    # All searches fire at once; we don't wait for slow ones if an early hit lands.
    priority_terms = [
        f"{combined_query} official music video",
        f"{combined_query} music video",
        f"{combined_query} mv",
        f"{combined_query} color coded",
        f"{combined_query} visualizer",
        f"{combined_query} lyrics video",
        f"{combined_query} official video",
        f"{combined_query} audio",
    ]

    thumbnail_task = asyncio.create_task(_itunes_song_thumbnail(song_title, artist))
    loop = asyncio.get_running_loop()
    executor = search_executor
    video_id = None

    async def _parallel_mv_search() -> Optional[str]:
        tasks = [
            asyncio.create_task(loop.run_in_executor(
                executor,
                SearchHelper.perform_search_first_result,
                term,
            ))
            for term in priority_terms
        ]
        pending = set(tasks)
        finished = {}
        deadline = loop.time() + 5
        while pending:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                try:
                    finished[task] = task.result()
                except Exception:
                    finished[task] = None
            for task, term in zip(tasks, priority_terms):
                if task not in finished:
                    break
                result = finished[task]
                if isinstance(result, str) and result:
                    for leftover in pending:
                        leftover.cancel()
                    print(f"[SEARCH-MOBILE] ✓ Hit on '{term}': {result}")
                    return result
            else:
                return None
        for leftover in pending:
            leftover.cancel()
        return None

    try:
        video_id = await _parallel_mv_search()
    except asyncio.TimeoutError:
        print(f"[SEARCH-MOBILE] No music video within 5s for '{song_title}' by '{artist}'")
    except Exception as e:
        print(f"[SEARCH-MOBILE] Parallel search error: {e}")
        thumbnail_task.cancel()
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")

    if not video_id:
        return _music_video_fallback(song_title, artist, await thumbnail_task, mobile=True)

    thumbnail_task.cancel()

    # ── STEP 2: Build response immediately — NO extra yt-dlp info extraction ──
    # merge_video_audio_ytdlp_to_path fetches everything it needs itself.
    # We only need the proxy URL + metadata we already have from the search hit.
    # Metadata (title, duration, thumbnail) will be filled by yt-dlp during merge.
    base_url = str(request.base_url).rstrip('/')
    merged_path = os.path.join(_MERGED_DIR, f"{video_id}.mp4")
    stream_url = f"{base_url}/video/proxy/{video_id}"

    # Check Redis cache for previously extracted stream metadata
    cache_key = create_cache_key("video_mobile_v3", video_id)
    cached = video_mobile_cache.get(cache_key)

    if cached:
        # Cache hit — update stream_url in case base_url changed, return immediately
        print(f"[SEARCH-MOBILE] ✓ Metadata cache hit for {video_id}")
        cached['stream_url'] = stream_url
        cached['cached'] = True
        cached['music_video'] = True

        # Still fire pre-merge if file not ready
        if not _merged_file_ready(merged_path):
            asyncio.create_task(
                trigger_pre_merge(video_id, cached['video_url'], cached['audio_url'])
            )
        return cached

    # ── STEP 3: Fetch stream metadata + fire pre-merge CONCURRENTLY ───────────
    print(f"[SEARCH-MOBILE] Cache miss — extracting metadata for {video_id}")

    stream_meta_future = loop.run_in_executor(
        video_executor,
        SearchHelper.get_mobile_video_stream_url,
        video_id,
    )

    if not _merged_file_ready(merged_path):
        asyncio.create_task(trigger_pre_merge(video_id))
        print(f"[SEARCH-MOBILE] 🔥 Fast pre-merge task fired for {video_id}")
    else:
        print(f"[SEARCH-MOBILE] ✓ Merge already running or file exists for {video_id}")

    # ── STEP 4: Await metadata (needed for response + cache) ──────────────────
    try:
        stream_meta = await stream_meta_future
    except HTTPException:
        raise
    except Exception as e:
        # Metadata fetch failed but merge may still succeed — return minimal response
        print(f"[SEARCH-MOBILE] Metadata extraction failed: {e}")
        minimal_response = {
            'stream_url':    stream_url,
            'video_url':     '',
            'audio_url':     '',
            'title':         f"{song_title} - {artist}",
            'duration':      0,
            'thumbnail_url': f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
            'quality':       'Unknown',
            'stream_type':   'separate',
            'music_video':   True,
            'cached':        False,
        }
        return minimal_response

    stream_meta['stream_url'] = stream_url
    stream_meta['cached'] = False
    stream_meta['music_video'] = True

    video_mobile_cache.set(cache_key, stream_meta, ttl_minutes=45)

    if not _merged_file_ready(merged_path):
        asyncio.create_task(
            trigger_pre_merge(
                video_id,
                stream_meta.get('video_url', ''),
                stream_meta.get('audio_url', ''),
            )
        )

    return stream_meta

def _play_title_and_artist(payload: dict) -> tuple:
    title = (payload.get("song_name") or payload.get("title") or "").strip()
    artist = (payload.get("artist") or "").strip()
    if not artist:
        artist = SearchHelper.artist_from_result(title, payload.get("uploader") or "")
    if not artist and " - " in title:
        left, right = title.split(" - ", 1)
        artist = left.strip()
        title = right.strip()
    return title, artist


async def _track_metadata(payload: dict) -> None:
    await asyncio.get_running_loop().run_in_executor(None, _store_song_metadata, payload)


async def _track_metadata_many(payloads: list) -> None:
    """Save genre and audio features for songs that have not been played yet."""
    loop = asyncio.get_running_loop()
    for payload in payloads:
        await loop.run_in_executor(None, _store_song_metadata, payload)


def _record_played_song(video_id: str, payload: dict) -> dict:
    title, artist = _play_title_and_artist(payload)
    if not title or not artist:
        print(f"[SONG RAG] Play not stored for {video_id}: missing title or artist")
        return {}
    db = SessionLocal()
    try:
        view = song_rag.record_play(
            db,
            title=title,
            artist=artist,
            youtube_video_id=video_id,
            duration_seconds=_duration_seconds(payload.get("duration")),
            cover_url=payload.get("thumbnail_url"),
        )
        fields = song_rag.public_fields(view)
        features = fields.get("features") or {}
        print(
            f"[SONG RAG] Song metadata stored {video_id}: genres={fields.get('genres')} "
            f"energy={features.get('energy') if features else None} "
            f"danceability={features.get('danceability') if features else None} "
            f"bpm={features.get('tempo') if features else None}"
        )
        return fields
    except Exception as exc:
        db.rollback()
        print(f"[SONG RAG] Play store failed for {video_id}: {exc}")
        return {}
    finally:
        db.close()


def _has_music_features(features) -> bool:
    if not features:
        return False
    return any(features.get(name) is not None for name in ("energy", "danceability", "valence", "tempo"))


def _features_complete(features) -> bool:
    """A playable reading has the measures the player shows, not only tempo."""
    if not features:
        return False
    return all(features.get(name) is not None for name in (
        "energy", "danceability", "valence", "tempo", "acousticness",
        "instrumentalness", "speechiness", "liveness", "loudness",
    ))


def _merge_feature_readings(current, incoming) -> dict:
    current = current or {}
    incoming = incoming or {}
    return {
        name: current.get(name) if current.get(name) is not None else incoming.get(name)
        for name in song_rag.FEATURE_FIELDS
    }


def _measure_and_store(video_id: str, payload: dict) -> dict:
    """Read tempo and energy from the audio when the catalog has no reading."""
    features = song_rag._measure_url(payload.get("stream_url") or "", payload.get("headers"))
    if not song_rag._saved_features(features):
        return {}
    db = SessionLocal()
    try:
        fields = song_rag.save_video_features(db, video_id, features)
    except Exception as exc:
        db.rollback()
        print(f"[SONG RAG] Measured features were not stored for {video_id}: {exc}")
        fields = {}
    finally:
        db.close()
    if _has_music_features((fields or {}).get("features")):
        return fields
    return {"features": {name: features.get(name) for name in song_rag.FEATURE_FIELDS}}


def _copy_played_fields(result: dict, fields: dict) -> None:
    for key in _CATALOG_KEYS:
        if fields.get(key):
            result[key] = fields[key]


_background_features = set()


def _persist_measured(video_id: str, features: dict) -> None:
    """Save an audio reading once the song row exists. Catalog values already stored stay put."""
    if not video_id or not _has_music_features(features):
        return
    db = SessionLocal()
    try:
        song_rag.save_video_features(db, video_id, features)
    except Exception as exc:
        db.rollback()
        print(f"[SONG RAG] Measured features were not stored for {video_id}: {exc}")
    finally:
        db.close()


def _keep_feature_task(task: asyncio.Future, video_id: str = "", features: dict = None) -> None:
    """Let a catalog lookup finish after the play response has already gone out."""
    _background_features.add(task)

    def _finish(done: asyncio.Future) -> None:
        _background_features.discard(done)
        try:
            done.result()
        except Exception as exc:
            print(f"[SONG RAG] Feature lookup failed: {exc}")
        if features:
            _persist_measured(video_id, features)

    task.add_done_callback(_finish)


async def _attach_played_features(video_id: str, result: dict) -> None:
    """The stream response is what the player reads. The full reading is ready before it is sent."""
    if _features_complete(result.get("features")):
        return
    loop = asyncio.get_running_loop()
    catalog_task = loop.run_in_executor(None, _record_played_song, video_id, dict(result))
    measure_task = loop.run_in_executor(None, _measure_and_store, video_id, dict(result))

    def _fields(task: asyncio.Future):
        try:
            return task.result()
        except Exception as exc:
            print(f"[SONG RAG] Feature lookup failed for {video_id}: {exc}")
            return None

    done, _pending = await asyncio.wait(
        {catalog_task, measure_task}, timeout=8, return_when=asyncio.FIRST_COMPLETED
    )
    catalog_fields = _fields(catalog_task) if catalog_task in done else None
    measured = _fields(measure_task) if measure_task in done else None
    if not _has_music_features((catalog_fields or {}).get("features")) and not catalog_task.done():
        try:
            catalog_fields = await asyncio.wait_for(asyncio.shield(catalog_task), timeout=2)
        except asyncio.TimeoutError:
            catalog_fields = None
    if not measured and not measure_task.done():
        try:
            measured = await asyncio.wait_for(asyncio.shield(measure_task), timeout=8)
        except asyncio.TimeoutError:
            print(f"[SONG RAG] Audio measure still running for {video_id}")
            measured = None
    catalog_features = (catalog_fields or {}).get("features") or {}
    measured_features = (measured or {}).get("features") or {}
    if _features_complete(catalog_features):
        _copy_played_fields(result, catalog_fields)
    elif measured_features or catalog_features:
        merged = _merge_feature_readings(result.get("features"), catalog_features)
        result["features"] = _merge_feature_readings(merged, measured_features)
    if measured_features and not _features_complete(catalog_features):
        if catalog_task.done():
            _persist_measured(video_id, measured_features)
        else:
            _keep_feature_task(catalog_task, video_id, measured_features)
    if not measure_task.done():
        _keep_feature_task(measure_task)


@app.get("/stream/{video_id}", response_model=StreamResponse)
async def get_stream(
    request: Request,
    video_id: str,
    current_user=Depends(get_optional_user),
):
    """Get MP3 audio streaming URL and include genre, energy, danceability, and BPM."""
    if not video_id:
        raise HTTPException(status_code=400, detail="Video ID is required")
    try:
        result, from_cache = await cached_audio_stream(video_id)
        if isinstance(result, dict):
            result["videoId"] = video_id
            await asyncio.get_running_loop().run_in_executor(
                None, _stored_song_metadata, [result]
            )
            await _attach_played_features(video_id, result)
            if current_user is not None:
                from Listening import begin_listen
                play_id = await asyncio.get_running_loop().run_in_executor(
                    None,
                    begin_listen,
                    int(current_user.id),
                    video_id,
                    result.get("song_name") or result.get("title") or "",
                    result.get("artist") or "",
                    result.get("duration"),
                    result.get("thumbnail_url"),
                )
                if play_id:
                    result["play_id"] = play_id
        print(f"[AUDIO] {'cached' if from_cache else 'fresh'} MP3 for {video_id}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"[AUDIO] Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get MP3 audio stream")


@app.get("/streamvideo/{video_id}", response_model=VideoStreamResponse)
async def get_video_stream(request: Request, video_id: str):
    """Get highest quality video streaming URL (desktop)."""
    if not video_id:
        raise HTTPException(status_code=400, detail="Video ID is required")
    try:
        result, from_cache = await cached_video_stream(video_id)
        print(f"[VIDEO] {'cached' if from_cache else 'fresh'} for {video_id}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"[VIDEO] Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get video stream")


@app.get("/streamvideo/mobile/{video_id}", response_model=VideoStreamMobileResponse)
async def get_video_stream_mobile(request: Request, video_id: str):
    """
    Get stream info for mobile video playback. Also triggers eager pre-merge.
    Use the returned stream_url in AVPlayer / ExoPlayer.
    """
    if not video_id:
        raise HTTPException(status_code=400, detail="Video ID is required")
    try:
        base_url = str(request.base_url).rstrip('/')
        result, from_cache = await cached_video_mobile_stream(video_id, base_url=base_url)
        print(f"[VIDEO-MOBILE] {'cached' if from_cache else 'fresh'} for {video_id}")

        # Eager pre-merge (same as search endpoint)
        merged_path = os.path.join(_MERGED_DIR, f"{video_id}.mp4")
        if not (os.path.exists(merged_path) and os.path.getsize(merged_path) > 1_000_000):
            asyncio.create_task(
                trigger_pre_merge(video_id, result['video_url'], result['audio_url'])
            )

        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"[VIDEO-MOBILE] Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get mobile video stream")


# ─── Discovery / Charts endpoints ────────────────────────────────────────────

@app.get("/top-artists")
async def get_top_artists(request: Request, limit: int = 100):
    try:
        return lastfm_client.get_global_top_artists(limit=limit)
    except Exception as e:
        print(f"[LASTFM] Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch top artists")


@app.get("/getartistssongs/{artist_name}")
def get_artists_songs(request: Request, artist_name: str):
    result = itunes_client.get_artist_songs_with_sample_thumbnails(artist_name)
    if not result["total_songs"]:
        raise HTTPException(status_code=404, detail=f"Artist '{artist_name}' not found or no songs available.")
    return result


@app.get("/getrelatedartists/{song_name}")
async def get_related_artists(request: Request, song_name: str):
    try:
        loop = asyncio.get_event_loop()
        related_artists = await loop.run_in_executor(
            None, itunes_client.get_top_5_artists_for_song, song_name
        )
        if not related_artists:
            return {"song": song_name, "related_artists": []}

        async def fetch_artist_data(artist_obj):
            artist_name = artist_obj["artist"]
            genre = artist_obj["genre"]

            image = await loop.run_in_executor(
                None, lastfm_client.get_artist_image, artist_name
            )

            return {
                "artist_name": artist_name,
                "genre": genre,
                "image": image
            }

        results = await asyncio.gather(*[fetch_artist_data(a) for a in related_artists])
        return {"song": song_name, "related_artists": results}

    except Exception as e:
        print(f"[RELATED-ARTISTS] Error: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch related artists")

@app.get("/topglobalartists")
def top_global_artists(request: Request, limit: int = 100):
    result = itunes_client.get_top_global_artists_with_thumbnails(limit=limit)
    if not result["artists"]:
        raise HTTPException(status_code=404, detail="Unable to fetch top global artists.")
    return result


@app.get("/topglobalsongs")
def top_global_songs(request: Request, limit: int = 100):
    result = itunes_client.get_top_global_songs_with_thumbnails(limit=limit)
    if not result["songs"]:
        raise HTTPException(status_code=404, detail="Unable to fetch top global songs.")
    return result


@app.get("/topcountrysongs/{country_code}")
def top_country_songs(request: Request, country_code: str, limit: int = 100):
    result = itunes_client.get_top_country_songs_with_thumbnails(country_code=country_code, limit=limit)
    if not result["songs"]:
        raise HTTPException(status_code=404, detail=f"Unable to fetch top songs for country '{country_code}'.")
    return result


# ─── Admin / Infra endpoints ──────────────────────────────────────────────────

@app.get("/health")
async def health_check(request: Request):
    db_ok = False
    db_error = None
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            db_ok = True
    except Exception as e:
        db_error = str(e)

    redis_ok = search_cache.ping()
    healthy = db_ok
    payload = {
        "status": "healthy" if healthy and redis_ok else ("degraded" if healthy else "unhealthy"),
        "service": "HanyaMusic Music Streaming API",
        "postgres": "ok" if db_ok else "error",
        "redis": "ok" if redis_ok else "error",
        "thread_pools": {
            "search": POOL_WORKERS,
            "audio": POOL_WORKERS,
            "video": POOL_WORKERS,
        },
    }
    if db_error:
        payload["postgres_error"] = db_error
    return JSONResponse(status_code=200 if healthy else 503, content=payload)


@app.get("/stats")
async def performance_stats(request: Request):
    active_threads = {
        "search": len(search_executor._threads) if search_executor._threads else 0,
        "audio":  len(audio_executor._threads) if audio_executor._threads else 0,
        "video":  len(video_executor._threads) if video_executor._threads else 0,
    }
    return {
        "performance_optimization": "eager pre-merge for instant first-play",
        "architecture": {
            "search_endpoint":       f"1 pool × {POOL_WORKERS} threads",
            "audio_stream_endpoint": f"1 pool × {POOL_WORKERS} threads (MP3)",
            "video_stream_endpoint": f"1 pool × {POOL_WORKERS} threads",
            "total_worker_threads":  POOL_WORKERS * 3,
            "mobile_video": (
                "Search triggers disk merge (Redis lock across replicas). "
                "/video/proxy/ serves from disk with 206 range requests."
            )
        },
        "active_threads": active_threads,
        "active_merges": list(_merge_in_progress.keys()),
        "cache_performance": {
            "search_cache":       {**search_cache.stats(),       "ttl_minutes": 15},
            "audio_cache":        {**audio_cache.stats(),        "ttl_minutes": 60},
            "video_cache":        {**video_cache.stats(),        "ttl_minutes": 45},
            "video_mobile_cache": {**video_mobile_cache.stats(), "ttl_minutes": 45},
        },
        "concurrent_performance": {
            "max_simultaneous_search": POOL_WORKERS,
            "max_simultaneous_audio":  POOL_WORKERS,
            "max_simultaneous_video":  POOL_WORKERS,
            "request_deduplication":   "Active (in-process)",
            "merge_deduplication":     "Active (local Event + Redis SET NX)",
            "eager_pre_merge":         "Active",
        }
    }


@app.post("/cache/clear")
async def clear_cache(request: Request):
    search_cache.clear()
    audio_cache.clear()
    video_cache.clear()
    video_mobile_cache.clear()
    return {"status": "success", "message": "All caches cleared", "timestamp": datetime.now().isoformat()}


@app.get("/cache/stats")
async def cache_statistics(request: Request):
    return {
        "search_cache":       {**search_cache.stats(),       "ttl_minutes": 15},
        "audio_cache":        {**audio_cache.stats(),        "ttl_minutes": 60, "format": "MP3 ONLY"},
        "video_cache":        {**video_cache.stats(),        "ttl_minutes": 45},
        "video_mobile_cache": {**video_mobile_cache.stats(), "ttl_minutes": 45},
        "total_cached_items": "Managed by Redis"
    }


@app.get("/test-db")
def test_db():
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1"))
            return {"status": "success", "message": "FastAPI connected to PostgreSQL!", "result": result.scalar()}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/format/info")
async def format_info(request: Request):
    return {
        "audio_streaming": {
            "format": "MP3 ONLY",
            "quality": "320kbps preferred",
            "endpoint": "/stream/{video_id}"
        },
        "video_streaming_desktop": {
            "formats": "Various (MP4/WebM)",
            "quality": "Highest available (up to 4K)",
            "endpoint": "/streamvideo/{video_id}"
        },
        "video_streaming_mobile": {
            "format": "MP4 (fully merged, -movflags +faststart)",
            "seeking": "Full 206 range support — timeline scrubbing and duration display work",
            "first_play_latency": "Often instant (pre-merge fired at search time)",
            "worst_case": "Waits for shared in-progress merge — no duplicate ffmpeg",
            "subsequent_play": "~0ms (served from disk cache)",
            "disk_cleanup": "Merged files auto-deleted after 2 hours",
            "endpoint": "/video/proxy/{video_id}",
            "usage": "Point AVPlayer / ExoPlayer directly at this URL"
        },
        "video_streaming_mobile_pipe": {
            "format": "Fragmented MP4 (fMP4, no seeking)",
            "latency": "~200ms to first byte",
            "seeking": "Not supported",
            "endpoint": "/video/stream/{video_id}",
            "usage": "Use only if you need instant start without seeking"
        }
    }


if __name__ == "__main__":
    print("🚀 ==> HanyaMusic Music Streaming API <==")
    print("🌐 API:            http://localhost:8000")
    print("📚 Docs:           http://localhost:8000/docs")
    print("📊 Stats:          http://localhost:8000/stats")
    print("🎥 Seekable video: /video/proxy/{video_id}  (206 range, full seeking)")
    print("⚡ Pipe stream:    /video/stream/{video_id} (~200ms start, no seeking)")
    print("🔥 Pre-merge:      fired immediately on search — first-play often instant")
    print("🔐 Auth endpoints: /auth/register, /auth/token, /auth/users/me")

    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
        access_log=True,
        workers=1
    )

# Usage Examples:
# Search:        /search?q=aespa
# Audio:         /stream/5oQVTnq-UKk
# Video:         /streamvideo/5oQVTnq-UKk
# Mobile video:  /video/proxy/5oQVTnq-UKk   ← seekable, use this in AVPlayer/ExoPlayer
# Auth:          /auth/register, /auth/token, /auth/users/me
# Stats:         /stats
# Format info:   /format/info

# To start with Tunnelling:
# cloudflared tunnel --url http://localhost:8000