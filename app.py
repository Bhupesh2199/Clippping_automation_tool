import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ==============================================================================
# WORKSPACE & HARDWARE SETUP (Optimized for AMD Ryzen 3 + 8GB RAM / Vega 3)
# ==============================================================================
BASE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = BASE_DIR / "workspace"
TEMP_DIR = WORKSPACE_DIR / "temp"
EXPORTS_DIR = WORKSPACE_DIR / "exports"

for folder in (WORKSPACE_DIR, TEMP_DIR, EXPORTS_DIR):
    folder.mkdir(parents=True, exist_ok=True)

_ENCODER_CACHE: Optional[str] = None


def detect_video_encoder() -> str:
    """Uses AMD Vega GPU hardware encoding (h264_amf) if available, else light CPU fallback."""
    global _ENCODER_CACHE
    if _ENCODER_CACHE:
        return _ENCODER_CACHE

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=128x128:d=0.1",
        "-c:v", "h264_amf", "-quality", "speed", "-f", "null", "-"
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=10)
        if res.returncode == 0:
            _ENCODER_CACHE = "h264_amf"
            return _ENCODER_CACHE
    except Exception:
        pass

    _ENCODER_CACHE = "libx264"
    return _ENCODER_CACHE


def probe_video_info(video_path: Path) -> Tuple[int, int, float]:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-show_entries", "format=duration",
        "-of", "json", str(video_path)
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=15)
    info = json.loads(res.stdout)
    stream = info["streams"][0]
    dur = float(info.get("format", {}).get("duration") or 0.0)
    return int(stream["width"]), int(stream["height"]), dur


# ==============================================================================
# STEP 1: FAST TRANSCRIPT-ONLY VIRAL MOMENT FINDER (NEVER DOWNLOADS FULL STREAM)
# ==============================================================================
HOOK_WORDS = {
    "no way", "what", "wait", "bro", "clip", "insane", "crazy", "clutch",
    "watch", "omg", "oh my god", "holy", "dead", "win", "won", "bruh",
    "listen", "secret", "never", "actually", "literally", "stop", "haha",
    "lmao", "wtf", "yo", "guys", "look", "arre", "bhai", "kya", "abe", "op"
}


def _ts_to_sec(ts: str) -> float:
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    return int(parts[0]) * 60 + float(parts[1])


def _parse_vtt(vtt_path: Path) -> List[Dict[str, Any]]:
    text = vtt_path.read_text(encoding="utf-8", errors="ignore")
    blocks = re.split(r"\n\s*\n", text)
    entries: List[Dict[str, Any]] = []
    last_clean = ""
    pat = re.compile(
        r"(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})"
    )
    for block in blocks:
        m = pat.search(block)
        if not m:
            continue
        start = _ts_to_sec(m.group(1))
        end = _ts_to_sec(m.group(2))
        raw = " ".join(l for l in block.splitlines() if "-->" not in l and not l.strip().isdigit())
        clean = re.sub(r"<[^>]+>", "", raw)
        clean = re.sub(r"\s+", " ", clean).strip()
        if not clean or clean == last_clean:
            continue
        last_clean = clean
        entries.append({"start": start, "end": end, "text": clean})
    return entries


def analyze_stream(url: str, max_clips: int = 8) -> Dict[str, Any]:
    tag = uuid.uuid4().hex[:8]
    sub_prefix = TEMP_DIR / f"sub_{tag}"

    meta_cmd = [sys.executable, "-m", "yt_dlp", "--dump-single-json", "--no-playlist", "--skip-download", url]
    meta_res = subprocess.run(meta_cmd, capture_output=True, text=True, timeout=60)
    title = "YouTube Stream"
    duration = 0
    if meta_res.returncode == 0:
        try:
            meta = json.loads(meta_res.stdout)
            title = meta.get("title", title)
            duration = int(meta.get("duration") or 0)
        except Exception:
            pass

    sub_cmd = [
        sys.executable, "-m", "yt_dlp", "--skip-download", "--no-playlist",
        "--write-subs", "--write-auto-subs",
        "--sub-langs", "en.*,en,hi.*,hi",
        "--sub-format", "vtt",
        "-o", str(sub_prefix), url
    ]
    subprocess.run(sub_cmd, capture_output=True, text=True, timeout=60)

    vtt_files = list(TEMP_DIR.glob(f"sub_{tag}*.vtt"))
    if not vtt_files:
        if duration < 20:
            raise RuntimeError("Could not read stream metadata or captions. Check the URL.")
        step = max(45, duration // max_clips)
        clips = []
        for idx, t in enumerate(range(15, max(16, duration - 40), step)):
            if len(clips) >= max_clips:
                break
            clips.append({
                "id": f"clip_{idx+1}_{uuid.uuid4().hex[:4]}",
                "start": float(t),
                "end": float(min(duration, t + 45)),
                "score": 72,
                "title": f"Segment at {int(t//60):02d}:{int(t%60):02d}",
                "hook": "No auto-captions found on stream — click to preview or use Custom Time."
            })
        return {"title": title, "duration": duration, "clips": clips}

    entries = _parse_vtt(vtt_files[0])
    for f in vtt_files:
        f.unlink(missing_ok=True)

    windows: List[Dict[str, Any]] = []
    i, n = 0, len(entries)
    while i < n:
        w_start = entries[i]["start"]
        texts: List[str] = []
        j = i
        while j < n and (entries[j]["end"] - w_start) < 42.0:
            texts.append(entries[j]["text"])
            j += 1
        w_end = entries[min(j, n - 1)]["end"]
        span = w_end - w_start

        if span >= 18.0:
            full_text = " ".join(texts)
            lower = full_text.lower()
            words = lower.split()
            wps = len(words) / max(span, 1.0)
            kw_hits = sum(1 for kw in HOOK_WORDS if kw in lower)
            punct = full_text.count("!") + full_text.count("?")
            opening_bonus = 12 if any(kw in " ".join(words[:14]) for kw in HOOK_WORDS) else 0
            score = int(min(99, max(58, (wps * 14) + (kw_hits * 7) + (punct * 4) + opening_bonus)))

            windows.append({
                "start": round(max(0.0, w_start - 1.0), 2),
                "end": round(w_end + 1.0, 2),
                "score": score,
                "title": f"Highlight at {int(w_start//60):02d}:{int(w_start%60):02d}",
                "hook": " ".join(full_text.split()[:18]) + "..."
            })

        next_t = w_start + 25.0
        while i < n and entries[i]["start"] < next_t:
            i += 1

    windows.sort(key=lambda x: x["score"], reverse=True)
    selected: List[Dict[str, Any]] = []
    for w in windows:
        if any(not (w["end"] <= s["start"] or w["start"] >= s["end"]) for s in selected):
            continue
        w["id"] = f"clip_{len(selected)+1}_{uuid.uuid4().hex[:4]}"
        selected.append(w)
        if len(selected) >= max_clips:
            break

    return {"title": title, "duration": duration, "clips": selected}


# ==============================================================================
# STEP 2: SECTION-ONLY DOWNLOAD + LOW-RAM WHISPER CAPTIONS
# ==============================================================================

def download_segment(url: str, start: float, end: float, clip_id: str) -> Path:
    out_path = TEMP_DIR / f"{clip_id}.mp4"
    if out_path.exists():
        return out_path

    section = f"*{start:.2f}-{end:.2f}"
    cmd = [
        sys.executable, "-m", "yt_dlp", "--no-playlist",
        "--download-sections", section,
        "--concurrent-fragments", "4",
        "-f", "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        url
    ]
    print(f"\n[ClipEngine] Downloading {section} ...")
    res = subprocess.run(cmd, timeout=180)
    if res.returncode != 0 or not out_path.exists():
        raise RuntimeError("Download failed. Check the Command Prompt window for the exact error.")
    return out_path


def transcribe_low_ram(video_path: Path, model_size: str = "tiny") -> List[Dict[str, Any]]:
    from faster_whisper import WhisperModel

    wav_path = video_path.with_suffix(".wav")
    subprocess.run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        str(wav_path)
    ], check=True, timeout=60)

    words_out: List[Dict[str, Any]] = []
    model = None
    try:
        model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=3)
        segments, _ = model.transcribe(str(wav_path), word_timestamps=True, vad_filter=True)
        for seg in segments:
            if not seg.words:
                continue
            for w in seg.words:
                clean = w.word.strip()
                if clean:
                    words_out.append({
                        "word": clean,
                        "start": round(float(w.start), 3),
                        "end": round(float(w.end), 3)
                    })
    finally:
        del model
        gc.collect()
        wav_path.unlink(missing_ok=True)

    return words_out


# ==============================================================================
# STEP 3: SEAM SUBTITLES (.ASS) & PIXEL-EXACT SPLIT-SCREEN FFMPEG RENDERER
# ==============================================================================
def _ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def write_seam_ass(words: List[Dict[str, Any]], ass_path: Path, seam_y: int) -> None:
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial Black,74,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,2,5,40,40,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for i in range(0, len(words), 3):
        chunk = words[i:i + 3]
        for active_idx, aw in enumerate(chunk):
            st = _ass_time(aw["start"])
            et = _ass_time(max(aw["end"], aw["start"] + 0.08))
            parts = []
            for idx, w in enumerate(chunk):
                txt = w["word"].upper().replace("{", "").replace("}", "")
                if idx == active_idx:
                    parts.append(r"{\c&H0053A8D4&\fscx110\fscy110}" + txt + r"{\c&H00FFFFFF&\fscx100\fscy100}")
                else:
                    parts.append(txt)
            dialogue = f"{{\\an5\\pos(540,{seam_y})}}" + " ".join(parts)
            lines.append(f"Dialogue: 0,{st},{et},Default,,0,0,0,,{dialogue}\n")

    ass_path.write_text("".join(lines), encoding="utf-8")


def compute_crop(src_w: int, src_h: int, out_w: int, out_h: int, zoom: float, pan_x: float, pan_y: float) -> Tuple[int, int, int, int]:
    """Identical math to the browser canvas preview for 100% WYSIWYG export."""
    zoom = max(1.0, min(5.0, float(zoom)))
    pan_x = max(0.0, min(1.0, float(pan_x)))
    pan_y = max(0.0, min(1.0, float(pan_y)))

    box_ar = out_w / out_h
    src_ar = src_w / src_h

    if src_ar > box_ar:
        base_h = float(src_h)
        base_w = base_h * box_ar
    else:
        base_w = float(src_w)
        base_h = base_w / box_ar

    crop_w = max(2, int(base_w / zoom) & ~1)
    crop_h = max(2, int(base_h / zoom) & ~1)
    crop_w = min(crop_w, src_w & ~1)
    crop_h = min(crop_h, src_h & ~1)

    x = int(max(0, src_w - crop_w) * pan_x)
    y = int(max(0, src_h - crop_h) * pan_y)
    return crop_w, crop_h, x, y


def render_reel(
    clip_path: Path,
    output_path: Path,
    split_ratio: float,
    facecam: Dict[str, float],
    gameplay: Dict[str, float],
    words: List[Dict[str, Any]],
    trim_start: float,
    trim_end: Optional[float],
    fps: int,
    progress_cb: Callable[[int, str], None]
) -> Path:
    progress_cb(15, "Reading source video dimensions...")
    src_w, src_h, _ = probe_video_info(clip_path)
    out_w, out_h = 1080, 1920

    split_ratio = max(0.25, min(0.65, float(split_ratio)))
    top_h = int(out_h * split_ratio) & ~1
    bot_h = out_h - top_h

    fc_w, fc_h, fc_x, fc_y = compute_crop(src_w, src_h, out_w, top_h, facecam["zoom"], facecam["pan_x"], facecam["pan_y"])
    gp_w, gp_h, gp_x, gp_y = compute_crop(src_w, src_h, out_w, bot_h, gameplay["zoom"], gameplay["pan_x"], gameplay["pan_y"])

    shifted = []
    for w in words:
        if not w.get("word", "").strip():
            continue
        ws = w["start"] - trim_start
        we = w["end"] - trim_start
        if we <= 0:
            continue
        if trim_end is not None and w["start"] >= trim_end:
            continue
        shifted.append({"word": w["word"].strip(), "start": max(0.0, ws), "end": max(0.05, we)})

    ass_name = f"subs_{uuid.uuid4().hex[:8]}.ass"
    ass_path = TEMP_DIR / ass_name
    if shifted:
        write_seam_ass(shifted, ass_path, seam_y=top_h)

    filters = [
        "[0:v]split=2[vf][vg]",
        f"[vf]crop={fc_w}:{fc_h}:{fc_x}:{fc_y},scale={out_w}:{top_h}:flags=bilinear[top]",
        f"[vg]crop={gp_w}:{gp_h}:{gp_x}:{gp_y},scale={out_w}:{bot_h}:flags=bilinear[bot]",
        "[top][bot]vstack=inputs=2[stacked]",
        f"[stacked]ass={ass_name}[vout]" if shifted else "[stacked]null[vout]"
    ]

    encoder = detect_video_encoder()
    progress_cb(45, f"Rendering 1080x1920 Reel ({encoder})...")

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if trim_start > 0:
        cmd += ["-ss", f"{trim_start:.2f}"]
    if trim_end is not None and trim_end > trim_start:
        cmd += ["-to", f"{trim_end:.2f}"]

    cmd += [
        "-i", str(clip_path.resolve()),
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", "0:a?",
        "-r", str(60 if fps == 60 else 30)
    ]

    if encoder == "h264_amf":
        cmd += ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "22", "-qp_p", "22"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "superfast", "-crf", "22", "-threads", "2"]

    cmd += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(output_path.resolve())]

    try:
        res = subprocess.run(cmd, cwd=str(TEMP_DIR), capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {res.stderr[-450:]}")
    finally:
        ass_path.unlink(missing_ok=True)

    progress_cb(100, "Reel exported successfully!")
    return output_path


# ==============================================================================
# FASTAPI SERVER + SINGLE-JOB QUEUE (PREVENTS RAM SPIKES / CRASHES)
# ==============================================================================
app = FastAPI(title="Single-File Reel Clipper")
app.mount("/temp", StaticFiles(directory=str(TEMP_DIR)), name="temp")
app.mount("/exports", StaticFiles(directory=str(EXPORTS_DIR)), name="exports")

JOBS: Dict[str, Dict[str, Any]] = {}
JOB_QUEUE: "queue.Queue[Tuple[str, Callable]]" = queue.Queue()


def _worker() -> None:
    while True:
        jid, fn = JOB_QUEUE.get()
        try:
            JOBS[jid]["status"] = "running"
            JOBS[jid]["result"] = fn(jid)
            JOBS[jid]["status"] = "completed"
            JOBS[jid]["progress"] = 100
        except Exception as exc:
            JOBS[jid]["status"] = "failed"
            JOBS[jid]["error"] = str(exc)
        finally:
            JOB_QUEUE.task_done()


threading.Thread(target=_worker, daemon=True).start()


def enqueue(fn: Callable) -> str:
    jid = uuid.uuid4().hex[:10]
    JOBS[jid] = {"id": jid, "status": "queued", "progress": 5, "message": "Queued...", "result": None, "error": None}
    JOB_QUEUE.put((jid, fn))
    return jid


def set_prog(jid: str, pct: int, msg: str) -> None:
    if jid in JOBS:
        JOBS[jid]["progress"] = pct
        JOBS[jid]["message"] = msg


class AnalyzeReq(BaseModel):
    url: str


class PrepareReq(BaseModel):
    url: str
    clip_id: str
    start: float
    end: float
    whisper_model: str = Field(default="tiny", pattern="^(tiny|base)$")


class CropBox(BaseModel):
    zoom: float = 1.5
    pan_x: float = 0.5
    pan_y: float = 0.5


class WordItem(BaseModel):
    word: str
    start: float
    end: float


class RenderReq(BaseModel):
    clip_id: str
    split_ratio: float = 0.40
    facecam: CropBox
    gameplay: CropBox
    words: List[WordItem] = []
    trim_start: float = 0.0
    trim_end: Optional[float] = None
    fps: int = 30


@app.get("/api/health")
def api_health():
    return {"status": "ok", "encoder": detect_video_encoder()}


@app.post("/api/analyze")
def api_analyze(req: AnalyzeReq):
    def task(jid: str):
        set_prog(jid, 25, "Scanning stream transcript (zero video download)...")
        return analyze_stream(req.url)
    return {"job_id": enqueue(task)}


@app.post("/api/prepare")
def api_prepare(req: PrepareReq):
    def task(jid: str):
        set_prog(jid, 20, "Downloading only this short clip...")
        path = download_segment(req.url, req.start, req.end, req.clip_id)
        set_prog(jid, 60, f"Generating captions ({req.whisper_model} model, first run downloads ~75MB)...")
        words = transcribe_low_ram(path, req.whisper_model)
        w, h, dur = probe_video_info(path)
        return {"clip_id": req.clip_id, "video_url": f"/temp/{path.name}", "words": words, "width": w, "height": h, "duration": dur}
    return {"job_id": enqueue(task)}


@app.post("/api/render")
def api_render(req: RenderReq):
    clip_path = TEMP_DIR / f"{req.clip_id}.mp4"
    if not clip_path.exists():
        raise HTTPException(status_code=404, detail="Clip file missing. Please reload the clip.")

    def task(jid: str):
        out_name = f"reel_{req.clip_id}_{uuid.uuid4().hex[:5]}.mp4"
        out_path = EXPORTS_DIR / out_name
        render_reel(
            clip_path=clip_path,
            output_path=out_path,
            split_ratio=req.split_ratio,
            facecam=req.facecam.model_dump(),
            gameplay=req.gameplay.model_dump(),
            words=[w.model_dump() for w in req.words],
            trim_start=req.trim_start,
            trim_end=req.trim_end,
            fps=req.fps,
            progress_cb=lambda p, m: set_prog(jid, p, m)
        )
        return {"download_url": f"/exports/{out_name}", "filename": out_name}
    return {"job_id": enqueue(task)}


@app.post("/api/cleanup")
def api_cleanup():
    removed = 0
    for f in TEMP_DIR.glob("*"):
        try:
            f.unlink()
            removed += 1
        except Exception:
            pass
    return {"removed": removed}


@app.get("/api/jobs/{jid}")
def api_job(jid: str):
    if jid not in JOBS:
        raise HTTPException(status_code=404, detail="Job not found")
    return JOBS[jid]


# ==============================================================================
# EMBEDDED DARK-MODE UI (SINGLE-CANVAS INTERACTIVE EDITOR — ZERO BUILD STEP)
# ==============================================================================
HTML_UI = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>ClipEngine Studio</title>
<style>
  :root {
    --bg: #0b0b0d;
    --panel: #131317;
    --panel-2: #1a1a20;
    --border: #26262f;
    --text: #f3f3f5;
    --muted: #8e8e9c;
    --accent: #d4a853;
    --accent-hover: #e2ba6a;
    --danger: #e05252;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; }
  body { background: var(--bg); color: var(--text); min-height: 100vh; }
  header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 24px; border-bottom: 1px solid var(--border); background: var(--panel);
  }
  .brand { font-size: 16px; font-weight: 700; letter-spacing: 0.6px; }
  .brand span { color: var(--accent); }
  .badge { font-size: 12px; color: var(--muted); background: var(--panel-2); border: 1px solid var(--border); padding: 4px 10px; border-radius: 99px; }

  .container { max-width: 1180px; margin: 0 auto; padding: 24px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }
  .row { display: flex; gap: 12px; align-items: center; }
  .col { display: flex; flex-direction: column; gap: 12px; }

  input[type="text"], input[type="number"], select {
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 12px; font-size: 14px; outline: none;
  }
  input:focus { border-color: var(--accent); }
  .grow { flex: 1; }

  button {
    background: var(--accent); color: #111; font-weight: 600; border: none;
    border-radius: 8px; padding: 10px 16px; font-size: 14px; cursor: pointer; transition: 0.15s;
  }
  button:hover { background: var(--accent-hover); }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.secondary { background: var(--panel-2); color: var(--text); border: 1px solid var(--border); }
  button.secondary:hover { border-color: var(--accent); }

  .status-bar {
    margin-top: 14px; display: none; background: var(--panel-2);
    border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px;
  }
  .prog-track { height: 6px; background: #26262f; border-radius: 99px; margin-top: 8px; overflow: hidden; }
  .prog-fill { height: 100%; width: 0%; background: var(--accent); transition: width 0.25s; }

  .clips-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 14px; margin-top: 18px; }
  .clip-card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 15px; display: flex; flex-direction: column; justify-content: space-between; gap: 10px;
  }
  .clip-card:hover { border-color: var(--accent); }
  .clip-top { display: flex; justify-content: space-between; align-items: center; }
  .score { color: var(--accent); font-weight: 700; font-size: 13px; }
  .time-tag { font-size: 12px; color: var(--muted); }
  .hook-text { font-size: 13px; color: #c7c7d1; line-height: 1.45; }

  /* Editor Layout */
  #editorView { display: none; margin-top: 20px; }
  .editor-grid { display: grid; grid-template-columns: 390px 1fr; gap: 22px; align-items: start; }
  @media (max-width: 900px) { .editor-grid { grid-template-columns: 1fr; } }

  .canvas-wrap {
    display: flex; flex-direction: column; align-items: center; gap: 10px;
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px;
  }
  #previewCanvas {
    width: 342px; height: 608px; background: #000; border-radius: 10px;
    border: 1px solid var(--border); cursor: grab; touch-action: none; display: block;
  }
  #previewCanvas:active { cursor: grabbing; }
  .hint { font-size: 12px; color: var(--muted); text-align: center; }

  .control-group { margin-bottom: 16px; padding-bottom: 16px; border-bottom: 1px solid var(--border); }
  .control-group:last-child { border-bottom: none; margin-bottom: 0; padding-bottom: 0; }
  .label-row { display: flex; justify-content: space-between; font-size: 13px; color: var(--muted); margin-bottom: 6px; }
  .label-row b { color: var(--text); }
  input[type="range"] { width: 100%; accent-color: var(--accent); cursor: pointer; }

  .words-box {
    max-height: 185px; overflow-y: auto; display: flex; flex-wrap: wrap; gap: 6px;
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px;
  }
  .word-chip {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 7px; font-size: 13px; width: auto; min-width: 44px; max-width: 130px;
  }
  .word-chip:focus { border-color: var(--accent); }

  .export-done {
    margin-top: 14px; padding: 14px; border-radius: 8px; display: none;
    background: #171e17; border: 1px solid #2e5430; align-items: center; justify-content: space-between;
  }
  .export-done a {
    background: var(--accent); color: #111; text-decoration: none;
    padding: 8px 14px; border-radius: 7px; font-weight: 700; font-size: 13px;
  }
</style>
</head>
<body>

<header>
  <div class="brand">CLIP<span>ENGINE</span> STUDIO</div>
  <div class="row">
    <span class="badge" id="encoderBadge">Checking GPU...</span>
    <button class="secondary" style="padding:6px 12px; font-size:12px;" onclick="cleanupTemp()">Free Temp Disk</button>
  </div>
</header>

<div class="container">
  <!-- STEP 1: PASTE STREAM LINK -->
  <div class="card">
    <div class="row" style="flex-wrap:wrap;">
      <input type="text" id="urlInput" class="grow" placeholder="Paste YouTube livestream or video link here..." />
      <button id="analyzeBtn" onclick="startAnalyze()">Find Best Moments</button>
    </div>

    <div class="row" style="margin-top:12px; flex-wrap:wrap; font-size:13px; color:var(--muted);">
      <span>Or clip custom timestamps (seconds):</span>
      <input type="number" id="customStart" placeholder="Start (e.g. 120)" style="width:130px; padding:7px 10px;" />
      <input type="number" id="customEnd" placeholder="End (e.g. 165)" style="width:130px; padding:7px 10px;" />
      <button class="secondary" style="padding:7px 12px; font-size:13px;" onclick="openCustomClip()">Open Custom Clip</button>
    </div>

    <div class="status-bar" id="statusBar">
      <div class="row" style="justify-content:space-between; font-size:13px;">
        <span id="statusMsg">Working...</span>
        <span id="statusPct">0%</span>
      </div>
      <div class="prog-track"><div class="prog-fill" id="progFill"></div></div>
    </div>
  </div>

  <!-- DETECTED CLIPS LIST -->
  <div id="clipsSection" style="display:none; margin-top:20px;">
    <div class="row" style="justify-content:space-between;">
      <h3 id="streamTitle" style="font-size:16px; font-weight:600;">Detected Moments</h3>
      <span style="font-size:12px; color:var(--muted);">Click any card to open the Split-Screen Editor</span>
    </div>
    <div class="clips-grid" id="clipsGrid"></div>
  </div>

  <!-- INTERACTIVE SPLIT-SCREEN EDITOR -->
  <div id="editorView">
    <div class="row" style="justify-content:space-between; margin-bottom:14px;">
      <h3 style="font-size:17px;">Split-Screen Reel Editor <span style="color:var(--muted); font-size:13px; font-weight:400;">(9:16 WYSIWYG)</span></h3>
      <button class="secondary" onclick="closeEditor()">← Back to Moments</button>
    </div>

    <div class="editor-grid">
      <!-- LEFT: LIVE 9:16 CANVAS -->
      <div class="canvas-wrap">
        <canvas id="previewCanvas" width="360" height="640"></canvas>
        <div class="hint">Drag top box = align <b>Facecam</b> &nbsp;|&nbsp; Drag bottom box = align <b>Gameplay</b><br/>Scroll mouse wheel over either box to zoom.</div>

        <div class="row" style="width:100%;">
          <button id="playBtn" onclick="togglePlay()" style="width:92px;">Play</button>
          <input type="range" id="seekBar" min="0" max="10" step="0.05" value="0" oninput="seekVideo(this.value)" />
          <span id="timeDisplay" style="font-size:12px; color:var(--muted); min-width:74px; text-align:right;">0.0 / 0.0s</span>
        </div>
      </div>

      <!-- RIGHT: CONTROLS -->
      <div class="card">
        <div class="control-group">
          <div class="label-row"><b>Split Height (Facecam / Gameplay)</b> <span id="splitVal">40% / 60%</span></div>
          <input type="range" id="splitSlider" min="0.25" max="0.65" step="0.01" value="0.40" oninput="updateSplit(this.value)" />
        </div>

        <div class="control-group">
          <div class="label-row"><b>Top Box: Streamer Facecam Zoom</b> <span id="fcZoomVal">2.2x</span></div>
          <input type="range" id="fcZoom" min="1.0" max="5.0" step="0.05" value="2.2" oninput="updateZoom('facecam', this.value)" />
          <div class="row" style="margin-top:8px;">
            <button class="secondary" style="padding:5px 10px; font-size:12px;" onclick="presetFacecam('tl')">Top-Left</button>
            <button class="secondary" style="padding:5px 10px; font-size:12px;" onclick="presetFacecam('tr')">Top-Right</button>
            <button class="secondary" style="padding:5px 10px; font-size:12px;" onclick="presetFacecam('bl')">Bottom-Left</button>
            <button class="secondary" style="padding:5px 10px; font-size:12px;" onclick="presetFacecam('br')">Bottom-Right</button>
          </div>
        </div>

        <div class="control-group">
          <div class="label-row"><b>Bottom Box: Gameplay Zoom</b> <span id="gpZoomVal">1.2x</span></div>
          <input type="range" id="gpZoom" min="1.0" max="5.0" step="0.05" value="1.2" oninput="updateZoom('gameplay', this.value)" />
        </div>

        <div class="control-group">
          <div class="label-row"><b>Trim Clip (seconds)</b></div>
          <div class="row">
            <label style="font-size:12px; color:var(--muted);">Start</label>
            <input type="number" id="trimStart" step="0.1" value="0" style="width:90px; padding:6px 8px;" onchange="updateTrim()" />
            <button class="secondary" style="padding:6px 10px; font-size:12px;" onclick="markTrim('start')">Set Here</button>
            <label style="font-size:12px; color:var(--muted); margin-left:8px;">End</label>
            <input type="number" id="trimEnd" step="0.1" value="30" style="width:90px; padding:6px 8px;" onchange="updateTrim()" />
            <button class="secondary" style="padding:6px 10px; font-size:12px;" onclick="markTrim('end')">Set Here</button>
          </div>
        </div>

        <div class="control-group">
          <div class="label-row"><b>Editable Captions (click word to jump, clear to remove)</b></div>
          <div class="words-box" id="wordsBox"></div>
        </div>

        <div class="row" style="justify-content:space-between; flex-wrap:wrap;">
          <div class="row">
            <label style="font-size:13px; color:var(--muted);">FPS:</label>
            <select id="fpsSelect" style="padding:8px 10px;">
              <option value="30" selected>30 FPS (Fastest)</option>
              <option value="60">60 FPS (Smooth)</option>
            </select>
          </div>
          <button id="exportBtn" onclick="exportReel()" style="padding:12px 24px;">Export 1080x1920 Reel</button>
        </div>

        <div class="export-done" id="exportDone">
          <span style="font-size:13px; color:#b8f0bc;" id="exportMsg">Reel Ready!</span>
          <a id="downloadLink" href="#" download>Download MP4</a>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- Single hidden video element to keep RAM ultra low -->
<video id="srcVideo" style="display:none;" preload="auto" playsinline></video>

<script>
const state = {
  url: "",
  clipId: null,
  srcW: 1920,
  srcH: 1080,
  duration: 0,
  splitRatio: 0.40,
  facecam: { zoom: 2.2, pan_x: 0.05, pan_y: 0.05 },
  gameplay: { zoom: 1.2, pan_x: 0.5, pan_y: 0.5 },
  trimStart: 0,
  trimEnd: 30,
  words: [],
  dragging: null,
  lastX: 0,
  lastY: 0,
  rafId: null
};

const video = document.getElementById("srcVideo");
const canvas = document.getElementById("previewCanvas");
const ctx = canvas.getContext("2d");

fetch("/api/health").then(r => r.json()).then(d => {
  document.getElementById("encoderBadge").textContent =
    d.encoder === "h264_amf" ? "AMD GPU Ready (h264_amf)" : "CPU Light Mode (libx264)";
}).catch(() => {});

function showStatus(msg, pct) {
  const bar = document.getElementById("statusBar");
  bar.style.display = "block";
  document.getElementById("statusMsg").textContent = msg;
  document.getElementById("statusPct").textContent = `${pct}%`;
  document.getElementById("progFill").style.width = `${pct}%`;
}

function hideStatus() {
  document.getElementById("statusBar").style.display = "none";
}

async function pollJob(jobId) {
  while (true) {
    const res = await fetch(`/api/jobs/${jobId}`);
    const job = await res.json();
    showStatus(job.message || job.status, job.progress || 10);
    if (job.status === "completed") return job.result;
    if (job.status === "failed") throw new Error(job.error || "Job failed");
    await new Promise(r => setTimeout(r, 900));
  }
}

async function startAnalyze() {
  const url = document.getElementById("urlInput").value.trim();
  if (!url) return alert("Please paste a YouTube link first.");
  state.url = url;
  document.getElementById("analyzeBtn").disabled = true;
  document.getElementById("editorView").style.display = "none";

  try {
    showStatus("Starting stream analysis...", 10);
    const res = await fetch("/api/analyze", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url })
    });
    const { job_id } = await res.json();
    const data = await pollJob(job_id);
    renderClipCards(data);
    hideStatus();
  } catch (err) {
    alert("Error: " + err.message);
    hideStatus();
  } finally {
    document.getElementById("analyzeBtn").disabled = false;
  }
}

function renderClipCards(data) {
  document.getElementById("streamTitle").textContent = `${data.title} (${data.clips.length} Moments)`;
  const grid = document.getElementById("clipsGrid");
  grid.innerHTML = "";
  data.clips.forEach(c => {
    const div = document.createElement("div");
    div.className = "clip-card";
    div.innerHTML = `
      <div>
        <div class="clip-top">
          <span class="score">Viral Score: ${c.score}/100</span>
          <span class="time-tag">${fmtTime(c.start)} – ${fmtTime(c.end)}</span>
        </div>
        <div style="font-weight:600; margin:6px 0 4px;">${c.title}</div>
        <div class="hook-text">${c.hook}</div>
      </div>
      <button onclick="prepareClip('${c.id}', ${c.start}, ${c.end})">Edit & Align Reel</button>
    `;
    grid.appendChild(div);
  });
  document.getElementById("clipsSection").style.display = "block";
}

function fmtTime(sec) {
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function openCustomClip() {
  const url = document.getElementById("urlInput").value.trim();
  const s = parseFloat(document.getElementById("customStart").value);
  const e = parseFloat(document.getElementById("customEnd").value);
  if (!url || isNaN(s) || isNaN(e) || e <= s) return alert("Enter a valid URL and Start/End seconds.");
  state.url = url;
  prepareClip("custom_" + Math.floor(s) + "_" + Math.floor(e), s, e);
}

async function prepareClip(clipId, start, end) {
  try {
    document.getElementById("exportDone").style.display = "none";
    showStatus("Downloading short clip & creating captions...", 10);
    const res = await fetch("/api/prepare", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: state.url, clip_id: clipId, start, end, whisper_model: "tiny" })
    });
    const { job_id } = await res.json();
    const data = await pollJob(job_id);
    hideStatus();

    state.clipId = data.clip_id;
    state.srcW = data.width || 1920;
    state.srcH = data.height || 1080;
    state.duration = data.duration || (end - start);
    state.trimStart = 0;
    state.trimEnd = Number(state.duration.toFixed(1));
    state.words = data.words || [];

    document.getElementById("trimStart").value = state.trimStart;
    document.getElementById("trimEnd").value = state.trimEnd;
    document.getElementById("seekBar").max = state.duration;
    document.getElementById("seekBar").value = 0;

    buildWordChips();
    document.getElementById("clipsSection").style.display = "none";
    document.getElementById("editorView").style.display = "block";

    video.src = data.video_url + "?t=" + Date.now();
    video.load();
    video.onloadeddata = () => {
      video.currentTime = 0.05;
      setTimeout(renderFrame, 120);
    };
  } catch (err) {
    alert("Error loading clip: " + err.message);
    hideStatus();
  }
}

function closeEditor() {
  video.pause();
  document.getElementById("playBtn").textContent = "Play";
  document.getElementById("editorView").style.display = "none";
  document.getElementById("clipsSection").style.display = "block";
}

function buildWordChips() {
  const box = document.getElementById("wordsBox");
  box.innerHTML = "";
  if (!state.words.length) {
    box.innerHTML = `<span style="font-size:12px; color:var(--muted);">No speech detected in this clip.</span>`;
    return;
  }
  state.words.forEach((w, idx) => {
    const inp = document.createElement("input");
    inp.className = "word-chip";
    inp.value = w.word;
    inp.title = `${w.start}s – ${w.end}s`;
    inp.size = Math.max(3, w.word.length + 1);
    inp.oninput = (e) => {
      state.words[idx].word = e.target.value;
      inp.size = Math.max(3, e.target.value.length + 1);
      renderFrame();
    };
    inp.onclick = () => {
      video.currentTime = w.start + 0.01;
      setTimeout(renderFrame, 60);
    };
    box.appendChild(inp);
  });
}

// Identical crop math to backend Python compute_crop()
function computeCrop(srcW, srcH, outW, outH, zoom, panX, panY) {
  zoom = Math.max(1.0, Math.min(5.0, zoom));
  panX = Math.max(0.0, Math.min(1.0, panX));
  panY = Math.max(0.0, Math.min(1.0, panY));
  const boxAr = outW / outH;
  const srcAr = srcW / srcH;
  let baseW, baseH;
  if (srcAr > boxAr) { baseH = srcH; baseW = baseH * boxAr; }
  else { baseW = srcW; baseH = baseW / boxAr; }

  let cropW = Math.max(2, Math.floor(baseW / zoom) & ~1);
  let cropH = Math.max(2, Math.floor(baseH / zoom) & ~1);
  cropW = Math.min(cropW, srcW & ~1);
  cropH = Math.min(cropH, srcH & ~1);

  const maxX = Math.max(0, srcW - cropW);
  const maxY = Math.max(0, srcH - cropH);
  return { cropW, cropH, x: Math.floor(maxX * panX), y: Math.floor(maxY * panY), maxX, maxY };
}

function renderFrame() {
  const cw = canvas.width, ch = canvas.height;
  const topH = Math.floor(ch * state.splitRatio);
  const botH = ch - topH;

  ctx.fillStyle = "#000";
  ctx.fillRect(0, 0, cw, ch);

  if (video.readyState >= 2) {
    const vw = video.videoWidth || state.srcW;
    const vh = video.videoHeight || state.srcH;

    // Top: Facecam
    const fc = computeCrop(vw, vh, cw, topH, state.facecam.zoom, state.facecam.pan_x, state.facecam.pan_y);
    ctx.drawImage(video, fc.x, fc.y, fc.cropW, fc.cropH, 0, 0, cw, topH);

    // Bottom: Gameplay
    const gp = computeCrop(vw, vh, cw, botH, state.gameplay.zoom, state.gameplay.pan_x, state.gameplay.pan_y);
    ctx.drawImage(video, gp.x, gp.y, gp.cropW, gp.cropH, 0, topH, cw, botH);
  }

  // Subtle seam guide line (preview only)
  ctx.strokeStyle = "rgba(212, 168, 83, 0.55)";
  ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.moveTo(0, topH); ctx.lineTo(cw, topH); ctx.stroke();

  // Preview labels
  ctx.font = "600 10px sans-serif";
  ctx.fillStyle = "rgba(0,0,0,0.55)";
  ctx.fillRect(8, 8, 68, 18); ctx.fillRect(8, topH + 8, 76, 18);
  ctx.fillStyle = "#d4a853";
  ctx.fillText("FACECAM", 16, 20); ctx.fillText("GAMEPLAY", 16, topH + 20);

  // Live active-word highlighted subtitle on seam
  const t = video.currentTime;
  const activeWords = state.words.filter(w => w.word && w.word.trim());
  for (let i = 0; i < activeWords.length; i += 3) {
    const chunk = activeWords.slice(i, i + 3);
    const activeIdx = chunk.findIndex(w => t >= w.start && t <= w.end + 0.12);
    if (activeIdx !== -1) {
      ctx.font = "900 24px 'Arial Black', Impact, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      const wordsTxt = chunk.map(w => w.word.toUpperCase());
      const fullStr = wordsTxt.join(" ");
      let xCursor = cw / 2 - ctx.measureText(fullStr).width / 2;

      wordsTxt.forEach((wt, idx) => {
        const wWidth = ctx.measureText(wt).width;
        const cx = xCursor + wWidth / 2;
        ctx.lineWidth = 5;
        ctx.strokeStyle = "#000";
        ctx.strokeText(wt, cx, topH);
        ctx.fillStyle = idx === activeIdx ? "#d4a853" : "#ffffff";
        ctx.fillText(wt, cx, topH);
        xCursor += wWidth + ctx.measureText(" ").width;
      });
      break;
    }
  }

  document.getElementById("seekBar").value = video.currentTime;
  document.getElementById("timeDisplay").textContent = `${video.currentTime.toFixed(1)} / ${state.duration.toFixed(1)}s`;
}

function loop() {
  if (!video.paused && !video.ended) {
    if (video.currentTime >= state.trimEnd) video.currentTime = state.trimStart;
    renderFrame();
    state.rafId = requestAnimationFrame(loop);
  }
}

function togglePlay() {
  if (video.paused) {
    if (video.currentTime < state.trimStart || video.currentTime >= state.trimEnd) {
      video.currentTime = state.trimStart;
    }
    video.play();
    document.getElementById("playBtn").textContent = "Pause";
    loop();
  } else {
    video.pause();
    document.getElementById("playBtn").textContent = "Play";
    cancelAnimationFrame(state.rafId);
  }
}

function seekVideo(val) {
  video.currentTime = parseFloat(val);
  renderFrame();
}

// Mouse / Touch Drag-to-Pan & Scroll-to-Zoom on Canvas
canvas.addEventListener("pointerdown", (e) => {
  const rect = canvas.getBoundingClientRect();
  const cy = (e.clientY - rect.top) * (canvas.height / rect.height);
  state.dragging = cy < canvas.height * state.splitRatio ? "facecam" : "gameplay";
  state.lastX = e.clientX;
  state.lastY = e.clientY;
  canvas.setPointerCapture(e.pointerId);
});

canvas.addEventListener("pointermove", (e) => {
  if (!state.dragging) return;
  const rect = canvas.getBoundingClientRect();
  const dx = (e.clientX - state.lastX) * (canvas.width / rect.width);
  const dy = (e.clientY - state.lastY) * (canvas.height / rect.height);
  state.lastX = e.clientX;
  state.lastY = e.clientY;

  const box = state[state.dragging];
  const topH = Math.floor(canvas.height * state.splitRatio);
  const boxH = state.dragging === "facecam" ? topH : (canvas.height - topH);
  const vw = video.videoWidth || state.srcW;
  const vh = video.videoHeight || state.srcH;
  const c = computeCrop(vw, vh, canvas.width, boxH, box.zoom, box.pan_x, box.pan_y);

  if (c.maxX > 0) box.pan_x = Math.max(0, Math.min(1, box.pan_x - (dx * (c.cropW / canvas.width)) / c.maxX));
  if (c.maxY > 0) box.pan_y = Math.max(0, Math.min(1, box.pan_y - (dy * (c.cropH / boxH)) / c.maxY));
  renderFrame();
});

canvas.addEventListener("pointerup", () => { state.dragging = null; });

canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const cy = (e.clientY - rect.top) * (canvas.height / rect.height);
  const target = cy < canvas.height * state.splitRatio ? "facecam" : "gameplay";
  const nextZoom = Math.max(1.0, Math.min(5.0, state[target].zoom + (e.deltaY < 0 ? 0.12 : -0.12)));
  updateZoom(target, nextZoom.toFixed(2));
}, { passive: false });

function updateSplit(val) {
  state.splitRatio = parseFloat(val);
  const topPct = Math.round(state.splitRatio * 100);
  document.getElementById("splitVal").textContent = `${topPct}% / ${100 - topPct}%`;
  renderFrame();
}

function updateZoom(target, val) {
  const z = parseFloat(val);
  state[target].zoom = z;
  if (target === "facecam") {
    document.getElementById("fcZoom").value = z;
    document.getElementById("fcZoomVal").textContent = `${z.toFixed(2)}x`;
  } else {
    document.getElementById("gpZoom").value = z;
    document.getElementById("gpZoomVal").textContent = `${z.toFixed(2)}x`;
  }
  renderFrame();
}

function presetFacecam(corner) {
  const map = { tl: [0.02, 0.02], tr: [0.98, 0.02], bl: [0.02, 0.98], br: [0.98, 0.98] };
  state.facecam.pan_x = map[corner][0];
  state.facecam.pan_y = map[corner][1];
  renderFrame();
}

function updateTrim() {
  state.trimStart = Math.max(0, parseFloat(document.getElementById("trimStart").value) || 0);
  state.trimEnd = Math.min(state.duration, parseFloat(document.getElementById("trimEnd").value) || state.duration);
}

function markTrim(which) {
  const t = Number(video.currentTime.toFixed(1));
  if (which === "start") { state.trimStart = t; document.getElementById("trimStart").value = t; }
  else { state.trimEnd = t; document.getElementById("trimEnd").value = t; }
}

async function exportReel() {
  video.pause();
  document.getElementById("playBtn").textContent = "Play";
  document.getElementById("exportBtn").disabled = true;
  document.getElementById("exportDone").style.display = "none";

  try {
    showStatus("Queueing Reel export...", 10);
    const res = await fetch("/api/render", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        clip_id: state.clipId,
        split_ratio: state.splitRatio,
        facecam: state.facecam,
        gameplay: state.gameplay,
        words: state.words,
        trim_start: state.trimStart,
        trim_end: state.trimEnd,
        fps: parseInt(document.getElementById("fpsSelect").value, 10)
      })
    });
    const { job_id } = await res.json();
    const result = await pollJob(job_id);
    hideStatus();

    const doneBox = document.getElementById("exportDone");
    const link = document.getElementById("downloadLink");
    link.href = result.download_url;
    link.download = result.filename;
    document.getElementById("exportMsg").textContent = `Saved to workspace/exports/${result.filename}`;
    doneBox.style.display = "flex";
  } catch (err) {
    alert("Export failed: " + err.message);
    hideStatus();
  } finally {
    document.getElementById("exportBtn").disabled = false;
  }
}

async function cleanupTemp() {
  const res = await fetch("/api/cleanup", { method: "POST" });
  const data = await res.json();
  alert(`Cleaned ${data.removed} temporary files.`);
}
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    return HTML_UI


if __name__ == "__main__":
    if shutil.which("ffmpeg") is None:
        print("\n[ERROR] FFmpeg is not installed or not in PATH.")
        print("Install it in PowerShell with: winget install Gyan.FFmpeg")
        print("Then restart PowerShell and run: python app.py\n")
        sys.exit(1)

    print("==============================================")
    print("  ClipEngine Studio running at http://127.0.0.1:8000")
    print(f"  Video Encoder: {detect_video_encoder()}")
    print("  Press CTRL+C to stop")
    print("==============================================")

    threading.Timer(1.4, lambda: webbrowser.open("http://127.0.0.1:8000")).start()
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")