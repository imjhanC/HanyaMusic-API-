import os
import sys
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from lyricSearcher import LyricSearcher

router = APIRouter(prefix="/lyrics", tags=["lyrics"])
searcher = LyricSearcher()


class LyricLine(BaseModel):
    start_ms: int
    
    end_ms: Optional[int] = None
    text: str


class LyricResponse(BaseModel):
    song_name: str
    artist: str
    time_synced: bool
    synced: bool
    source: str
    lyrics: str
    lines: list[LyricLine]


@router.get("", response_model=LyricResponse)
def get_lyrics(
    song_name: str = Query(..., min_length=1, description="Song title"),
    artist: str = Query(..., min_length=1, description="Song artist"),
):
    """Look up lyrics by song name and artist. Timed lines when available, otherwise lyrics.ovh."""
    try:
        result = searcher.get_lyrics(song_name, artist)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ConnectionError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"No lyrics found for '{song_name}' by '{artist}'",
        )
    return result
