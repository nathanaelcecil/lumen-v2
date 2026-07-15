"""
Lumen – FastAPI Backend v4
- Supabase for workspace storage (replaces SQLite)
- YouTube transcript caching by video_id
- Token truncation: 15k chars max for PDFs and transcripts
- PDF text extraction via pypdf (no Gemini file upload)
- Server-side YouTube transcript fetching via Supadata API
"""

import os
import uuid
import json
import time
import random
import asyncio
import traceback
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta, timezone
import re as _re

import aiofiles
from fastapi import FastAPI, UploadFile, File, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from dotenv import load_dotenv
from supabase import create_client, Client

from google import genai
from google.genai import types

load_dotenv()

# ── Gemini setup ──────────────────────────────────────────────────────────────
GEMINI_API_KEY   = os.getenv("GEMINI_API_KEY", "")
client: Optional[genai.Client] = None
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)

GEMINI_MODEL      = os.getenv("GEMINI_MODEL",      "gemini-2.5-flash")
GEMINI_LITE_MODEL = os.getenv("GEMINI_LITE_MODEL", "gemini-2.5-flash-lite")

# ── Supabase setup ────────────────────────────────────────────────────────────
SUPABASE_URL          = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY  = os.getenv("SUPABASE_SERVICE_KEY", "")
supa: Optional[Client] = None
if SUPABASE_URL and SUPABASE_SERVICE_KEY:
    supa = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

# ── Upload dir ────────────────────────────────────────────────────────────────
UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# ── Token limits ──────────────────────────────────────────────────────────────
MAX_CHARS = 15_000  # ~3-4k tokens, safe for free tier

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Lumen Backend", version="4.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Supabase helpers ──────────────────────────────────────────────────────────
def _supa_insert_workspace(ws_id: str, user_id: Optional[str] = None):
    if not supa:
        return
    supa.table("workspaces").insert({
        "id": ws_id,
        "user_id": user_id,
        "status": "processing",
        "stage": "uploading",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }).execute()


def _supa_set_stage(ws_id: str, stage: str, status: str = "processing"):
    if not supa:
        return
    supa.table("workspaces").update({
        "stage": stage,
        "status": status,
    }).eq("id", ws_id).execute()


def _supa_save_workspace(ws_id: str, data: dict):
    if not supa:
        return
    supa.table("workspaces").update({
        "data": data,
        "status": "done",
        "stage": "done",
        "title": data.get("title", ""),
        "thumbnail": data.get("thumbnail", ""),
        "source": data.get("source", ""),
    }).eq("id", ws_id).execute()


def _supa_save_error(ws_id: str, error: str):
    if not supa:
        return
    supa.table("workspaces").update({
        "error": error,
        "status": "error",
    }).eq("id", ws_id).execute()


def _supa_get_workspace(ws_id: str) -> Optional[dict]:
    if not supa:
        return None
    res = supa.table("workspaces").select("*").eq("id", ws_id).single().execute()
    return res.data if res.data else None


def _supa_list_workspaces(user_id: Optional[str] = None):
    if not supa:
        return []
    q = supa.table("workspaces").select("id,created_at,status,stage,error,title,thumbnail,source")
    if user_id:
        q = q.eq("user_id", user_id)
    res = q.order("created_at", desc=True).execute()
    return res.data or []


def _supa_list_done_workspaces_for_user(user_id: Optional[str]) -> list:
    """Fetch id, title, data for every completed workspace belonging to a user.
    Used to build the due-cards queue across all of a student's material."""
    if not supa:
        return []
    q = supa.table("workspaces").select("id,title,data").eq("status", "done")
    if user_id:
        q = q.eq("user_id", user_id)
    else:
        q = q.is_("user_id", "null")
    res = q.execute()
    return res.data or []


def _supa_get_review_rows_for_user(user_id: Optional[str], workspace_ids: list) -> dict:
    """Returns {(workspace_id, card_id): row} for existing review state."""
    if not supa or not workspace_ids:
        return {}
    q = supa.table("card_reviews").select("*").in_("workspace_id", workspace_ids)
    q = q.eq("user_id", user_id) if user_id else q.is_("user_id", "null")
    res = q.execute()
    return {(r["workspace_id"], r["card_id"]): r for r in (res.data or [])}


def _supa_get_review_row(user_id: Optional[str], ws_id: str, card_id: str) -> Optional[dict]:
    if not supa:
        return None
    q = supa.table("card_reviews").select("*").eq("workspace_id", ws_id).eq("card_id", card_id)
    q = q.eq("user_id", user_id) if user_id else q.is_("user_id", "null")
    res = q.execute()
    rows = res.data or []
    return rows[0] if rows else None


def _supa_upsert_review_row(row: dict):
    if not supa:
        return
    supa.table("card_reviews").upsert(
        row, on_conflict="user_id,workspace_id,card_id,card_type"
    ).execute()


def _supa_check_youtube_cache(video_id: str) -> Optional[str]:
    if not supa:
        return None
    try:
        res = supa.table("youtube_cache").select("workspace_id").eq("video_id", video_id).single().execute()
        return res.data["workspace_id"] if res.data else None
    except Exception:
        return None


def _supa_set_youtube_cache(video_id: str, ws_id: str):
    if not supa:
        return
    try:
        supa.table("youtube_cache").upsert({
            "video_id": video_id,
            "workspace_id": ws_id,
        }).execute()
    except Exception:
        pass


# ── Async wrappers ────────────────────────────────────────────────────────────
async def set_stage(ws_id: str, stage: str, status: str = "processing"):
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: _supa_set_stage(ws_id, stage, status))


async def save_workspace(ws_id: str, data: dict):
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: _supa_save_workspace(ws_id, data))


async def save_error(ws_id: str, error: str):
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: _supa_save_error(ws_id, error))


# ── Gemini helpers ────────────────────────────────────────────────────────────
# Errors worth retrying: rate limits AND transient server-side overload/outages.
# 429/RESOURCE_EXHAUSTED = you've hit a quota (needs a longer backoff).
# 503/UNAVAILABLE, 500/INTERNAL = Gemini's servers are overloaded or blipped
# (usually clears in seconds-to-tens-of-seconds — this was the uncaught case).
_RETRYABLE_MARKERS = (
    "429", "RESOURCE_EXHAUSTED",
    "503", "UNAVAILABLE",
    "500", "INTERNAL",
    "overloaded",
)


async def gemini_generate_with_retry(fn, max_retries: int = 5):
    delay = 8
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, fn)
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            if any(marker in msg for marker in _RETRYABLE_MARKERS):
                if attempt < max_retries - 1:
                    # small jitter so concurrent requests don't retry in lockstep
                    sleep_for = delay + random.uniform(0, delay * 0.3)
                    print(f"[WARN] transient Gemini error (attempt {attempt + 1}/{max_retries}), "
                          f"retrying in {sleep_for:.1f}s: {msg[:200]}")
                    await asyncio.sleep(sleep_for)
                    delay = min(delay * 2, 90)
                    continue
            raise
    raise RuntimeError(f"Gemini retries exhausted after {max_retries} attempts: {last_exc}")


ANALYSIS_PROMPT = """
You are an expert educational content analyst. Analyse this video directly.
Return ONLY valid JSON (no markdown) matching this exact schema:

{
  "title": "string",
  "summary": "string — 2-3 sentence summary",
  "duration": "string — e.g. '12:34'",
  "thumbnail": "",
  "keyTakeaways": ["string"],
  "learningObjectives": ["string"],
  "chapters": [{"id":"c1","timestamp":"0:00","seconds":0,"title":"string","summary":"string"}],
  "slides": [{"id":"s1","index":1,"chapterId":"c1","chapterLabel":"string","title":"string","bullets":["string"],"keyTakeaway":"string","imageQuery":"string"}],
  "report": {
    "executiveSummary":"string","learningObjectives":["string"],
    "chapterBreakdown":[{"chapterId":"c1","narrative":"string"}],
    "concepts":[{"id":"k1","term":"string","explanation":"string","example":"string"}],
    "realWorldApplications":["string"],"quotes":[{"id":"q1","quote":"string","context":"string"}],
    "keyInsights":["string"],"actionableTakeaways":["string"],"conclusion":"string"
  },
  "studyNotes": {
    "learningObjectives":["string"],"keyConcepts":[{"heading":"string","body":"string"}],
    "definitions":[{"term":"string","definition":"string"}],"importantFacts":["string"],
    "examples":[{"title":"string","body":"string"}],"revisionNotes":["string"],
    "examTips":["string"],"finalSummary":"string"
  },
  "flashcards": [{"id":"f1","front":"string","back":"string"}],
  "quiz": [{"id":"q1","question":"string","options":["string","string","string","string"],"correctIndex":0}],
  "transcript": [{"time":"0:00","seconds":0,"text":"string"}],
  "knowledgeGraph": [{"id":"n1","label":"string","kind":"topic","relatedTo":["n2"]}]
}
Rules: min 3 chapters, one slide per chapter, 8+ flashcards, 5+ quiz questions, 6-12 knowledge graph nodes. Return ONLY JSON.
"""

TRANSCRIPT_PROMPT = """
You are an expert educational content analyst. Analyse this transcript.
Return ONLY valid JSON (no markdown) matching this exact schema:

{
  "title": "string",
  "summary": "string",
  "duration": "string",
  "thumbnail": "",
  "keyTakeaways": ["string"],
  "learningObjectives": ["string"],
  "chapters": [{"id":"c1","timestamp":"0:00","seconds":0,"title":"string","summary":"string"}],
  "slides": [{"id":"s1","index":1,"chapterId":"c1","chapterLabel":"string","title":"string","bullets":["string"],"keyTakeaway":"string","imageQuery":"string"}],
  "report": {
    "executiveSummary":"string","learningObjectives":["string"],
    "chapterBreakdown":[{"chapterId":"c1","narrative":"string"}],
    "concepts":[{"id":"k1","term":"string","explanation":"string","example":"string"}],
    "realWorldApplications":["string"],"quotes":[{"id":"q1","quote":"string","context":"string"}],
    "keyInsights":["string"],"actionableTakeaways":["string"],"conclusion":"string"
  },
  "studyNotes": {
    "learningObjectives":["string"],"keyConcepts":[{"heading":"string","body":"string"}],
    "definitions":[{"term":"string","definition":"string"}],"importantFacts":["string"],
    "examples":[{"title":"string","body":"string"}],"revisionNotes":["string"],
    "examTips":["string"],"finalSummary":"string"
  },
  "flashcards": [{"id":"f1","front":"string","back":"string"}],
  "quiz": [{"id":"q1","question":"string","options":["string","string","string","string"],"correctIndex":0}],
  "transcript": [{"time":"0:00","seconds":0,"text":"string"}],
  "knowledgeGraph": [{"id":"n1","label":"string","kind":"topic","relatedTo":["n2"]}]
}
Rules: min 3 chapters, one slide per chapter, 8+ flashcards, 5+ quiz questions. Return ONLY JSON.

TRANSCRIPT:
"""

PDF_PROMPT = """
You are an expert educational content analyst. Analyse this PDF document text.
Return ONLY valid JSON (no markdown) matching this exact schema:

{
  "title": "string",
  "summary": "string",
  "duration": "string — estimated read time e.g. '8 min read'",
  "thumbnail": "",
  "keyTakeaways": ["string"],
  "learningObjectives": ["string"],
  "chapters": [{"id":"c1","timestamp":"p.1","seconds":0,"title":"string","summary":"string"}],
  "slides": [{"id":"s1","index":1,"chapterId":"c1","chapterLabel":"string","title":"string","bullets":["string"],"keyTakeaway":"string","imageQuery":"string"}],
  "report": {
    "executiveSummary":"string","learningObjectives":["string"],
    "chapterBreakdown":[{"chapterId":"c1","narrative":"string"}],
    "concepts":[{"id":"k1","term":"string","explanation":"string","example":"string"}],
    "realWorldApplications":["string"],"quotes":[{"id":"q1","quote":"string","context":"string"}],
    "keyInsights":["string"],"actionableTakeaways":["string"],"conclusion":"string"
  },
  "studyNotes": {
    "learningObjectives":["string"],"keyConcepts":[{"heading":"string","body":"string"}],
    "definitions":[{"term":"string","definition":"string"}],"importantFacts":["string"],
    "examples":[{"title":"string","body":"string"}],"revisionNotes":["string"],
    "examTips":["string"],"finalSummary":"string"
  },
  "flashcards": [{"id":"f1","front":"string","back":"string"}],
  "quiz": [{"id":"q1","question":"string","options":["string","string","string","string"],"correctIndex":0}],
  "transcript": [{"time":"p.1","seconds":0,"text":"string"}],
  "knowledgeGraph": [{"id":"n1","label":"string","kind":"topic","relatedTo":["n2"]}]
}
Rules: min 3 chapters from sections, one slide per chapter, 8+ flashcards, 5+ quiz questions. Return ONLY JSON.

DOCUMENT TEXT:
"""


def _mime_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in (".mp3", ".wav", ".m4a", ".ogg"):
        return f"audio/{suffix.lstrip('.')}"
    if suffix == ".mov":
        return "video/quicktime"
    if suffix == ".webm":
        return "video/webm"
    return "video/mp4"


def _extract_youtube_id(url: str) -> Optional[str]:
    if not _re.search(r"(youtube\.com|youtu\.be)", url, _re.IGNORECASE):
        return None
    for pattern in [
        r"[?&]v=([0-9A-Za-z_-]{11})",
        r"youtu\.be/([0-9A-Za-z_-]{11})",
        r"/embed/([0-9A-Za-z_-]{11})",
        r"/shorts/([0-9A-Za-z_-]{11})",
    ]:
        m = _re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def _fetch_youtube_transcript(video_id: str) -> str:
    """Fetch transcript via Supadata API."""
    import httpx
    api_key = os.getenv("SUPADATA_API_KEY", "")
    if not api_key:
        raise RuntimeError("SUPADATA_API_KEY not configured")

    url = f"https://api.supadata.ai/v1/youtube/transcript?videoId={video_id}&lang=en"
    with httpx.Client(timeout=30) as c:
        resp = c.get(url, headers={"x-api-key": api_key})

    if resp.status_code != 200:
        raise RuntimeError("No captions available. Try uploading the video file directly.")

    data = resp.json()
    chunks = data.get("content", [])
    lines = []
    for chunk in chunks:
        seconds = int(chunk.get("offset", 0) / 1000)
        mins, secs = divmod(seconds, 60)
        text = chunk.get("text", "").strip()
        if text:
            lines.append(f"[{mins}:{secs:02d}] {text}")

    return "\n".join(lines)


# ── Video pipeline ────────────────────────────────────────────────────────────
async def transcribe_and_analyse(ws_id: str, file_path: Path, source_name: str):
    gemini_file_name: Optional[str] = None
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured")

        await set_stage(ws_id, "transcribing")
        mime = _mime_for(file_path)
        loop = asyncio.get_event_loop()

        gemini_file = await loop.run_in_executor(
            None,
            lambda: client.files.upload(
                file=str(file_path),
                config=types.UploadFileConfig(mime_type=mime, display_name=source_name),
            ),
        )
        gemini_file_name = gemini_file.name

        while gemini_file.state.name == "PROCESSING":
            await asyncio.sleep(3)
            gemini_file = await loop.run_in_executor(
                None, lambda: client.files.get(name=gemini_file_name)
            )

        if gemini_file.state.name == "FAILED":
            raise RuntimeError("Gemini file processing failed")

        await set_stage(ws_id, "analyzing")
        file_part = types.Part.from_uri(file_uri=gemini_file.uri, mime_type=mime)
        analysis_resp = await gemini_generate_with_retry(
            lambda: client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[file_part, ANALYSIS_PROMPT],
            )
        )

        await set_stage(ws_id, "structuring")
        raw = analysis_resp.text.strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.rsplit("```", 1)[0].strip()

        workspace_data = json.loads(raw)
        workspace_data["id"]        = ws_id
        workspace_data["createdAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        workspace_data["source"]    = source_name
        workspace_data.setdefault("thumbnail", "")

        await save_workspace(ws_id, workspace_data)

    except Exception as exc:
        print(f"[ERROR] video {ws_id}: {exc}\n{traceback.format_exc()}")
        await save_error(ws_id, str(exc))
    finally:
        if gemini_file_name and client:
            try:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, lambda: client.files.delete(name=gemini_file_name))
            except Exception:
                pass
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            pass


# ── YouTube pipeline ──────────────────────────────────────────────────────────
async def analyse_youtube_url(ws_id: str, url: str, video_id: str):
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured")

        await set_stage(ws_id, "transcribing")

        loop = asyncio.get_event_loop()
        transcript_text = await loop.run_in_executor(
            None, lambda: _fetch_youtube_transcript(video_id)
        )

        # Hard truncate to save tokens
        if len(transcript_text) > MAX_CHARS:
            transcript_text = transcript_text[:MAX_CHARS] + "\n\n[Transcript truncated]"

        if not transcript_text.strip():
            raise RuntimeError("Transcript is empty")

        await set_stage(ws_id, "analyzing")
        analysis_resp = await gemini_generate_with_retry(
            lambda: client.models.generate_content(
                model=GEMINI_LITE_MODEL,
                contents=[TRANSCRIPT_PROMPT + transcript_text],
            )
        )

        await set_stage(ws_id, "structuring")
        raw = analysis_resp.text.strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.rsplit("```", 1)[0].strip()

        workspace_data = json.loads(raw)
        workspace_data["id"]        = ws_id
        workspace_data["createdAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        workspace_data["source"]    = url
        workspace_data["thumbnail"] = workspace_data.get("thumbnail") or \
            f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"

        await save_workspace(ws_id, workspace_data)

        # Cache this video_id so future requests are instant
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, lambda: _supa_set_youtube_cache(video_id, ws_id))

    except Exception as exc:
        print(f"[ERROR] youtube {ws_id}: {exc}\n{traceback.format_exc()}")
        await save_error(ws_id, str(exc))


# ── PDF pipeline ──────────────────────────────────────────────────────────────
async def analyse_pdf(ws_id: str, file_path: Path, source_name: str):
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured")

        await set_stage(ws_id, "transcribing")
        loop = asyncio.get_event_loop()

        def extract_pdf_text(path: Path) -> str:
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            pages = []
            for i, page in enumerate(reader.pages):
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(f"[Page {i+1}]\n{text.strip()}")
            return "\n\n".join(pages)

        pdf_text = await loop.run_in_executor(None, lambda: extract_pdf_text(file_path))

        if not pdf_text.strip():
            raise RuntimeError("Could not extract text from PDF. File may be scanned/image-only.")

        # Hard truncate to save tokens
        if len(pdf_text) > MAX_CHARS:
            pdf_text = pdf_text[:MAX_CHARS] + "\n\n[Document truncated]"

        await set_stage(ws_id, "analyzing")
        analysis_resp = await gemini_generate_with_retry(
            lambda: client.models.generate_content(
                model=GEMINI_LITE_MODEL,
                contents=[PDF_PROMPT + pdf_text],
            )
        )

        await set_stage(ws_id, "structuring")
        raw = analysis_resp.text.strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.rsplit("```", 1)[0].strip()

        workspace_data = json.loads(raw)
        workspace_data["id"]        = ws_id
        workspace_data["createdAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        workspace_data["source"]    = source_name
        workspace_data.setdefault("thumbnail", "")

        await save_workspace(ws_id, workspace_data)

    except Exception as exc:
        print(f"[ERROR] pdf {ws_id}: {exc}\n{traceback.format_exc()}")
        await save_error(ws_id, str(exc))
    finally:
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            pass


# ── yt-dlp pipeline ───────────────────────────────────────────────────────────
async def analyse_url(ws_id: str, url: str):
    try:
        await set_stage(ws_id, "uploading")
        tmp = UPLOAD_DIR / f"{ws_id}.mp4"

        def ydl_download():
            import yt_dlp
            opts = {
                "format": "bestvideo[ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "outtmpl": str(tmp),
                "quiet": True,
                "merge_output_format": "mp4",
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, ydl_download)

        if not tmp.exists():
            candidates = list(UPLOAD_DIR.glob(f"{ws_id}.*"))
            if not candidates:
                raise RuntimeError("Download failed — check URL is public")
            tmp = candidates[0]

        await transcribe_and_analyse(ws_id, tmp, url)

    except Exception as exc:
        print(f"[ERROR] url {ws_id}: {exc}\n{traceback.format_exc()}")
        await save_error(ws_id, str(exc))


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "gemini": bool(GEMINI_API_KEY),
        "supabase": bool(supa),
    }


@app.post("/api/workspaces/upload")
async def upload_video(
    background_tasks: BackgroundTasks,
    request: Request,
    file: UploadFile = File(...),
):
    if not GEMINI_API_KEY:
        raise HTTPException(500, "GEMINI_API_KEY not configured")

    user_id = request.headers.get("x-user-id") or None
    ws_id   = f"ws_{uuid.uuid4().hex[:12]}"
    suffix  = Path(file.filename or "video.mp4").suffix or ".mp4"
    dest    = UPLOAD_DIR / f"{ws_id}{suffix}"

    async with aiofiles.open(dest, "wb") as f:
        while chunk := await file.read(1024 * 1024):
            await f.write(chunk)

    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: _supa_insert_workspace(ws_id, user_id))

    filename = file.filename or "upload"
    if filename.lower().endswith(".pdf") or file.content_type == "application/pdf":
        background_tasks.add_task(analyse_pdf, ws_id, dest, filename)
    else:
        background_tasks.add_task(transcribe_and_analyse, ws_id, dest, filename)

    return {"workspaceId": ws_id}


@app.post("/api/workspaces/url")
async def process_url(background_tasks: BackgroundTasks, request: Request, payload: dict):
    if not GEMINI_API_KEY:
        raise HTTPException(500, "GEMINI_API_KEY not configured")

    url = payload.get("url", "").strip()
    if not url:
        raise HTTPException(400, "url is required")

    user_id  = request.headers.get("x-user-id") or None
    video_id = _extract_youtube_id(url)

    # Check YouTube cache first — instant return, zero Gemini cost
    if video_id:
        cached_ws_id = _supa_check_youtube_cache(video_id)
        if cached_ws_id:
            print(f"=== CACHE HIT | video_id={video_id} ws_id={cached_ws_id} ===")
            return {"workspaceId": cached_ws_id, "cached": True}

    ws_id = f"ws_{uuid.uuid4().hex[:12]}"
    loop  = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: _supa_insert_workspace(ws_id, user_id))

    if video_id:
        background_tasks.add_task(analyse_youtube_url, ws_id, url, video_id)
    else:
        background_tasks.add_task(analyse_url, ws_id, url)

    return {"workspaceId": ws_id}


@app.get("/api/workspaces/{ws_id}/status")
async def get_status(ws_id: str):
    row = _supa_get_workspace(ws_id)
    if not row:
        raise HTTPException(404, "Workspace not found")
    resp = {"workspaceId": ws_id, "status": row["status"], "stage": row["stage"]}
    if row.get("error"):
        resp["error"] = row["error"]
    return resp


@app.get("/api/workspaces/{ws_id}")
async def get_workspace(ws_id: str):
    row = _supa_get_workspace(ws_id)
    if not row:
        raise HTTPException(404, "Workspace not found")
    if row["status"] == "error":
        raise HTTPException(500, f"Processing failed: {row.get('error')}")
    if row["status"] != "done":
        raise HTTPException(202, f"Still processing — stage: {row['stage']}")
    return JSONResponse(row["data"])


@app.get("/api/workspaces")
async def list_workspaces(request: Request):
    user_id = request.headers.get("x-user-id") or None
    rows = _supa_list_workspaces(user_id)
    return rows


@app.delete("/api/workspaces/{ws_id}")
async def delete_workspace(ws_id: str):
    if supa:
        supa.table("workspaces").delete().eq("id", ws_id).execute()
    return {"deleted": ws_id}


@app.post("/api/workspaces/{ws_id}/chat")
async def chat_with_workspace(ws_id: str, payload: dict):
    if not client:
        raise HTTPException(500, "GEMINI_API_KEY not configured")

    row = _supa_get_workspace(ws_id)
    if not row:
        raise HTTPException(404, "Workspace not found")
    if row["status"] != "done":
        raise HTTPException(400, "Workspace not ready yet")

    workspace     = row["data"]
    user_message  = payload.get("message", "").strip()
    history       = payload.get("history", [])

    if not user_message:
        raise HTTPException(400, "message is required")

    context = f"""You are an expert tutor who has studied this content thoroughly.

Title: {workspace.get('title', '')}
Summary: {workspace.get('summary', '')}

Key Takeaways:
{chr(10).join(f"- {t}" for t in workspace.get('keyTakeaways', []))}

Chapters:
{chr(10).join(f"- {c['title']}: {c['summary']}" for c in workspace.get('chapters', []))}

Key Concepts:
{chr(10).join(f"- {c['term']}: {c['explanation']}" for c in workspace.get('report', {}).get('concepts', []))}

Answer helpfully and concisely based on this content.
"""

    history_text = "\n".join(
        f"{m['role'].upper()}: {m['content']}"
        for m in history[-10:]
    )
    full_prompt = context + f"\n\nCONVERSATION:\n{history_text}\nUSER: {user_message}\n\nASSISTANT:"

    try:
        loop = asyncio.get_event_loop()
        response = await gemini_generate_with_retry(
            lambda: client.models.generate_content(
                model=GEMINI_LITE_MODEL,
                contents=[full_prompt],
            )
        )
        return {"reply": response.text.strip()}
    except Exception as exc:
        raise HTTPException(500, f"Chat failed: {exc}")


# ---------------------------------------------------------------------------
# Spaced repetition (SM-2)
# ---------------------------------------------------------------------------

RATING_TO_QUALITY = {"again": 0, "hard": 3, "good": 4, "easy": 5}


def _sm2_next_state(quality: int, ease_factor: float, interval_days: int, repetitions: int):
    """Classic SM-2. quality is 0-5 (we map again/hard/good/easy -> 0/3/4/5)."""
    if quality < 3:
        repetitions = 0
        interval_days = 1
    else:
        if repetitions == 0:
            interval_days = 1
        elif repetitions == 1:
            interval_days = 6
        else:
            interval_days = round(interval_days * ease_factor)
        repetitions += 1

    ease_factor = ease_factor + (0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02))
    ease_factor = max(ease_factor, 1.3)

    return ease_factor, interval_days, repetitions


@app.get("/api/review/due")
async def get_due_cards(request: Request, limit: int = 30):
    """Cross-workspace due queue: new (never-reviewed) cards + cards whose
    next_review_at has passed, newest-due-first, capped at `limit`."""
    user_id = request.headers.get("x-user-id") or None
    workspaces = _supa_list_done_workspaces_for_user(user_id)
    ws_ids = [w["id"] for w in workspaces]
    review_rows = _supa_get_review_rows_for_user(user_id, ws_ids)

    now = datetime.now(timezone.utc)
    due, new = [], []

    for ws in workspaces:
        cards = (ws.get("data") or {}).get("flashcards", [])
        for card in cards:
            key = (ws["id"], card["id"])
            row = review_rows.get(key)
            item = {
                "workspaceId": ws["id"],
                "workspaceTitle": ws.get("title") or "Untitled",
                "cardId": card["id"],
                "front": card.get("front", ""),
                "back": card.get("back", ""),
            }
            if row is None:
                new.append(item)
            else:
                next_review = row.get("next_review_at")
                if next_review and datetime.fromisoformat(next_review.replace("Z", "+00:00")) <= now:
                    due.append(item)

    queue = due + new  # reviewing overdue cards before introducing new ones
    return {
        "total_due": len(due),
        "total_new": len(new),
        "cards": queue[:limit],
    }


@app.post("/api/review/{ws_id}/{card_id}")
async def submit_review(ws_id: str, card_id: str, payload: dict, request: Request):
    rating = payload.get("rating")
    if rating not in RATING_TO_QUALITY:
        raise HTTPException(400, "rating must be one of: again, hard, good, easy")

    user_id = request.headers.get("x-user-id") or None
    quality = RATING_TO_QUALITY[rating]

    existing = _supa_get_review_row(user_id, ws_id, card_id)
    ease = existing["ease_factor"] if existing else 2.5
    interval = existing["interval_days"] if existing else 0
    reps = existing["repetitions"] if existing else 0

    new_ease, new_interval, new_reps = _sm2_next_state(quality, ease, interval, reps)
    now = datetime.now(timezone.utc)
    next_review = now + timedelta(days=new_interval)

    row = {
        "user_id": user_id,
        "workspace_id": ws_id,
        "card_id": card_id,
        "card_type": "flashcard",
        "ease_factor": new_ease,
        "interval_days": new_interval,
        "repetitions": new_reps,
        "next_review_at": next_review.isoformat(),
        "last_reviewed_at": now.isoformat(),
    }
    _supa_upsert_review_row(row)

    return {
        "cardId": card_id,
        "nextReviewAt": row["next_review_at"],
        "intervalDays": new_interval,
        "easeFactor": round(new_ease, 2),
    }


@app.get("/api/review/stats")
async def get_review_stats(request: Request):
    """Lightweight due-count for badges, without pulling full card content."""
    user_id = request.headers.get("x-user-id") or None
    workspaces = _supa_list_done_workspaces_for_user(user_id)
    ws_ids = [w["id"] for w in workspaces]
    review_rows = _supa_get_review_rows_for_user(user_id, ws_ids)

    total_cards = sum(len((w.get("data") or {}).get("flashcards", [])) for w in workspaces)
    now = datetime.now(timezone.utc)
    due_count = 0
    for row in review_rows.values():
        next_review = row.get("next_review_at")
        if next_review and datetime.fromisoformat(next_review.replace("Z", "+00:00")) <= now:
            due_count += 1
    new_count = total_cards - len(review_rows)

    return {"due": due_count, "new": max(new_count, 0), "total": total_cards}
