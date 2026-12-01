import json
import os
import random
import ssl
import time
from backend._lazy import LazyAttr, LazyModule
from datetime import datetime as _dt, timezone as _tz

OpenAI = LazyAttr("openai", "OpenAI")
genai = LazyModule("google.genai")
types = LazyModule("google.genai.types")

from backend.video_utils import extract_audio
from backend.crop_utils import to_seconds, _fmt_srt_ts
from backend.logger import log_ai, log_error, log_app
from backend.stage_timer import stage


BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
}

_TRANSIENT_MARKERS = (
    "unavailable", "overloaded", "high demand", "temporarily",
    "resource_exhausted", "rate limit", "timeout", "try again",
    "500", "502", "503", "504", "524",
    "getaddrinfo failed", "connecterror", "connectionerror",
    "connection error", "name resolution", "host is unreachable",
    "socket.gaierror", "network is unreachable", "connection aborted",
    "connection reset",
    "decryption_failed_or_bad_record_mac", "bad record mac",
    "unexpected_eof_while_reading", "eof occurred in violation of protocol",
    "record layer failure", "wrong_version_number", "remoteprotocolerror",
    "server disconnected", "incomplete read", "broken pipe",
    "readerror", "writeerror",
)


def _iter_exc_chain(err: BaseException):
    seen = set()
    cur = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__


def _is_cert_verify_error(err: BaseException) -> bool:
    for cur in _iter_exc_chain(err):
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if "certificate_verify_failed" in str(cur).lower():
            return True
    return False


_TRANSIENT_HTTPX_CLASS_NAMES = {
    "NetworkError", "ReadError", "WriteError", "ConnectError",
    "RemoteProtocolError", "TimeoutException",
}


def _is_transient_transport_error(err: BaseException) -> bool:
    if _is_cert_verify_error(err):
        return False
    for cur in _iter_exc_chain(err):
        if isinstance(cur, (ssl.SSLError, TimeoutError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return True
        if type(cur).__module__.startswith(("httpx", "httpcore")):
            if any(c.__name__ in _TRANSIENT_HTTPX_CLASS_NAMES for c in type(cur).__mro__):
                return True
    return False


def _is_transient(err) -> bool:
    """True for errors worth retrying (server overload, rate spikes, timeouts)."""
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    try:
        code = int(code) if code is not None else None
    except (ValueError, TypeError):
        code = None
        
    msg = str(err).lower()
    
    # Auth failures are NEVER transient: retrying won't fix a bad/missing
    # key, and ping_provider must not swallow them as "valid".
    if code in (401, 403):
        return False
        
    # Belt-and-braces: some SDKs omit the status code but the message still
    # identifies an auth problem.
    if "api key" in msg and ("provided" in msg or "invalid" in msg or "incorrect" in msg or "missing" in msg):
        return False
    if "authentication" in msg or "unauthorized" in msg or "invalid_api_key" in msg or "invalid token" in msg:
        return False
        
    # A missing/unsupported model is a config error, not a transient blip —
    # retrying won't make the provider serve a model it doesn't have. Some
    # gateways (e.g. livrouter) wrap this in a 503, so check before markers.
    if "model_not_found" in msg or "no available channel" in msg or "does not exist" in msg:
        return False

    if _is_cert_verify_error(err):
        return False
        
    # If we haven't hit a hard failure above, check if the code or message indicates a transient error.
    if code == 429 or (code is not None and 500 <= code < 600):
        return True

    if _is_transient_transport_error(err):
        return True
        
    return any(marker in msg for marker in _TRANSIENT_MARKERS)


def _with_retry(fn, attempts: int = 4, base_delay: float = 2.0, is_cancelled = None, on_retry = None):
    """Call ``fn`` with exponential backoff on transient API errors."""
    for i in range(attempts):
        if is_cancelled and is_cancelled():
            raise RuntimeError("Cancelled by user")
        try:
            return fn()
        except Exception as e:
            if is_cancelled and is_cancelled():
                raise RuntimeError("Cancelled by user")
            if not _is_transient(e) or i == attempts - 1:
                raise
            if on_retry is not None:
                try:
                    on_retry(e)
                except Exception:
                    pass
            delay = base_delay * (2 ** i) + random.uniform(0, 0.5)
            from backend.logger import log_app
            msg = getattr(e, "message", None) or str(e)
            log_app(f"AI API transient error: {msg}. Retrying in {delay:.2f}s (Attempt {i+1} of {attempts-1})")
            end_t = time.time() + delay
            while time.time() < end_t:
                if is_cancelled and is_cancelled():
                    raise RuntimeError("Cancelled by user")
                time.sleep(min(0.2, max(0.0, end_t - time.time())))


HIGHLIGHT_GUIDANCE = (
    "Pick the most engaging, self-contained moments for vertical short-form "
    "video (TikTok/Reels/Shorts). Each highlight must: start on a STRONG hook that grabs attention in the first 2 seconds, "
    "contain a complete thought AND a complete sentence (NEVER cut mid-sentence or mid-word), be genuinely "
    "interesting/funny/surprising on its own without context, and run strictly between "
    "20-120 seconds. Set start/end PRECISELY on natural speech pauses (silence gaps). "
    "Prefer longer clips (60-90s) when the narrative arc is compelling, but allow shorter (20-30s) for punchy standalone moments. "
    "Ensure that the first word is clearly spoken from the beginning and the last word finishes completely. "
    "For EACH highlight, you MUST also select a 'hook_start' and 'hook_end' (exactly 3-5 seconds long) from WITHIN the highlight itself. This hook should be the most exciting/curiosity-inducing part of the clip. "
    "Return them in chronological order and avoid intros, filler, and dead air."
)


def _get_user_datetime_context() -> str:
    now = _dt.now().astimezone()
    dt_str = now.strftime("%A, %Y-%m-%d %H:%M")
    tz_offset_hours = now.utcoffset().total_seconds() / 3600
    tz_sign = "+" if tz_offset_hours >= 0 else "-"
    tz_str = f"UTC{tz_sign}{abs(int(tz_offset_hours))}"
    return f"Current user local time: {dt_str} {tz_str}"


SOCIAL_PROMPT_TEMPLATE = (
    "Return a JSON object with a 'highlights' key holding an array of objects. "
    "Each object must have 'start_time', 'end_time', 'hook_start', 'hook_end' (all in HH:MM:SS.mmm format), "
    "'description_en' (in English), 'description_id' (in Indonesian), "
    "'score' (Integer 1-10 rating virality/engagement potential), "
    "and 'broll_query_en' (STRICTLY 1-2 visual English words, e.g. 'coding man', 'fast car').\n"
    "ALSO, include a nested 'social' object with the following keys:\n"
    "- 'titles_en': Array of 3 English titles (Clickbait, Educational, Minimalist)\n"
    "- 'titles_id': Array of 3 Indonesian titles (Clickbait, Edukatif, Minimalis)\n"
    "- 'thumbnail_layout': English string describing a visual layout and hook text for a thumbnail\n"
    "- 'description_en': English video description with a CTA\n"
    "- 'description_id': Indonesian video description with a CTA\n"
    "- 'hashtags_en': Array of 5-7 English hashtags\n"
    "- 'hashtags_id': Array of 5-7 Indonesian hashtags\n"
    "- 'best_time_to_post_en': English recommendation for the best day+time to post this specific clip for maximum engagement, based on the content type/topic and the user's timezone. Include the specific date and time window.\n"
    "- 'best_time_to_post_id': Same but in Indonesian\n"
    "- 'backsound_en': English recommendation for background music - suggest specific song names and artists that match the clip's mood/vibe/energy, plus the genre. Example: \"Upbeat lo-fi hip hop, e.g. 'Snowman' by WYS or 'Coffee' by beabadoobee\"\n"
    "- 'backsound_id': Same but in Indonesian\n\n"
    "{datetime_context}"
)


def build_srt_from_segments(segments) -> str:
    """Turn a list of {start_time, end_time, text} or {start, end, text} into SRT text."""
    lines = []
    idx = 1
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        st = to_seconds(seg.get("start_time") or seg.get("start"))
        et = to_seconds(seg.get("end_time") or seg.get("end"))
        text = str(seg.get("text") or "").strip()
        if not text or et <= st:
            continue
        lines.append(f"{idx}\n{_fmt_srt_ts(st)} --> {_fmt_srt_ts(et)}\n{text}")
        idx += 1
    return "\n\n".join(lines) + ("\n" if lines else "")


def transcribe_audio(audio_path: str, api_key: str, karaoke: bool = False):
    """Transcribe an audio file using OpenAI Whisper."""
    client = OpenAI(api_key=api_key, default_headers=BROWSER_HEADERS)
    with open(audio_path, "rb") as audio_file:
        if karaoke:
            transcript = _with_retry(lambda: client.audio.transcriptions.create(
                model="whisper-1",
                file=audio_file,
                response_format="verbose_json",
                timestamp_granularities=["word"]
            ))
            # Return dict for verbose_json
            return transcript.model_dump()
        else:
            transcript = _with_retry(lambda: client.audio.transcriptions.create(
                model="whisper-1",
                file=audio_file,
                response_format="srt",
            ))
            return transcript


def _clean_json_response(content: str) -> str:
    import re
    content = content.strip()
    # Find JSON block regardless of leading/trailing text
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL)
    if match:
        return match.group(1).strip()
    # Fallback if the AI returned partial markdown or just the JSON
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    return content.strip()


def _parse_highlights(content: str) -> list:
    content = _clean_json_response(content)
    
    try:
        parsed = json.loads(content)
        if isinstance(parsed, list):
            return parsed
        if isinstance(parsed, dict):
            if "highlights" in parsed:
                return parsed["highlights"]
            for value in parsed.values():
                if isinstance(value, list):
                    return value
    except Exception as e:
        log_error("ai_utils.parse_highlights", f"Failed to parse highlights as full JSON: {e}")
        # Fallback: Extract just the highlights array by balancing brackets
        idx = content.find('"highlights"')
        if idx != -1:
            start_idx = content.find('[', idx)
            if start_idx != -1:
                bracket_count = 0
                end_idx = -1
                in_string = False
                escape = False
                for i in range(start_idx, len(content)):
                    char = content[i]
                    if escape:
                        escape = False
                        continue
                    if char == '\\':
                        escape = True
                        continue
                    if char == '"':
                        in_string = not in_string
                        continue
                    
                    if not in_string:
                        if char == '[':
                            bracket_count += 1
                        elif char == ']':
                            bracket_count -= 1
                            if bracket_count == 0:
                                end_idx = i
                                break
                
                if end_idx != -1:
                    array_str = content[start_idx:end_idx+1]
                    try:
                        parsed_array = json.loads(array_str)
                        if isinstance(parsed_array, list):
                            return parsed_array
                    except Exception as e2:
                        log_error("ai_utils.parse_highlights", f"Failed to parse extracted highlights array: {e2}")

    return []


def get_highlights(transcript_srt: str, api_key: str, extra_prompt: str = "", base_url: str = None, model: str = "gpt-4o-mini", limit: int = 3) -> list:
    with stage("ai_analysis"):
        return _get_highlights(transcript_srt, api_key, extra_prompt, base_url, model, limit)


def _get_highlights(transcript_srt: str, api_key: str, extra_prompt: str, base_url: str, model: str, limit: int) -> list:
    """Ask the LLM to pick the most engaging short-form highlights.

    ``base_url``/``model`` let OpenAI-compatible providers (e.g. DeepSeek)
    reuse this same flow.
    """
    client = OpenAI(api_key=api_key, base_url=base_url, default_headers=BROWSER_HEADERS) if base_url else OpenAI(api_key=api_key, default_headers=BROWSER_HEADERS)
    
    additional_instructions = f"\n\nUSER'S EXTRA INSTRUCTIONS:\n{extra_prompt}" if extra_prompt else ""
    additional_instructions += f"\nFind up to {limit} of the best highlights."
    
    prompt = (
        "Analyze the following video transcript (SRT format). "
        f"{HIGHLIGHT_GUIDANCE}{additional_instructions}\n\n"
        f"{SOCIAL_PROMPT_TEMPLATE.format(datetime_context=_get_user_datetime_context())}\n\n"
        f"Transcript:\n{transcript_srt}"
    )
    response = _with_retry(lambda: client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "You are a professional short-form video editor who finds viral moments. Always return strictly valid JSON."},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
    ))
    response_text = response.choices[0].message.content
    log_ai("openai_compatible", model, prompt, response_text)
    return _parse_highlights(response_text)


def generate_manual_prompt(transcript_srt: str, extra_prompt: str = "", limit: int = 3) -> str:
    """Generate the prompt string that users will manually copy to their AI chat."""
    system_prompt = "System Instruction: You are a professional short-form video editor who finds viral moments. Always return strictly valid JSON."
    
    additional_instructions = f"\n\nUSER'S EXTRA INSTRUCTIONS:\n{extra_prompt}" if extra_prompt else ""
    additional_instructions += f"\nFind up to {limit} of the best highlights."
    
    prompt = (
        "Analyze the following video transcript (SRT format). "
        f"{HIGHLIGHT_GUIDANCE}{additional_instructions}\n\n"
        f"{SOCIAL_PROMPT_TEMPLATE.format(datetime_context=_get_user_datetime_context())}\n\n"
        f"Transcript:\n{transcript_srt}"
    )
    return f"{system_prompt}\n\n{prompt}"


def generate_social_kit_only(description: str, api_key: str, provider: str = "openai", base_url: str = None, model: str = None) -> dict:
    """Generate just the social kit for a specific clip description."""
    prompt = (
        "Based on the following short video clip description, generate a social media kit with engaging titles, descriptions, hashtags, best posting times, and background music recommendations.\n"
        "Return strictly valid JSON with NO Markdown formatting.\n"
        "The JSON MUST be a single object with the following keys:\n"
        "- 'titles_en': Array of 3 English titles (Clickbait, Educational, Minimalist)\n"
        "- 'titles_id': Array of 3 Indonesian titles (Clickbait, Edukatif, Minimalis)\n"
        "- 'thumbnail_layout': English string describing a visual layout and hook text for a thumbnail\n"
        "- 'description_en': English video description with a CTA\n"
        "- 'description_id': Indonesian video description with a CTA\n"
        "- 'hashtags_en': Array of 5-7 English hashtags\n"
        "- 'hashtags_id': Array of 5-7 Indonesian hashtags\n"
        "- 'best_time_to_post_en': English recommendation for the best day+time to post this specific clip for maximum engagement, based on the content type/topic and the user's timezone. Include the specific date and time window.\n"
        "- 'best_time_to_post_id': Same but in Indonesian\n"
        "- 'backsound_en': English recommendation for background music - suggest specific song names and artists that match the clip's mood/vibe/energy, plus the genre. Example: \"Upbeat lo-fi hip hop, e.g. 'Snowman' by WYS or 'Coffee' by beabadoobee\"\n"
        "- 'backsound_id': Same but in Indonesian\n\n"
        f"{_get_user_datetime_context()}\n\n"
        f"Clip Description:\n{description}"
    )

    if provider.startswith("gemini"):
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        gemini_model = model or "gemini-3.6-flash"
        if gemini_model.startswith("models/"):
            gemini_model = gemini_model[7:]
        
        response = _with_retry(lambda: client.models.generate_content(
            model=gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
            )
        ))
        response_text = response.text
        log_ai("gemini", model_name, prompt, response_text)
    else:
        from openai import OpenAI
        
        effective_base_url = base_url
        effective_model = model
        
        if provider in OPENAI_COMPAT_PROVIDERS:
            cfg = OPENAI_COMPAT_PROVIDERS[provider]
            effective_base_url = effective_base_url or cfg["base_url"]
            effective_model = effective_model or cfg["model"]
            
        client = OpenAI(api_key=api_key, base_url=effective_base_url, default_headers=BROWSER_HEADERS) if effective_base_url else OpenAI(api_key=api_key, default_headers=BROWSER_HEADERS)
        model_name = effective_model or "gpt-4o-mini"
        response = _with_retry(lambda: client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": "You are a professional social media manager. Always return strictly valid JSON."},
                {"role": "user", "content": prompt},
            ],
            response_format={"type": "json_object"},
        ))
        response_text = response.choices[0].message.content
        log_ai("openai_compatible" if effective_base_url else "openai", model_name, prompt, response_text)
        
    try:
        response_text = _clean_json_response(response_text)
        parsed = json.loads(response_text)
        return parsed
    except Exception as e:
        log_error("ai_utils.generate_social_kit", f"Failed to parse social kit: {e}")
        return {}

def process_with_openai(file_path: str, api_key: str, karaoke: bool = False, extra_prompt: str = "", limit: int = 3, is_cancelled: callable = None, register_proc: callable = None) -> dict:
    """Full OpenAI pipeline: extract audio -> transcribe -> find highlights."""
    base, _ = os.path.splitext(file_path)
    audio_path = base + "_audio.mp3"

    extract_audio(file_path, audio_path, register_proc=register_proc)
    if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
    with stage("transcribe") as rec:
        rec["whisper_device"] = "openai_api"
        transcript = transcribe_audio(audio_path, api_key, karaoke=karaoke)

    if karaoke:
        subtitle_path = base + ".words.json"
        with open(subtitle_path, "w", encoding="utf-8") as f:
            json.dump(transcript, f)
        # Build SRT from OpenAI verbose_json segments for the AI prompt
        raw_segments = transcript.get("segments", [])
        srt_segments = [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")} for s in raw_segments]
        transcript_text = build_srt_from_segments(srt_segments)
    else:
        subtitle_path = base + ".srt"
        with open(subtitle_path, "w", encoding="utf-8") as f:
            f.write(str(transcript))
        transcript_text = str(transcript)

    if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
    highlights = get_highlights(transcript_text, api_key, extra_prompt, limit=limit)

    return {
        "transcript": transcript_text,
        "highlights": highlights,
        "subtitle_path": subtitle_path,
    }


SUPPORTED_WHISPER_MODELS = [
    {
        "id": "tiny",
        "name": "Tiny",
        "size_mb": 75,
        "disk_size": "~75 MB",
        "description_id": "Tercepat & paling ringan, cocok untuk tes cepat atau komputer low-end.",
        "description_en": "Fastest & lightest, ideal for quick testing or low-end PCs.",
        "vram": "1 GB VRAM / CPU",
    },
    {
        "id": "base",
        "name": "Base",
        "size_mb": 145,
        "disk_size": "~145 MB",
        "description_id": "Cepat dan ringan dengan akurasi dasar yang baik.",
        "description_en": "Fast and lightweight with good baseline accuracy.",
        "vram": "1.5 GB VRAM / CPU",
    },
    {
        "id": "small",
        "name": "Small",
        "size_mb": 480,
        "disk_size": "~480 MB",
        "description_id": "Default & rekomendasi seimbang untuk CPU & GPU entry-level.",
        "description_en": "Default & recommended balance for CPU & entry-level GPU.",
        "vram": "2 GB VRAM / CPU",
        "is_default": True,
    },
    {
        "id": "medium",
        "name": "Medium",
        "size_mb": 1500,
        "disk_size": "~1.5 GB",
        "description_id": "Akurasi tinggi, minim kata bolong/typo. Rekomendasi GPU 4GB-6GB+.",
        "description_en": "High accuracy, minimal typos. Recommended for 4GB-6GB+ GPU.",
        "vram": "5 GB VRAM",
    },
    {
        "id": "turbo",
        "name": "Turbo",
        "size_mb": 1600,
        "disk_size": "~1.6 GB",
        "description_id": "Versi cepat dari Large-v3. Sangat akurat dan optimal untuk GPU modern.",
        "description_en": "Fast variant of Large-v3. Highly accurate and optimized for modern GPUs.",
        "vram": "6 GB VRAM",
    },
    {
        "id": "large-v3",
        "name": "Large-v3",
        "size_mb": 3000,
        "disk_size": "~3.0 GB",
        "description_id": "Akurasi maksimal untuk audio kompleks, aksen, dan multibahasa. Butuh GPU 8GB+.",
        "description_en": "Maximum accuracy for complex audio, accents, and multilingual. Requires 8GB+ GPU.",
        "vram": "8 GB VRAM",
    },
]


def is_whisper_model_downloaded(model_id: str) -> bool:
    """Fast, non-blocking check if a model repository is present in the local HuggingFace cache."""
    try:
        from faster_whisper.utils import _MODELS
        repo_id = _MODELS.get(model_id, f"Systran/faster-whisper-{model_id}")
        hub_dir = os.getenv("HF_HUB_CACHE")
        if not hub_dir:
            hf_home = os.getenv("HF_HOME", os.path.join(os.path.expanduser("~"), ".cache", "huggingface"))
            hub_dir = os.path.join(hf_home, "hub")
        
        folder_name = "models--" + repo_id.replace("/", "--")
        model_cache_dir = os.path.join(hub_dir, folder_name)
        if os.path.isdir(model_cache_dir):
            snapshots_dir = os.path.join(model_cache_dir, "snapshots")
            if os.path.isdir(snapshots_dir) and len(os.listdir(snapshots_dir)) > 0:
                return True
            if os.path.exists(os.path.join(model_cache_dir, "model.bin")):
                return True
    except Exception:
        pass
    return False


def get_available_whisper_models() -> list:
    """Check local availability of all supported Faster-Whisper models."""
    results = []
    for item in SUPPORTED_WHISPER_MODELS:
        m_id = item["id"]
        # Default model is always considered available (or check local cache)
        is_downloaded = is_whisper_model_downloaded(m_id)
        if not is_downloaded and item.get("is_default"):
            is_downloaded = True
        
        results.append({
            **item,
            "downloaded": is_downloaded
        })
    return results


def get_whisper_status() -> dict:
    """Whisper models plus whether GPU acceleration is ready right now."""
    from backend import preflight
    gpu_ready = False
    try:
        gpu_ready = bool(preflight._cuda_device_count() >= 1 and not preflight._whisper_gpu_libs_missing())
    except Exception:
        gpu_ready = False
    return {
        "models": get_available_whisper_models(),
        "gpu_ready": gpu_ready,
        "processor_slow_models": ["medium", "large-v3"],
    }


def _reset_hf_http_session() -> None:
    """Close huggingface_hub's shared HTTP client so retries open a fresh TLS socket."""
    try:
        from huggingface_hub.utils import close_session
        close_session()
    except Exception:
        pass


def _is_network_or_ssl_error(err: BaseException) -> bool:
    if _is_cert_verify_error(err) or _is_transient_transport_error(err):
        return True
    msg = str(err).lower()
    return any(k in msg for k in ("ssl", "bad record mac", "decryption_failed"))


def _reset_genai_client(client_box: list, api_key: str):
    """Close the old Gemini client (if supported) and build a fresh one with a clean TLS pool."""
    if client_box:
        old = client_box[0]
        try:
            close_fn = getattr(old, "close", None)
            if callable(close_fn):
                close_fn()
        except Exception:
            pass
    new_client = genai.Client(api_key=api_key)
    if client_box:
        client_box[0] = new_client
    else:
        client_box.append(new_client)
    return new_client


def download_whisper_model(model_name: str) -> dict:
    """Download a Faster-Whisper model into local HuggingFace cache."""
    valid_ids = [m["id"] for m in SUPPORTED_WHISPER_MODELS]
    if model_name not in valid_ids:
        raise ValueError(f"Model Whisper tidak valid: {model_name}. Pilihan: {', '.join(valid_ids)}")
    
    from faster_whisper import download_model
    try:
        path = _with_retry(
            lambda: download_model(model_name),
            attempts=4,
            base_delay=2.0,
            on_retry=lambda _e: _reset_hf_http_session(),
        )
        return {"status": "success", "model": model_name, "path": path}
    except Exception as e:
        err_msg = str(e)
        if _is_network_or_ssl_error(e) or any(w in err_msg.lower() for w in ["connect", "connection", "timeout", "offline", "resolve", "ssl", "bad record mac", "decryption_failed"]):
            raise RuntimeError(f"Gagal mengunduh model Whisper '{model_name}'. Pastikan koneksi internet aktif dan stabil.")
        raise RuntimeError(f"Gagal mengunduh model Whisper '{model_name}': {err_msg}")


def transcribe_with_faster_whisper(audio_path: str, karaoke: bool = False, is_cancelled: callable = None, model_size: str = "small"):
    with stage("transcribe", whisper_model=model_size or "small") as rec:
        return _transcribe_with_faster_whisper(audio_path, karaoke, is_cancelled, model_size, rec)


def _whisper_device(model) -> str:
    """The device ctranslate2 really loaded the model on ("cuda" or "cpu")."""
    device = getattr(getattr(model, "model", None), "device", None)
    return device if isinstance(device, str) else "unknown"


def _transcribe_with_faster_whisper(audio_path: str, karaoke: bool, is_cancelled: callable, model_size: str, timing: dict):
    import os
    from backend import addons
    addons.activate_installed()
    
    # Suppress Windows DLL missing error popups (so it falls back to CPU gracefully)
    if os.name == 'nt':
        import ctypes
        # SEM_FAILCRITICALERRORS (0x0001) | SEM_NOOPENFILEERRORBOX (0x8000)
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x8000)
        
        # Add NVIDIA pip packages to DLL path if they exist
        try:
            import nvidia.cublas
            for sub in ["bin", "lib"]:
                p = os.path.join(os.path.dirname(nvidia.cublas.__file__), sub)
                if os.path.isdir(p):
                    os.add_dll_directory(p)
        except Exception:
            pass

        try:
            import nvidia.cudnn
            for sub in ["bin", "lib"]:
                p = os.path.join(os.path.dirname(nvidia.cudnn.__file__), sub)
                if os.path.isdir(p):
                    os.add_dll_directory(p)
        except Exception:
            pass

        # Check CUDA_PATH env vars and standard CUDA Toolkit paths
        for env_k, env_v in os.environ.items():
            if env_k.startswith("CUDA_PATH") and os.path.isdir(env_v):
                bin_p = os.path.join(env_v, "bin")
                if os.path.isdir(bin_p):
                    try:
                        os.add_dll_directory(bin_p)
                    except Exception:
                        pass

        cuda_base = r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA"
        if os.path.isdir(cuda_base):
            try:
                for entry in os.listdir(cuda_base):
                    bin_p = os.path.join(cuda_base, entry, "bin")
                    if os.path.isdir(bin_p):
                        os.add_dll_directory(bin_p)
            except Exception:
                pass

    selected_model = model_size or "small"

    # Robust fallback for PyAV metadata_errors (Fixes Colab crashes on older PyAV versions)
    try:
        import av
        if getattr(av, '_patched_for_metadata_errors', None) is None:
            _orig_open = av.open
            def _safe_av_open(*args, **kwargs):
                if 'metadata_errors' in kwargs:
                    try:
                        return _orig_open(*args, **kwargs)
                    except TypeError as e:
                        if 'metadata_errors' in str(e):
                            kwargs.pop('metadata_errors')
                            return _orig_open(*args, **kwargs)
                        raise
                return _orig_open(*args, **kwargs)
            av.open = _safe_av_open
            av._patched_for_metadata_errors = True
    except ImportError:
        pass
    from faster_whisper import WhisperModel

    def _is_cuda_dll_error(err: Exception) -> bool:
        msg = str(err).lower()
        return any(k in msg for k in ["cublas", "cudnn", "cuda", "curand", "cusparse", "out of memory", "not found or cannot be loaded"])

    def _run_transcription(target_model, vad: bool):
        segments_gen, info = target_model.transcribe(audio_path, word_timestamps=karaoke, vad_filter=vad)
        segs = []
        for segment in segments_gen:
            if is_cancelled and is_cancelled():
                raise Exception("Transcription cancelled by user")
            segs.append(segment)
        return segs

    def _load_whisper_model(name: str, device: str):
        return _with_retry(
            lambda: WhisperModel(name, device=device, compute_type="default"),
            attempts=4,
            base_delay=2.0,
            is_cancelled=is_cancelled,
            on_retry=lambda _e: _reset_hf_http_session(),
        )

    # Let faster-whisper automatically choose GPU if available, else fallback to CPU.
    # Also gracefully fallback to vad_filter=False if ONNX VAD model fails to load.
    segments = None
    try:
        model = _load_whisper_model(selected_model, device="auto")
        timing["whisper_device"] = _whisper_device(model)
        try:
            segments = _run_transcription(model, vad=True)
        except Exception as e_vad:
            if is_cancelled and is_cancelled():
                raise
            if _is_cuda_dll_error(e_vad):
                raise e_vad
            log_error("ai_utils.transcribe_local_whisper", f"VAD transcription failed ({e_vad}). Retrying without VAD filter.")
            segments = _run_transcription(model, vad=False)
    except Exception as e:
        if is_cancelled and is_cancelled():
            raise
        if _is_network_or_ssl_error(e):
            raise
        if _is_cuda_dll_error(e):
            log_app(f"CUDA/cuBLAS library missing or GPU unavailable ({e}). Gracefully falling back to CPU transcription.")
        else:
            log_error("ai_utils.transcribe_local_whisper", f"Warning: GPU/Auto Transcription failed ({e}). Falling back to CPU.")
        try:
            model = _load_whisper_model(selected_model, device="cpu")
        except Exception as e_cpu:
            if is_cancelled and is_cancelled():
                raise
            if _is_network_or_ssl_error(e_cpu):
                raise
            log_error("ai_utils.transcribe_local_whisper", f"Warning: Failed to load {selected_model} on CPU ({e_cpu}). Falling back to default 'small' model.")
            model = _load_whisper_model("small", device="cpu")
        timing["whisper_device"] = "cpu"
        
        try:
            segments = _run_transcription(model, vad=True)
        except Exception as e_vad_cpu:
            if is_cancelled and is_cancelled():
                raise
            log_error("ai_utils.transcribe_local_whisper", f"CPU VAD transcription failed ({e_vad_cpu}). Retrying without VAD filter.")
            segments = _run_transcription(model, vad=False)
    
    # Clean up model and free memory immediately before returning
    try:
        del model
    except Exception:
        pass
    import gc
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass

    if karaoke:
        words_data = []
        segments_data = []
        for segment in segments:
            for word in segment.words:
                words_data.append({
                    "word": word.word.strip(),
                    "start": word.start,
                    "end": word.end
                })
            segments_data.append({
                "start": segment.start,
                "end": segment.end,
                "text": segment.text.strip()
            })
        return {"words": words_data, "segments": segments_data}
    else:
        from backend.crop_utils import _fmt_srt_ts
        srt_lines = []
        for idx, segment in enumerate(segments, start=1):
            srt_lines.append(f"{idx}\n{_fmt_srt_ts(segment.start)} --> {_fmt_srt_ts(segment.end)}\n{segment.text.strip()}")
        return "\n\n".join(srt_lines) + "\n"


def process_with_gemini(file_path: str, api_key: str, karaoke: bool = False, extra_prompt: str = "", model_name: str = "gemini-3.6-flash", limit: int = 3, is_cancelled: callable = None, register_proc: callable = None, whisper_model: str = "small") -> dict:
    import json
    import os
    import time
    from backend.video_utils import extract_audio
    
    if model_name.startswith("models/"):
        model_name = model_name[7:]
    
    client_box = [genai.Client(api_key=api_key)]

    base, _ = os.path.splitext(file_path)
    audio_path = base + "_audio.mp3"
    extract_audio(file_path, audio_path, register_proc=register_proc)
    
    if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
    transcript_data = transcribe_with_faster_whisper(audio_path, karaoke=True, is_cancelled=is_cancelled, model_size=whisper_model)
    
    if isinstance(transcript_data, dict):
        subtitle_path = base + ".words.json"
        with open(subtitle_path, "w", encoding="utf-8") as f:
            json.dump(transcript_data, f)
        transcript_text = build_srt_from_segments(transcript_data.get("segments", []))
    else:
        subtitle_path = base + ".srt"
        transcript_text = str(transcript_data)
        with open(subtitle_path, "w", encoding="utf-8") as f:
            f.write(transcript_text)

    with stage("ai_analysis"):
        if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
        video_file = _with_retry(
            lambda: client_box[0].files.upload(file=file_path),
            attempts=8,
            is_cancelled=is_cancelled,
            on_retry=lambda _e: _reset_genai_client(client_box, api_key),
        )

        while video_file.state.name == "PROCESSING":
            for _ in range(10):
                if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
                time.sleep(0.2)
            if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
            video_file = _with_retry(
                lambda: client_box[0].files.get(name=video_file.name),
                attempts=8,
                is_cancelled=is_cancelled,
                on_retry=lambda _e: _reset_genai_client(client_box, api_key),
            )

        if video_file.state.name == "FAILED":
            raise Exception("Gemini failed to process the video.")

        additional_instructions = f"\n\nUSER'S EXTRA INSTRUCTIONS:\n{extra_prompt}" if extra_prompt else ""
        additional_instructions += f"\nFind up to {limit} of the best highlights."

        prompt = (
            "Watch this video and read the following accurate transcript. "
            f"{HIGHLIGHT_GUIDANCE}{additional_instructions}\n\n"
            f"{SOCIAL_PROMPT_TEMPLATE.format(datetime_context=_get_user_datetime_context())}\n\n"
            f"Transcript:\n{transcript_text}"
        )

        if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
        response = _with_retry(
            lambda: client_box[0].models.generate_content(
                model=model_name,
                contents=[video_file, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                ),
            ),
            is_cancelled=is_cancelled,
            on_retry=lambda _e: _reset_genai_client(client_box, api_key),
        )

        response_text = response.text
        log_ai("gemini", model_name, prompt, response_text)
        highlights = _parse_highlights(response_text)

    return {
        "transcript": transcript_text,
        "highlights": highlights,
        "subtitle_path": subtitle_path,
    }


# OpenAI-compatible providers: transcription is local (faster-whisper), and
# these endpoints only pick highlights from the transcript text via the
# standard chat.completions API, so one code path serves them all.
OPENAI_COMPAT_PROVIDERS = {
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    "groq": {"base_url": "https://api.groq.com/openai/v1", "model": "llama-3.3-70b-versatile"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "model": "openai/gpt-4o-mini"},
    "xai": {"base_url": "https://api.x.ai/v1", "model": "grok-2-latest"},
    "mistral": {"base_url": "https://api.mistral.ai/v1", "model": "mistral-large-latest"},
}


def process_with_openai_compatible(file_path: str, api_key: str, provider: str,
                                   karaoke: bool = False, extra_prompt: str = "", limit: int = 3, is_cancelled: callable = None, register_proc: callable = None,
                                   custom_base_url: str = None, custom_model_name: str = None, whisper_model: str = "small") -> dict:
    """Local faster-whisper transcript -> an OpenAI-compatible LLM picks highlights.

    For ``provider == "custom"`` the caller supplies ``custom_base_url`` and
    ``custom_model_name`` (e.g. a local Ollama/LMStudio/vLLM server). Otherwise
    the built-in ``OPENAI_COMPAT_PROVIDERS`` registry is used.
    """
    if provider == "custom":
        if not custom_base_url or not custom_model_name:
            raise ValueError("Custom provider requires a Base URL and Model Name.")
        base_url, model = custom_base_url, custom_model_name
    else:
        cfg = OPENAI_COMPAT_PROVIDERS.get(provider)
        if not cfg:
            raise ValueError(f"Unknown OpenAI-compatible provider: {provider}")
        base_url, model = cfg["base_url"], cfg["model"]

    base, _ = os.path.splitext(file_path)
    audio_path = base + "_audio.mp3"
    extract_audio(file_path, audio_path, register_proc=register_proc)

    if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
    transcript_data = transcribe_with_faster_whisper(audio_path, karaoke=True, is_cancelled=is_cancelled, model_size=whisper_model)

    if isinstance(transcript_data, dict):
        subtitle_path = base + ".words.json"
        with open(subtitle_path, "w", encoding="utf-8") as f:
            json.dump(transcript_data, f)
        transcript_text = build_srt_from_segments(transcript_data.get("segments", []))
    else:
        subtitle_path = base + ".srt"
        transcript_text = str(transcript_data)
        with open(subtitle_path, "w", encoding="utf-8") as f:
            f.write(transcript_text)

    if is_cancelled and is_cancelled(): raise Exception("Cancelled by user")
    # Local servers (Ollama/LMStudio) often need no key; the OpenAI client still
    # wants a non-empty string, so fall back to a dummy for the custom provider.
    effective_key = api_key or "-" if provider == "custom" else api_key
    highlights = get_highlights(
        transcript_text, effective_key, extra_prompt,
        base_url=base_url, model=model, limit=limit
    )

    return {
        "transcript": transcript_text,
        "highlights": highlights,
        "subtitle_path": subtitle_path,
    }


def process_with_deepseek(file_path: str, api_key: str, karaoke: bool = False, extra_prompt: str = "", limit: int = 3, is_cancelled: callable = None, register_proc: callable = None, whisper_model: str = "small") -> dict:
    """Back-compat wrapper -> process_with_openai_compatible(..., "deepseek")."""
    return process_with_openai_compatible(file_path, api_key, "deepseek", karaoke=karaoke, extra_prompt=extra_prompt, limit=limit, is_cancelled=is_cancelled, register_proc=register_proc, whisper_model=whisper_model)

def fetch_provider_models(provider: str, api_key: str) -> list:
    """Query provider API for available models."""
    try:
        if provider == "gemini":
            from google import genai
            client = genai.Client(api_key=api_key)
            result = []
            for m in client.models.list():
                name = getattr(m, "name", "") or ""
                if not name:
                    continue
                clean_name = name.removeprefix("models/") if hasattr(name, "removeprefix") else name.replace("models/", "")
                
                # In google-genai SDK, field is supported_actions (e.g. ['generateContent'])
                # In older google-generativeai, field was supported_generation_methods
                actions = getattr(m, 'supported_actions', None) or getattr(m, 'supported_generation_methods', None) or []
                actions_lower = [str(a).lower() for a in actions]
                
                is_content_gen = any("generatecontent" in a or "generate_content" in a for a in actions_lower)
                is_gemini_chat = clean_name.startswith("gemini-") and not any(skip in clean_name for skip in ["embedding", "imagen", "aqa", "realtime", "live", "bidi"])
                
                if is_content_gen or (not actions and is_gemini_chat):
                    display = getattr(m, 'display_name', None) or clean_name
                    result.append({
                        "id": clean_name,
                        "label": f"{display} ({clean_name})" if display and display != clean_name else clean_name
                    })
            return result
        elif provider in OPENAI_COMPAT_PROVIDERS or provider == "openai":
            cfg = OPENAI_COMPAT_PROVIDERS.get(provider)
            base_url = cfg["base_url"] if cfg else None
            client = OpenAI(
                api_key=api_key,
                base_url=base_url,
                timeout=15.0,
                default_headers=BROWSER_HEADERS
            ) if base_url else OpenAI(
                api_key=api_key,
                timeout=15.0,
                default_headers=BROWSER_HEADERS
            )
            models_resp = client.models.list()
            data = models_resp.data if hasattr(models_resp, "data") else models_resp
            result = []
            for m in data:
                m_id = getattr(m, "id", None) or str(m)
                if provider == "openai":
                    # Filter out non-chat / audio / image / embedding models
                    if any(skip in m_id for skip in ["whisper", "tts", "dall-e", "embedding", "moderation", "davinci", "babbage", "curie", "ada", "realtime"]):
                        continue
                result.append({"id": m_id, "label": m_id})
            return result
    except Exception as e:
        log_error("ai_utils.fetch_provider_models", f"Failed to fetch models for {provider}: {e}")
    return []

def ping_provider(provider: str, api_key: str, custom_base_url: str = None, custom_model_name: str = None, model: str = None) -> None:
    """Pre-flight check to fail-fast on invalid keys, bad URLs or exhausted quotas."""
    if provider in ("manual_ai", "manual"):
        return
    if provider == "custom":
        if not custom_base_url or not custom_model_name:
            raise Exception("Custom provider requires a Base URL and Model Name.")
        try:
            # api_key is optional for local servers; the client needs a non-empty string.
            client = OpenAI(api_key=api_key or "-", base_url=custom_base_url, timeout=10.0, default_headers=BROWSER_HEADERS)
            client.chat.completions.create(
                model=custom_model_name,
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=1,
            )
        except Exception as e:
            if _is_transient(e):
                return
            msg = getattr(e, "message", None) or str(e)
            raise Exception(f"AI Provider Error: {msg}")
        return

    if not api_key:
        raise Exception(f"API Key untuk provider '{provider}' kosong. Jika Anda menggunakan proxy lain, pastikan Anda telah memilih 'Custom OpenAI Compatible' di Pengaturan.")

    try:
        if provider.startswith("gemini"):
            client = genai.Client(api_key=api_key)
            model_name = model or "gemini-3.6-flash"
            if model_name.startswith("models/"):
                model_name = model_name[7:]
            # We use genai's built-in timeout via http_options if available, or rely on normal timeout
            try:
                client.models.generate_content(
                    model=model_name,
                    contents="ping",
                    config=types.GenerateContentConfig(max_output_tokens=1)
                )
            except Exception as e:
                # Fallback if the default 3.6 is not available in their region
                if model_name == "gemini-3.6-flash":
                    client.models.generate_content(
                        model="gemini-3.5-flash-lite",
                        contents="ping",
                        config=types.GenerateContentConfig(max_output_tokens=1)
                    )
                else:
                    raise e
        else:
            cfg = OPENAI_COMPAT_PROVIDERS.get(provider)
            if cfg:
                client = OpenAI(api_key=api_key, base_url=cfg["base_url"], timeout=10.0, default_headers=BROWSER_HEADERS)
                effective_model = model or cfg["model"]
            else:
                client = OpenAI(api_key=api_key, timeout=10.0, default_headers=BROWSER_HEADERS)
                effective_model = model or "gpt-4o-mini"
            
            client.chat.completions.create(
                model=effective_model,
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=1
            )
    except Exception as e:
        if _is_transient(e):
            # Transient error (server overloaded, etc.) - let it pass.
            # The actual job uses retry logic, so it might succeed later.
            return
            
        msg = getattr(e, "message", None) or str(e)
        raise Exception(f"AI Provider Error: {msg}")

def correct_subtitle_words_with_ai(words: list, provider: str, api_key: str, model: str = None, custom_base_url: str = None, custom_model_name: str = None) -> list:
    import json
    from backend.logger import log_ai, log_error
    
    prompt = (
        "You are a subtitle editor. Here is a JSON array of video subtitles. "
        "Correct any spelling, grammar, or punctuation errors. KEEP the exact JSON format. "
        "DO NOT change the 'start' or 'end' properties. Return ONLY the valid JSON array "
        "without markdown wrapping.\n\nSubtitles:\n" + json.dumps(words)
    )

    try:
        if provider == "gemini":
            from google import genai
            from google.genai import types
            client = genai.Client(api_key=api_key)
            gemini_model = model or "gemini-3.6-flash"
            if gemini_model.startswith("models/"):
                gemini_model = gemini_model[7:]
            
            response = _with_retry(lambda: client.models.generate_content(
                model=gemini_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                )
            ))
            response_text = response.text
            log_ai("gemini", gemini_model, prompt, response_text)
        else:
            from openai import OpenAI
            effective_base_url = custom_base_url
            effective_model = model or custom_model_name
            
            if provider in OPENAI_COMPAT_PROVIDERS:
                cfg = OPENAI_COMPAT_PROVIDERS[provider]
                effective_base_url = effective_base_url or cfg["base_url"]
                effective_model = effective_model or cfg["model"]
                
            client = OpenAI(api_key=api_key or "-", base_url=effective_base_url, default_headers=BROWSER_HEADERS) if effective_base_url else OpenAI(api_key=api_key, default_headers=BROWSER_HEADERS)
            model_name = effective_model or "gpt-4o-mini"
            
            response = _with_retry(lambda: client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "You are a professional subtitle editor. Always return strictly valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                response_format={"type": "json_object"} if "gpt" in model_name else None,
            ))
            response_text = response.choices[0].message.content
            log_ai("openai_compatible" if effective_base_url else "openai", model_name, prompt, response_text)
            
        cleaned_response = _clean_json_response(response_text)
        parsed = json.loads(cleaned_response)
        
        # Sometimes the AI wraps it in an object like {"words": [...]}
        if isinstance(parsed, dict) and "words" in parsed:
            return parsed["words"]
        elif isinstance(parsed, list):
            return parsed
        else:
            raise ValueError("Unexpected JSON structure returned from AI")
            
    except Exception as e:
        log_error("ai_utils.correct_subtitle_words_with_ai", f"Failed to correct subtitle: {e}")
        raise e

