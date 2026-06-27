"""
Lumen – FastAPI Backend
Powered by Google Gemini for transcription + analysis.
SQLite for workspace storage.

YouTube transcripts are fetched server-side using youtube-transcript-api.
yt-dlp is used for non-YouTube generic video URLs.
"""

import os
import uuid
import json
import time
import asyncio
import traceback
from pathlib import Path
from typing import Optional
import re as _re

import aiosqlite
import aiofiles
from fastapi import FastAPI, UploadFile, File, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from dotenv import load_dotenv

from google import genai
from google.genai import types

load_dotenv()

# ── Gemini setup ──────────────────────────────────────────────────────────────
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
client: Optional[genai.Client] = None
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_LITE_MODEL = os.getenv("GEMINI_LITE_MODEL", "gemini-2.5-flash-lite")

# ── Database ──────────────────────────────────────────────────────────────────
DB_PATH    = Path("lumina.db")
UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Lumen Backend", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── DB helpers ────────────────────────────────────────────────────────────────
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS workspaces (
                id          TEXT PRIMARY KEY,
                created_at  TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'processing',
                stage       TEXT NOT NULL DEFAULT 'uploading',
                error       TEXT,
                data        TEXT
            )
        """)
        await db.commit()


@app.on_event("startup")
async def startup():
    await init_db()


async def set_stage(ws_id: str, stage: str, status: str = "processing"):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE workspaces SET stage=?, status=? WHERE id=?",
            (stage, status, ws_id),
        )
        await db.commit()


async def save_workspace(ws_id: str, data: dict):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE workspaces SET data=?, status='done', stage='done' WHERE id=?",
            (json.dumps(data), ws_id),
        )
        await db.commit()


async def save_error(ws_id: str, error: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE workspaces SET error=?, status='error' WHERE id=?",
            (error, ws_id),
        )
        await db.commit()


# ── Gemini helpers ────────────────────────────────────────────────────────────
async def gemini_generate_with_retry(fn, max_retries: int = 4):
    delay = 30
    for attempt in range(max_retries):
        try:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, fn)
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                if attempt < max_retries - 1:
                    print(f"[WARN] 429 rate-limit hit, retrying in {delay}s (attempt {attempt+1}/{max_retries})")
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 120)
                    continue
            raise
    raise RuntimeError("Gemini rate-limit retries exhausted — try again in a few minutes")


ANALYSIS_PROMPT = """
You are an expert educational content analyst. Analyse this video directly.
Your job is to transcribe it and extract rich, structured learning material from it in a single pass.

Return ONLY valid JSON (no markdown, no explanation) matching this exact schema:

{
  "title": "string — concise video title",
  "summary": "string — 2-3 sentence plain-English summary",
  "duration": "string — estimated duration like '12:34'",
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

Rules:
- Generate chapters naturally based on when topics change (minimum 3).
- One slide per chapter, no more no less.
- At least 8 flashcards and 5 quiz questions.
- knowledgeGraph: 6-12 nodes.
- Return ONLY the JSON object.
"""

TRANSCRIPT_PROMPT = """
You are an expert educational content analyst. Analyse this video transcript.
Return ONLY valid JSON (no markdown, no explanation) matching this exact schema:

{
  "title": "string",
  "summary": "string — 2-3 sentence summary",
  "duration": "string — e.g. '12:34', from last transcript timestamp",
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

Rules:
- Chapters: minimum 3, based on natural topic changes.
- One slide per chapter.
- At least 8 flashcards, 5 quiz questions.
- Populate transcript from the timestamped lines provided.
- knowledgeGraph: 6-12 nodes.
- Return ONLY the JSON object.

TRANSCRIPT:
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
        r"/v/([0-9A-Za-z_-]{11})",
    ]:
        m = _re.search(pattern, url)
        if m:
            return m.group(1)
    return None

def _fetch_youtube_transcript(video_id: str) -> str:
    """Fetch YouTube transcript via Supadata API — no IP blocks."""
    import httpx

    api_key = os.getenv("SUPADATA_API_KEY", "")
    if not api_key:
        raise RuntimeError("SUPADATA_API_KEY not configured on server")

    url = f"https://api.supadata.ai/v1/youtube/transcript?videoId={video_id}&lang=en"
    
    with httpx.Client(timeout=30) as client:
        resp = client.get(url, headers={"x-api-key": api_key})
    
    if resp.status_code != 200:
        raise RuntimeError(f"No captions available for this video. Try uploading the file directly.")
    
    data = resp.json()
    chunks = data.get("content", [])
    
    lines = []
    for chunk in chunks:
        seconds = int(chunk.get("offset", 0) / 1000)
        mins, secs = divmod(seconds, 60)
        timestamp = f"{mins}:{secs:02d}"
        text = chunk.get("text", "").strip()
        if text:
            lines.append(f"[{timestamp}] {text}")
    
    return "\n".join(lines)

async def transcribe_and_analyse(ws_id: str, file_path: Path, source_name: str):
    """Full Gemini pipeline for uploaded video files."""
    gemini_file_name: Optional[str] = None
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured on server")

        await set_stage(ws_id, "transcribing")

        mime = _mime_for(file_path)
        print(f"=== GEMINI UPLOAD | ws={ws_id} file={file_path} size={file_path.stat().st_size} ===")

        loop = asyncio.get_event_loop()
        gemini_file = await loop.run_in_executor(
            None,
            lambda: client.files.upload(
                file=str(file_path),
                config=types.UploadFileConfig(mime_type=mime, display_name=source_name),
            ),
        )
        gemini_file_name = gemini_file.name
        print(f"Upload success: {gemini_file_name}")

        while gemini_file.state.name == "PROCESSING":
            await asyncio.sleep(3)
            gemini_file = await loop.run_in_executor(
                None, lambda: client.files.get(name=gemini_file_name)
            )

        if gemini_file.state.name == "FAILED":
            raise RuntimeError("Gemini file processing failed — try re-encoding to H.264 MP4")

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

        workspace_data: dict = json.loads(raw)
        workspace_data["id"]        = ws_id
        workspace_data["createdAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        workspace_data["source"]    = source_name
        if not workspace_data.get("thumbnail"):
            workspace_data["thumbnail"] = ""

        await save_workspace(ws_id, workspace_data)

    except Exception as exc:
        tb = traceback.format_exc()
        print(f"[ERROR] workspace {ws_id}: {exc}\n{tb}")
        await save_error(ws_id, str(exc))
    finally:
        if gemini_file_name and client:
            try:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None, lambda: client.files.delete(name=gemini_file_name)
                )
            except Exception:
                pass
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            pass


async def analyse_youtube_url(ws_id: str, url: str, video_id: str, prefetched_transcript: Optional[str] = None):
    """Process a YouTube URL — uses prefetched transcript or fetches server-side."""
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured on server")

        await set_stage(ws_id, "transcribing")

        if prefetched_transcript and prefetched_transcript.strip():
            transcript_text = prefetched_transcript
            print(f"=== USING PREFETCHED TRANSCRIPT | ws={ws_id} chars={len(transcript_text)} ===")
        else:
            # Fetch server-side — no extension needed
            print(f"=== FETCHING TRANSCRIPT SERVER-SIDE | ws={ws_id} video_id={video_id} ===")
            loop = asyncio.get_event_loop()
            transcript_text = await loop.run_in_executor(
                None, lambda: _fetch_youtube_transcript(video_id)
            )
            print(f"=== TRANSCRIPT FETCHED | ws={ws_id} chars={len(transcript_text)} ===")

        if not transcript_text.strip():
            raise RuntimeError("Transcript is empty — video may have no captions. Try uploading the video file directly.")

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
        workspace_data["thumbnail"] = workspace_data.get("thumbnail") or (
            f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg" if video_id else ""
        )

        await save_workspace(ws_id, workspace_data)

    except Exception as exc:
        tb = traceback.format_exc()
        print(f"[ERROR] youtube workspace {ws_id}: {exc}\n{tb}")
        await save_error(ws_id, str(exc))


def _ydl_download(url: str, opts: dict):
    import yt_dlp
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])


async def analyse_url(ws_id: str, url: str):
    """Download via yt-dlp for non-YouTube URLs, then run Gemini pipeline."""
    try:
        await set_stage(ws_id, "uploading")

        tmp = UPLOAD_DIR / f"{ws_id}.mp4"
        ydl_opts = {
            "format": "bestvideo[ext=mp4][vcodec^=avc]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "outtmpl": str(tmp),
            "quiet": True,
            "no_warnings": True,
            "merge_output_format": "mp4",
        }
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, lambda: _ydl_download(url, ydl_opts))

        if not tmp.exists():
            candidates = list(UPLOAD_DIR.glob(f"{ws_id}.*"))
            if not candidates:
                raise RuntimeError("yt-dlp download produced no file — check the URL is public and ffmpeg is installed")
            tmp = candidates[0]

        await transcribe_and_analyse(ws_id, tmp, url)

    except Exception as exc:
        tb = traceback.format_exc()
        print(f"[ERROR] url workspace {ws_id}: {exc}\n{tb}")
        await save_error(ws_id, str(exc))


# ── Routes ────────────────────────────────────────────────────────────────────



# ── PDF helpers ───────────────────────────────────────────────────────────────

PDF_PROMPT = """
You are an expert educational content analyst. Analyse this PDF document.
Extract rich, structured learning material from it.

Return ONLY valid JSON (no markdown, no explanation) matching this exact schema:

{
  "title": "string",
  "summary": "string — 2-3 sentence summary",
  "duration": "string — estimated reading time like '12 min read'",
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

Rules:
- Treat sections/chapters of the PDF as chapters (minimum 3).
- One slide per chapter.
- At least 8 flashcards and 5 quiz questions.
- For transcript, use page references like "p.1", "p.2" etc.
- Return ONLY the JSON object.
"""


async def analyse_pdf(ws_id: str, file_path: Path, source_name: str):
    """Extract text from PDF using pypdf, then analyse with Gemini Lite — cheap and fast."""
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured on server")

        await set_stage(ws_id, "transcribing")

        # Extract text locally — no file upload needed, much cheaper
        print(f"=== PDF TEXT EXTRACT | ws={ws_id} file={file_path} ===")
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
            raise RuntimeError("Could not extract text from PDF. The file may be scanned/image-only.")

        print(f"=== PDF EXTRACTED | ws={ws_id} chars={len(pdf_text)} pages={pdf_text.count('[Page')} ===")

        # Truncate to ~100k chars to stay within token limits
        if len(pdf_text) > 100_000:
            pdf_text = pdf_text[:100_000] + "\n\n[Document truncated for length]"

        await set_stage(ws_id, "analyzing")

        # Use LITE model — text-only is much cheaper
        analysis_resp = await gemini_generate_with_retry(
            lambda: client.models.generate_content(
                model=GEMINI_LITE_MODEL,
                contents=[PDF_PROMPT + "\n\nDOCUMENT TEXT:\n" + pdf_text],
            )
        )

        await set_stage(ws_id, "structuring")
        raw = analysis_resp.text.strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.rsplit("```", 1)[0].strip()

        workspace_data: dict = json.loads(raw)
        workspace_data["id"]        = ws_id
        workspace_data["createdAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        workspace_data["source"]    = source_name
        if not workspace_data.get("thumbnail"):
            workspace_data["thumbnail"] = ""

        await save_workspace(ws_id, workspace_data)

    except Exception as exc:
        tb = traceback.format_exc()
        print(f"[ERROR] pdf workspace {ws_id}: {exc}\n{tb}")
        await save_error(ws_id, str(exc))
    finally:
        try:
            file_path.unlink(missing_ok=True)
        except Exception:
            pass

@app.get("/health")
async def health():
    return {"status": "ok", "gemini_configured": bool(GEMINI_API_KEY)}


@app.post("/api/workspaces/upload")
async def upload_video(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    if not GEMINI_API_KEY:
        raise HTTPException(500, "GEMINI_API_KEY not configured on server")

    ws_id  = f"ws_{uuid.uuid4().hex[:12]}"
    suffix = Path(file.filename or "video.mp4").suffix or ".mp4"
    dest   = UPLOAD_DIR / f"{ws_id}{suffix}"

    async with aiofiles.open(dest, "wb") as f:
        while chunk := await file.read(1024 * 1024):
            await f.write(chunk)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO workspaces (id, created_at, status, stage) VALUES (?,?,?,?)",
            (ws_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "processing", "uploading"),
        )
        await db.commit()

    # Route to PDF or video pipeline based on file type
    filename = file.filename or "upload"
    if filename.lower().endswith(".pdf") or file.content_type == "application/pdf":
        background_tasks.add_task(analyse_pdf, ws_id, dest, filename)
    else:
        background_tasks.add_task(transcribe_and_analyse, ws_id, dest, filename)
    return {"workspaceId": ws_id}


@app.post("/api/workspaces/url")
async def process_url(
    background_tasks: BackgroundTasks,
    payload: dict,
):
    """Accept a YouTube or video URL and process it.
    If 'transcript' is provided, uses it directly. Otherwise fetches server-side."""
    if not GEMINI_API_KEY:
        raise HTTPException(500, "GEMINI_API_KEY not configured on server")

    url = payload.get("url", "").strip()
    if not url:
        raise HTTPException(400, "url is required")

    transcript: Optional[str] = payload.get("transcript") or None

    ws_id = f"ws_{uuid.uuid4().hex[:12]}"

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO workspaces (id, created_at, status, stage) VALUES (?,?,?,?)",
            (ws_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "processing", "uploading"),
        )
        await db.commit()

    video_id = _extract_youtube_id(url)

    if video_id:
        # YouTube URL — fetch transcript server-side if not provided
        background_tasks.add_task(analyse_youtube_url, ws_id, url, video_id, transcript)
    else:
        # Non-YouTube URL — use yt-dlp
        background_tasks.add_task(analyse_url, ws_id, url)

    return {"workspaceId": ws_id}


@app.get("/api/workspaces/{ws_id}/status")
async def get_status(ws_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT status, stage, error FROM workspaces WHERE id=?", (ws_id,)
        ) as cur:
            row = await cur.fetchone()

    if not row:
        raise HTTPException(404, "Workspace not found")

    status, stage, error = row
    resp = {"workspaceId": ws_id, "status": status, "stage": stage}
    if error:
        resp["error"] = error
    return resp


@app.get("/api/workspaces/{ws_id}")
async def get_workspace(ws_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT status, stage, error, data FROM workspaces WHERE id=?", (ws_id,)
        ) as cur:
            row = await cur.fetchone()

    if not row:
        raise HTTPException(404, "Workspace not found")

    status, stage, error, data = row

    if status == "error":
        raise HTTPException(500, f"Processing failed: {error}")
    if status != "done":
        raise HTTPException(202, f"Still processing — stage: {stage}")

    return JSONResponse(json.loads(data))


@app.get("/api/workspaces")
async def list_workspaces():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, created_at, status, stage, error FROM workspaces ORDER BY created_at DESC"
        ) as cur:
            rows = await cur.fetchall()

    return [
        {"id": r[0], "createdAt": r[1], "status": r[2], "stage": r[3], "error": r[4]}
        for r in rows
    ]




@app.post("/api/workspaces/{ws_id}/chat")
async def chat_with_workspace(ws_id: str, payload: dict):
    """AI chat about a specific workspace."""
    if not client:
        raise HTTPException(500, "GEMINI_API_KEY not configured on server")

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT status, data FROM workspaces WHERE id=?", (ws_id,)
        ) as cur:
            row = await cur.fetchone()

    if not row:
        raise HTTPException(404, "Workspace not found")

    status, data = row
    if status != "done":
        raise HTTPException(400, "Workspace not ready yet")

    workspace = json.loads(data)
    user_message = payload.get("message", "").strip()
    history = payload.get("history", [])

    if not user_message:
        raise HTTPException(400, "message is required")

    # Build context from workspace
    context = f"""You are an expert tutor who has studied this content thoroughly.

Title: {workspace.get('title', '')}
Summary: {workspace.get('summary', '')}

Key Takeaways:
{chr(10).join(f"- {t}" for t in workspace.get('keyTakeaways', []))}

Chapters:
{chr(10).join(f"- {c['title']}: {c['summary']}" for c in workspace.get('chapters', []))}

Key Concepts:
{chr(10).join(f"- {c['term']}: {c['explanation']}" for c in workspace.get('report', {}).get('concepts', []))}

Transcript excerpt:
{chr(10).join(f"[{t['time']}] {t['text']}" for t in workspace.get('transcript', [])[:50])}

Answer the user's question based on this content. Be helpful, clear, and concise.
If asked for examples, use ones from the content when possible.
If asked something not covered in the content, say so honestly.
"""

    # Build message history for Gemini
    gemini_messages = []
    for msg in history[-10:]:  # Last 10 messages for context
        gemini_messages.append(f"{msg['role'].upper()}: {msg['content']}")

    gemini_messages.append(f"USER: {user_message}")

    full_prompt = context + "\n\nCONVERSATION:\n" + "\n".join(gemini_messages) + "\n\nASSISTANT:"

    try:
        loop = asyncio.get_event_loop()
        response = await gemini_generate_with_retry(
            lambda: client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[full_prompt],
            )
        )
        return {"reply": response.text.strip()}
    except Exception as exc:
        raise HTTPException(500, f"Chat failed: {exc}")

@app.delete("/api/workspaces/{ws_id}")
async def delete_workspace(ws_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM workspaces WHERE id=?", (ws_id,))
        await db.commit()
    return {"deleted": ws_id}
