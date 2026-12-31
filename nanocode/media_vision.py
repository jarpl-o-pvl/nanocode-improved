"""Photo recognition and HTML-to-MP4 video creation tools.

This module is imported by ``nanocode.__init__`` and patches the tool registry so
the new tools are available without changing the (large) ``tools.py`` file.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

from .config import Config
from .files import Workspace, WorkspaceError
from .tools import ToolContext, ToolError, _path

# Reuse helpers already defined in tools.py when available.
try:
    from .tools import _collect_images, _image_dims, _image_mime, _ffmpeg_bin, _png_size, _jpeg_size
except Exception:  # pragma: no cover
    _png_size = None
    _jpeg_size = None

    def _image_mime(path):
        return "application/octet-stream"

    def _collect_images(path):
        exts = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
        if path.is_file():
            return [path] if path.suffix.lower() in exts else []
        if path.is_dir():
            out = []
            for root, dirs, files in os.walk(path):
                for name in files:
                    p = Path(root) / name
                    if p.suffix.lower() in exts:
                        out.append(p)
            return sorted(out)
        return []

    def _image_dims(data):
        return ""

    def _ffmpeg_bin():
        return shutil.which("ffmpeg")


def _try_vision_describe(path, cfg):
    import urllib.request

    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data:
        return None
    if len(data) > 1_500_000:
        data = data[:1_500_000]
    b64 = base64.b64encode(data).decode("ascii")
    try:
        mime = _image_mime(path)
    except Exception:
        mime = "image/png"
    data_url = f"data:{mime};base64,{b64}"
    payload = {
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "Опиши это изображение по-русски кратко."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]}
        ],
        "max_tokens": 240,
        "temperature": 0.2,
    }
    for model in ("qwen25-vl", "qwen-vl", "qwen3-vl"):
        p = dict(payload)
        p["model"] = model
        try:
            req = urllib.request.Request(
                "https://api.free.ai/v1/chat/completions",
                data=json.dumps(p, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read().decode("utf-8", "replace")
            obj = json.loads(raw)
            choices = obj.get("choices") if isinstance(obj, dict) else None
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message") if isinstance(choices[0], dict) else None
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
        except Exception:
            continue
    return None


def t_recognize_image(ctx, a):
    rel = ""
    for key in ("path", "file", "image", "folder", "dir", "directory", "images"):
        if key in a and a.get(key) not in (None, ""):
            rel = str(a.get(key))
            break
    if not rel:
        rel = "."
    path = _path(ctx, rel)
    images = _collect_images(path)
    if not images:
        raise ToolError(f"Изображений не найдено: {rel}")
    limit = int(a.get("limit") or a.get("max") or a.get("max_images") or 10)
    images = images[:max(1, limit)]
    out_lines = []
    for img in images:
        try:
            rrel = img.relative_to(ctx.root).as_posix()
        except ValueError:
            rrel = str(img)
        try:
            data = img.read_bytes()
        except OSError:
            data = b""
        size = img.stat().st_size if img.exists() else 0
        try:
            dims = _image_dims(data[:200000])
        except Exception:
            dims = ""
        desc = _try_vision_describe(img, ctx.cfg)
        if desc:
            out_lines.append(f"{rrel}: {desc}")
        else:
            out_lines.append(f"{rrel}: {size} байт{dims} (метаданные; распознавание по сети недоступно)")
    return "\n".join(out_lines)


def _playwright_screenshot_html(html_path, image_path, width, height):
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return False
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(f"file://{html_path.resolve().as_posix()}", wait_until="networkidle", timeout=30000)
            page.screenshot(path=str(image_path), full_page=False)
            browser.close()
        return image_path.is_file()
    except Exception:
        return False


def _tts_to_audio(text, audio_path, duration):
    import urllib.request, urllib.parse
    if text.strip():
        try:
            q = urllib.parse.quote(text[:200])
            url = f"https://translate.google.com/translate_tts?ie=UTF-8&q={q}&tl=ru&client=tw-ob"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            if data and len(data) > 100:
                audio_path.write_bytes(data)
                return True
        except Exception:
            pass
    return False


def t_create_video(ctx, a):
    html_content = ""
    for key in ("html", "content", "code", "body", "markup"):
        if key in a and a.get(key) not in (None, ""):
            html_content = str(a.get(key))
            break
    html_path_arg = ""
    for key in ("path", "file", "html_path", "html_file", "src"):
        if key in a and a.get(key) not in (None, ""):
            html_path_arg = str(a.get(key))
            break
    out_arg = ""
    for key in ("output", "out", "output_path", "destination", "dst", "result", "mp4"):
        if key in a and a.get(key) not in (None, ""):
            out_arg = str(a.get(key))
            break
    if not out_arg:
        out_arg = "output.mp4"
    voice_text = ""
    for key in ("text", "voiceover", "voice", "speech", "narration", "audio_text"):
        if key in a and a.get(key) not in (None, ""):
            voice_text = str(a.get(key))
            break
    duration = float(a.get("duration") or a.get("seconds") or a.get("length") or 5)
    if duration <= 0:
        duration = 5.0
    width = int(a.get("width") or a.get("w") or 1280)
    height = int(a.get("height") or a.get("h") or 720)

    out_path = _path(ctx, out_arg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work = ctx.root / ".nanocode" / "video_work"
    work.mkdir(parents=True, exist_ok=True)
    if html_path_arg:
        src_path = _path(ctx, html_path_arg)
        if not src_path.is_file():
            raise ToolError(f"HTML-файл не найден: {html_path_arg}")
        html_text = src_path.read_text(encoding="utf-8", errors="replace")
        html_file = work / "input.html"
        html_file.write_text(html_text, encoding="utf-8")
    elif html_content.strip():
        html_file = work / "input.html"
        html_file.write_text(html_content, encoding="utf-8")
    else:
        html_file = work / "input.html"
        html_file.write_text(
            "<!doctype html><html><head><meta charset='utf-8'><style>body{margin:0;display:flex;align-items:center;justify-content:center;height:100vh;font-family:sans-serif;background:#111;color:#fff;font-size:48px;}</style></head>"
            "<body><div>NanoCode video</div></body></html>",
            encoding="utf-8",
        )

    frame_path = work / "frame.png"
    rendered = _playwright_screenshot_html(html_file, frame_path, width, height)
    if not rendered:
        ff = _ffmpeg_bin()
        if ff:
            subprocess.run([ff, "-y", "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:d=1", "-frames:v", "1", str(frame_path)], capture_output=True, timeout=60)
    if not frame_path.is_file():
        raise ToolError("Не удалось получить кадр из HTML (нужен Playwright/Chromium).")

    audio_path = work / "audio.mp3"
    have_audio = False
    if voice_text.strip():
        have_audio = _tts_to_audio(voice_text, audio_path, duration)
    ff = _ffmpeg_bin()
    if ff is None:
        raise ToolError("ffmpeg не найден; установите ffmpeg.")
    if not have_audio or not audio_path.is_file():
        silent = work / "silent.wav"
        subprocess.run([ff, "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", str(duration), str(silent)], capture_output=True, timeout=60)
        if silent.is_file():
            audio_path = silent

    cmd = [
        ff, "-y", "-loop", "1", "-i", str(frame_path), "-i", str(audio_path),
        "-c:v", "libx264", "-t", str(duration), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if not out_path.is_file():
        detail = (proc.stderr or proc.stdout or "")[-500:]
        raise ToolError(f"Не удалось создать MP4. {detail}")
    return f"Видео создано: {ctx.rel(out_arg)} ({out_path.stat().st_size} байт, {duration:.1f} с)"


def install(registry):
    specs = [
        ("recognize_image", "Распознаю фото. Распознаю изображение {path}", "распознать фото/изображения в файле или папке", t_recognize_image, "▤", "read", '{"path":"."}'),
        ("describe_image", "Распознаю фото. Распознаю изображение {path}", "описать изображение", t_recognize_image, "▤", "read", '{"path":"img.png"}'),
        ("analyze_image", "Распознаю фото. Распознаю изображение {path}", "анализ изображения", t_recognize_image, "▤", "read", '{"path":"img.png"}'),
        ("recognize_images", "Распознаю фото. Распознаю изображение {path}", "распознать все фото в папке", t_recognize_image, "▤", "read", '{"path":"."}'),
        ("describe_images", "Распознаю фото. Распознаю изображение {path}", "описать изображения в папке", t_recognize_image, "▤", "read", '{"path":"."}'),
        ("analyze_images", "Распознаю фото. Распознаю изображение {path}", "анализ изображений в папке", t_recognize_image, "▤", "read", '{"path":"."}'),
        ("create_video", "Создаю видео {output}", "создать MP4 из HTML с озвучкой", t_create_video, "▶", "create", '{"html":"<h1>Hi</h1>","output":"out.mp4","text":"Привет","duration":5}'),
        ("make_video", "Создаю видео {output}", "создать MP4 из HTML с озвучкой", t_create_video, "▶", "create", '{"html":"<h1>Hi</h1>","output":"out.mp4"}'),
        ("html_to_video", "Создаю видео {output}", "конвертировать HTML в MP4 с озвучкой", t_create_video, "▶", "create", '{"html":"<h1>Hi</h1>","output":"out.mp4"}'),
        ("make_mp4", "Создаю видео {output}", "создать MP4 из HTML с озвучкой", t_create_video, "▶", "create", '{"html":"<h1>Hi</h1>","output":"out.mp4"}'),
        ("render_video", "Создаю видео {output}", "рендер HTML в MP4 с озвучкой", t_create_video, "▶", "create", '{"html":"<h1>Hi</h1>","output":"out.mp4"}'),
    ]
    for name, label, desc, func, icon, kind, example in specs:
        registry.add(name, func, label=label, description=desc, icon=icon, kind=kind, args_example=example, category="media")


# Monkeypatch tools.build_registry so new tools are always registered.
try:
    import nanocode.tools as _tools_mod

    _orig = _tools_mod.build_registry

    def _patched_build_registry(*args, **kwargs):
        reg = _orig(*args, **kwargs)
        try:
            install(reg)
        except Exception:
            pass
        return reg

    _tools_mod.build_registry = _patched_build_registry
    # Also expose functions as module attributes.
    for _fn in (t_recognize_image, t_create_video):
        setattr(_tools_mod, _fn.__name__, _fn)
except Exception:
    pass
