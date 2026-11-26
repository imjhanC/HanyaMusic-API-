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
from SQLAuth import router as auth_router, get_current_user
from SQLPlaylist import router as playlists_router

# Classes 
from AdvancedCache import AdvancedCache
from RedisCache import RedisCache
from RequestDeduplicator import RequestDeduplicator
from SearchHelper import SearchHelper
from LastFM import LastFMClient
from ITunesAPI import ITunes
from SQLconn import get_db, engine
from sqlalchemy.orm import Session
from passlib.context import CryptContext
import bcrypt as bcrypt_lib
from jose import JWTError, jwt
from datetime import timedelta

# Rate limits are stored in Redis when available so all replicas share the same budget.
def _make_limiter() -> Limiter:
    try:
        import redis as redis_lib
        client = redis_lib.Redis(host=REDIS_HOST, port=REDIS_PORT, socket_connect_timeout=1)
        client.ping()
        return Limiter(
            key_func=get_remote_address,
            default_limits=["60/minute"],
            storage_uri=f"redis://{REDIS_HOST}:{REDIS_PORT}",
        )
    except Exception:
        return Limiter(key_func=get_remote_address, default_limits=["60/minute"])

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

# Pydantic Models for music endpoints
class SearchResult(BaseModel):
    title: str
    thumbnail_url: str
    videoId: str
    uploader: str
    duration: str
    view_count: str
    url: str

class StreamResponse(BaseModel):
    stream_url: str
    title: str
    duration: int
    thumbnail_url: str
    format: str
    quality: str
    cached: Optional[bool] = False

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


@app.get("/search", response_model=List[SearchResult])
async def search_music(
    request: Request,
    query: str = Query(..., alias="q", description="Search query for music"),
    limit: Optional[int] = Query(None, description="Limit number of results")
):
    if not query or len(query.strip()) < 2:
        raise HTTPException(status_code=400, detail="Query must be at least 2 characters")
    try:
        results, from_cache = await cached_search(query, limit)
        print(f"[SEARCH] {len(results)} results {'(cached)' if from_cache else '(fresh)'}")
        return results or []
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

    try:
        combined_query = f"{song_title} {artist}"
        queries = [
            f"{combined_query} official audio",
            f"{combined_query} audio",
            combined_query,
            f"{combined_query} topic",
        ]
        chosen = None
        for query in queries:
            results, _ = await cached_search(query, limit=8)
            chosen = SearchHelper.pick_studio_audio(results or [])
            if chosen:
                print(f"[SEARCH-EXACT] Studio audio via '{query}': {chosen.get('title')}")
                break
        if not chosen:
            raise HTTPException(status_code=404, detail="No studio audio match found")

        video_id = chosen["videoId"]
        stream_result, stream_from_cache = await cached_audio_stream(video_id)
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
    for search_term in search_terms:
        results, _ = await cached_search(search_term, limit=3)
        if results:
            video_id = results[0]["videoId"]
            print(f"[SEARCH-EXACTMV] Match via '{search_term}': {video_id}")
            return video_id
    return None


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

@app.get("/stream/{video_id}", response_model=StreamResponse)
async def get_stream(request: Request, video_id: str):
    """Get MP3 audio streaming URL."""
    if not video_id:
        raise HTTPException(status_code=400, detail="Video ID is required")
    try:
        result, from_cache = await cached_audio_stream(video_id)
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