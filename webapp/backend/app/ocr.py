"""OCR engines: turn a screenshot into text.

    screenpipe  text comes from screenpipe's own on-device OCR (nothing to do here)
    openai      any OpenAI-compatible vision model: Alibaba Bailian qwen-vl-ocr,
                OpenAI gpt-4o-mini, a local Ollama / vLLM / LM Studio server …
    http        your own OCR service (PaddleOCR, RapidOCR, Tesseract behind a
                small HTTP wrapper …): POST the image, read the text from JSON
    vision      macOS only: Apple's Vision framework, fully on this machine.
                Nothing is uploaded; there is no network call in this path.
    none        no OCR

Configured in webapp/config.json "ocr" (see config.OCR). Keys are read from the
environment or <config dir>/.env, never from the repo.
"""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .i18n import tr
from . import config

API_ENGINES = ("openai", "http")
# on-device engines: no key, no network, nothing leaves the machine
LOCAL_ENGINES = ("vision",)
VISION_ALIASES = ("vision", "macos-vision", "apple-vision", "local-vision")
SWIFT_SOURCE = Path(__file__).resolve().parent / "vision_ocr.swift"
PROMPT = ("Read all text visible in this screenshot. Output plain text only, line by line in "
          "reading order, keeping the original language (Chinese, English, code …). "
          "No descriptions, no markdown, no commentary.")


# some OCR models prefix each line with its box: "196,158,89,301,90,text"
_BOX = re.compile(r"^\s*(?:-?\d+(?:\.\d+)?,){4,8}\s*", re.M)


class OcrError(RuntimeError):
    pass


_FENCE = re.compile(r"^```[\w-]*\s*$", re.M)
_HTML = re.compile(r"</?(?:html|body|head|p|h[1-6]|li|ol|ul|div|span|table|thead|tbody|tr|td|th|br|pre|code)\b[^>]*>", re.I)
_BLOCK = re.compile(r"<(?:br\s*/?|/p|/h[1-6]|/li|/div|/tr|/pre)>", re.I)


def clean(text: str) -> str:
    """Plain text from what OCR models return: drops box coordinates, code
    fences and the HTML/markdown layout some models wrap the text in."""
    import html
    t = _FENCE.sub("", _BOX.sub("", text or ""))
    if _HTML.search(t):
        t = _BLOCK.sub("\n", t)
        t = re.sub(r"<td[^>]*>", " ", t, flags=re.I)
        t = html.unescape(re.sub(r"<[^>]+>", "", t))
    lines = [re.sub(r"[ \t]+", " ", l).strip() for l in t.splitlines()]
    return "\n".join(l for l in lines if l)


def engine() -> str:
    raw = (config.OCR.get("engine") or "none").lower().strip()
    return "vision" if raw in VISION_ALIASES else raw


def is_api() -> bool:
    return engine() in API_ENGINES


def _openai_target() -> tuple[str, str, str]:
    """(base_url, api_key, model). Falls back to the Bailian key the rest of
    the journal uses, so one key covers chat, classification and OCR."""
    o = config.OCR.get("openai", {})
    sec = config.osutil.secret
    key = sec(o.get("api_key_env") or "OCR_API_KEY") or config.LLM_API_KEY
    base = (o.get("base_url") or sec(o.get("base_url_env") or "OCR_BASE_URL") or config.LLM_BASE_URL).rstrip("/")
    return base, key, o.get("model") or "qwen3.5-ocr"


def vision_cfg() -> dict:
    return config.OCR.get("vision") or {}


def _vision_cache_dir() -> Path:
    return config.osutil.cache_dir() / "vision-ocr"


def _prebuilt_vision() -> str | None:
    """A binary the user built or deployed themselves wins; never rebuilt."""
    b = config.osutil.expand(vision_cfg().get("binary") or "")
    return b if b and os.path.isfile(b) and os.access(b, os.X_OK) else None


_VISION_BUILD_LOCK = threading.Lock()
_VISION_BUILD_STARTED = False


def _vision_status() -> tuple[str | None, str]:
    """Check whether the Vision helper is ready without triggering a compile.

    Returns (binary_path, error_or_reason). When binary_path is None,
    error_or_reason explains why (including 'not built yet').
    """
    pre = _prebuilt_vision()
    if pre:
        return pre, ""
    if sys.platform != "darwin":
        return None, ("ocr.engine=vision needs macOS (Apple Vision); "
                      "use openai/http/screenpipe on this platform")
    swiftc = config.osutil.which("swiftc") or "/usr/bin/swiftc"
    if not os.path.exists(swiftc):
        return None, ("no swiftc found; install the Xcode Command Line Tools "
                      "or set ocr.vision.binary to a prebuilt helper")
    out = _vision_cache_dir() / "vision-ocr"
    try:
        newest_src = SWIFT_SOURCE.stat().st_mtime
    except OSError:
        return None, "bundled vision_ocr.swift is missing"
    if out.is_file() and os.access(out, os.X_OK) and out.stat().st_mtime >= newest_src:
        return str(out), ""
    return None, "Vision helper not built yet"


def start_vision_build_background() -> None:
    """Compile the Vision helper in a background daemon thread if needed."""
    global _VISION_BUILD_STARTED
    if engine() != "vision":
        return
    exe, why = _vision_status()
    if exe or why != "Vision helper not built yet":
        return
    with _VISION_BUILD_LOCK:
        if _VISION_BUILD_STARTED:
            return
        _VISION_BUILD_STARTED = True

    def _run():
        try:
            vision_binary()
        except OcrError:
            pass

    threading.Thread(target=_run, daemon=True, name="vision-ocr-build").start()


def vision_binary() -> str:
    """Path to the local Vision helper, compiling the bundled Swift source into
    the external cache dir on first use. Raises OcrError when unavailable."""
    exe, why = _vision_status()
    if exe:
        return exe
    if why != "Vision helper not built yet":
        raise OcrError(why)
    swiftc = config.osutil.which("swiftc") or "/usr/bin/swiftc"
    out_dir = _vision_cache_dir()
    out = out_dir / "vision-ocr"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".building")
    try:
        r = subprocess.run([swiftc, "-O", "-o", str(tmp), str(SWIFT_SOURCE)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace",
                           timeout=float(vision_cfg().get("compile_timeout", 300)),
                           env=config.osutil.tool_env(), cwd=str(out_dir),
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        tmp.unlink(missing_ok=True)
        raise OcrError("compiling the Vision helper timed out") from None
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise OcrError(f"cannot run swiftc: {e}") from None
    if r.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise OcrError("swiftc failed: " + (r.stderr or r.stdout or "")[-300:])
    tmp.replace(out)
    return str(out)


def _vision(image: bytes, mime: str) -> str:
    exe = vision_binary()
    langs = vision_cfg().get("languages") or ["zh-Hans", "zh-Hant", "en-US"]
    fd, tmp = tempfile.mkstemp(prefix="ajw-ocr-", suffix=".png" if "png" in (mime or "") else ".jpg")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(image)
        proc = subprocess.run([exe, tmp, *[str(x) for x in langs]],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=float(vision_cfg().get("timeout", 30)),
                              env=config.osutil.tool_env(), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise OcrError("macOS Vision OCR timed out") from None
    except OSError as e:
        raise OcrError(f"cannot run the Vision helper: {e}") from None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if proc.returncode != 0:
        raise OcrError(f"Vision helper exited {proc.returncode}: {(proc.stderr or '')[-300:]}")
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        raise OcrError(f"Vision helper returned no JSON: {proc.stdout[:200]!r}") from None
    text = out.get("text")
    if not isinstance(text, str):
        raise OcrError("Vision helper returned no text field")
    return clean(text)


def configured() -> tuple[bool, str]:
    """Is the selected engine usable? (ok, what is missing)"""
    e = engine()
    if e == "openai":
        base, key, _ = _openai_target()
        if not base:
            return False, tr("ocr.openai.base_url 未设置(或环境变量 OCR_BASE_URL)", "ocr.openai.base_url is not set (or OCR_BASE_URL)")
        if not key and "localhost" not in base and "127.0.0.1" not in base:
            return False, tr("缺少 OCR_API_KEY(环境变量或 .env)", "OCR_API_KEY is missing (environment or .env)")
        return True, ""
    if e == "http":
        return (True, "") if config.OCR.get("http", {}).get("url") else (False, tr("ocr.http.url 未设置", "ocr.http.url is not set"))
    if e == "vision":
        exe, why = _vision_status()
        return (True, "") if exe else (False, why)
    return e in ("screenpipe", "none"), ""


def _post(url: str, body: bytes, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise OcrError(f"HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OcrError(f"{type(e).__name__}: {e}") from e


def _openai(image: bytes, mime: str) -> str:
    o = config.OCR.get("openai", {})
    base, key, model = _openai_target()
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    data_url = f"data:{mime};base64," + base64.b64encode(image).decode("ascii")
    body = {"model": model, "temperature": 0, "max_tokens": int(o.get("max_tokens", 2048)),
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": data_url}},
                {"type": "text", "text": o.get("prompt") or PROMPT}]}]}
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    r = _post(url, json.dumps(body).encode("utf-8"), headers, float(o.get("timeout", 60)))
    try:
        content = r["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise OcrError(f"unexpected response: {str(r)[:200]}") from e
    if isinstance(content, list):   # some servers return content parts
        content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return clean(content)


def _dig(obj, path: str):
    """'data.0.text' → obj['data'][0]['text']; a list of strings/objects at the
    end is joined line by line (PaddleOCR-style results)."""
    for part in [p for p in path.split(".") if p]:
        if isinstance(obj, list) and part.isdigit():
            obj = obj[int(part)] if int(part) < len(obj) else None
        elif isinstance(obj, list):
            obj = [x.get(part) if isinstance(x, dict) else None for x in obj]
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    if isinstance(obj, list):
        return "\n".join(str(x) for x in obj if x not in (None, ""))
    return obj


def _http(image: bytes, mime: str) -> str:
    h = config.OCR.get("http", {})
    headers = {k: config.osutil.expand(v) for k, v in (h.get("headers") or {}).items()}
    if h.get("mode", "json") == "raw":
        body, headers["Content-Type"] = image, mime
    else:
        body = json.dumps({"image": base64.b64encode(image).decode("ascii"), "mime": mime}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    r = _post(h["url"], body, headers, float(h.get("timeout", 60)))
    text = _dig(r, h.get("text_path") or "text")
    if text is None:
        raise OcrError(f"no text at '{h.get('text_path')}' in {str(r)[:200]}")
    return str(text).strip()


def recognize(image: bytes, mime: str = "image/jpeg") -> dict:
    """{text, engine, ms}. Raises OcrError when the engine fails or cannot read images."""
    e = engine()
    if e in LOCAL_ENGINES:
        t0 = time.monotonic()
        return {"text": _vision(image, mime), "engine": e,
                "ms": int((time.monotonic() - t0) * 1000)}
    ok, why = configured()
    if e not in API_ENGINES:
        raise OcrError(f"OCR engine '{e}' does not read images "
                       "(set ocr.engine to openai, http or vision)")
    if not ok:
        raise OcrError(why)
    t0 = time.monotonic()
    text = _openai(image, mime) if e == "openai" else _http(image, mime)
    return {"text": text, "engine": e, "ms": int((time.monotonic() - t0) * 1000)}


def describe() -> dict:
    """For /api/v1/screen/status and `journal doctor`."""
    e = engine()
    ok, why = configured()
    out = {"engine": e, "configured": ok, "problem": why or None}
    if e == "openai":
        base, key, model = _openai_target()
        out.update(model=model, base_url=base, has_key=bool(key))
    elif e == "http":
        out["url"] = config.OCR.get("http", {}).get("url")
    elif e == "vision":
        v = vision_cfg()
        exe, vwhy = _vision_status()
        out.update(local=True, platform=sys.platform, languages=v.get("languages")
                   or ["zh-Hans", "zh-Hant", "en-US"], timeout=v.get("timeout", 30),
                   binary=exe)
        if vwhy:
            out["problem"] = vwhy
    return out
