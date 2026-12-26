"""OpenVoiceOS text-to-speech plugin for GMI Cloud speech models.

One plugin covers the speech model families served by GMI Cloud's
request-queue API: Inworld Realtime TTS, MiniMax speech synthesis and
Resemble AI Chatterbox. The request shape is picked from the model id,
synchronous and queued responses are both resolved, and the returned
WAV audio is written to the file OpenVoiceOS asks for.
"""

from __future__ import annotations

import copy
import io
import ipaddress
import json
import math
import os
import socket
import tempfile
import time
import urllib.error
import urllib.request
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from ovos_plugin_manager.templates.tts import TTS, TTSValidator
from ovos_utils import classproperty

QUEUE_PATH = "/api/v1/ie/requestqueue/apikey/requests"
DEFAULT_BASE_URL = "https://console.gmicloud.ai"
DEFAULT_MODEL = "inworld-tts-2"
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_JSON_BYTES = 1024 * 1024
TERMINAL_FAILURES = {
    "failed",
    "failure",
    "cancelled",
    "canceled",
    "error",
    "timeout",
    "timed_out",
}
RESERVED_PAYLOAD_KEYS = {
    "text",
    "data",
    "voice_id",
    "voice_uuid",
    "audio_encoding",
    "format",
    "output_format",
    "speed",
    "speaking_rate",
    "temperature",
    "timestamp_type",
}

# An opener takes (request, timeout_seconds) and returns a response object
# with .status, .read(n) and context-manager support, like urllib's opener.
Opener = Callable[[urllib.request.Request, float], Any]


class GmicloudTTSError(RuntimeError):
    """GMI Cloud synthesis failure, with the HTTP status when one was returned."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def model_family(model: str) -> str:
    """Return the GMI Cloud request family for a model id."""
    lowered = model.lower()
    if lowered.startswith("minimax-tts"):
        return "minimax"
    if lowered.startswith("chatterbox"):
        return "chatterbox"
    return "inworld"


def default_voice(model: str) -> str | None:
    """Return the family default voice, or None when a voice is required."""
    family = model_family(model)
    if family == "minimax":
        return "English_expressive_narrator"
    if family == "chatterbox":
        return None
    return "Dennis"


def build_payload(
    text: str, config: dict[str, Any], voice: str | None
) -> dict[str, Any]:
    """Build one GMI Cloud request payload for the configured model family."""
    model = str(config.get("model") or DEFAULT_MODEL)
    family = model_family(model)
    chosen_voice = voice or config.get("voice") or default_voice(model)
    speed = float(config.get("speed", 1.0))

    if family == "minimax":
        payload: dict[str, Any] = {"text": text, "speed": speed, "format": "wav"}
        if chosen_voice:
            payload["voice_id"] = chosen_voice
    elif family == "chatterbox":
        if not chosen_voice:
            raise ValueError(
                "Chatterbox models require the voice setting to contain a "
                "Resemble voice UUID"
            )
        payload = {"data": text, "voice_uuid": chosen_voice, "output_format": "wav"}
    else:
        payload = {"text": text, "audio_encoding": "WAV", "speaking_rate": speed}
        if chosen_voice:
            payload["voice_id"] = chosen_voice
        if config.get("temperature") is not None:
            payload["temperature"] = config["temperature"]
        if config.get("timestamp_type") is not None:
            payload["timestamp_type"] = config["timestamp_type"]

    extra_payload = config.get("extra_payload") or {}
    if not isinstance(extra_payload, dict):
        raise TypeError("extra_payload must be an object")
    reserved = RESERVED_PAYLOAD_KEYS.intersection(extra_payload)
    if reserved:
        raise ValueError(
            "extra_payload must not override reserved fields: "
            + ", ".join(sorted(reserved))
        )
    payload.update(copy.deepcopy(extra_payload))
    return payload


def extract_audio_urls(data: dict[str, Any]) -> list[str]:
    """Extract audio URL candidates, WAV-looking media first."""
    outcome = data.get("outcome")
    if not isinstance(outcome, dict):
        return []
    urls: list[str] = []
    audio_url = outcome.get("audio_url")
    if isinstance(audio_url, str) and audio_url:
        urls.append(audio_url)
    for key in ("media_urls", "medias", "media"):
        items = outcome.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            url = (
                item
                if isinstance(item, str)
                else item.get("url")
                if isinstance(item, dict)
                else None
            )
            if isinstance(url, str) and url and url not in urls:
                urls.append(url)
    return sorted(
        urls, key=lambda u: 0 if urlparse(u).path.lower().endswith(".wav") else 1
    )


def extract_audio_url(data: dict[str, Any]) -> str | None:
    """Extract the first audio URL from a GMI Cloud queue response."""
    urls = extract_audio_urls(data)
    return urls[0] if urls else None


# RFC 2544 benchmarking range. Proxied setups commonly hand out synthetic
# fake-IP answers from this range for public hostnames while the proxy
# resolves the real address, so it is the one non-global range a proxied
# hostname may resolve to locally.
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _https_proxy_handles(parsed: Any, host: str) -> bool:
    """Return True when urllib will send this URL through an HTTPS proxy.

    The default opener is built with urllib's environment ProxyHandler.
    ProxyHandler checks proxy_bypass against the request host including an
    explicit port, so the same host:port form is checked here; a
    port-qualified NO_PROXY entry must not make this check believe a
    direct connection will be proxied.
    """
    proxies = urllib.request.getproxies()
    if "https" not in proxies:
        return False
    try:
        port = parsed.port
    except ValueError:
        port = None
    bypass_host = host
    if port is not None:
        bypass_host = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return not urllib.request.proxy_bypass(bypass_host)


def _check_public_https_url(url: str, resolve: bool = False) -> None:
    parsed = urlparse(url)
    raw_host = parsed.hostname or ""
    host = raw_host.rstrip(".")
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise GmicloudTTSError("GMI Cloud returned an invalid audio URL")
    if host == "localhost" or host.endswith(
        (".localhost", ".local", ".internal", ".home.arpa")
    ):
        raise GmicloudTTSError("GMI Cloud returned a non-public audio URL")
    try:
        # Literal addresses are checked even when proxied: a proxy asked to
        # fetch a private literal would still reach that private target.
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        # Noncanonical numeric forms (2130706433, 0x7f000001, 0177.0.0.1)
        # are not IP literals to ipaddress but some resolvers and proxies
        # still read them as addresses. No real media hostname looks like
        # one, so reject them instead of trusting resolution to catch them.
        labels = host.split(".")
        if len(labels) < 2:
            # Single-label names resolve through search domains to
            # intranet hosts; no public media hostname is single-label.
            raise GmicloudTTSError("GMI Cloud returned a non-public audio URL")
        if all(
            label.isdigit() or (label.lower().startswith("0x") and len(label) > 2)
            for label in labels
        ):
            raise GmicloudTTSError("GMI Cloud returned a non-public audio URL")
        addresses = []
        if resolve:
            # Raw host, trailing dot included, matches the request host
            # urllib checks NO_PROXY against.
            proxied = _https_proxy_handles(parsed, raw_host)
            try:
                infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            except OSError as error:
                if not proxied:
                    raise GmicloudTTSError(
                        "GMI Cloud audio host could not be resolved"
                    ) from error
                # The proxy resolves the hostname itself; a local resolver
                # that cannot answer does not make the URL non-public.
                infos = []
            for info in infos:
                try:
                    addresses.append(ipaddress.ip_address(info[4][0]))
                except ValueError:
                    pass
            if proxied:
                # The proxy, not the local answer, is connected to. Allow
                # global answers and synthetic fake-IP answers, but a
                # local answer in a real private, loopback or link-local
                # range still marks the hostname as non-public.
                addresses = [
                    address for address in addresses if address not in _FAKE_IP_NETWORK
                ]
    if any(not address.is_global for address in addresses):
        raise GmicloudTTSError("GMI Cloud returned a non-public audio URL")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """HTTPS-only redirects; Authorization never crosses hosts."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_https_url(newurl, resolve=True)
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if (
            request is not None
            and urlparse(newurl).hostname != urlparse(req.full_url).hostname
        ):
            request.remove_header("Authorization")
        return request


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized config copy, raising ValueError on bad settings."""
    normalized = dict(config)
    for key in ("api_key", "model", "voice", "timestamp_type", "base_url", "lang"):
        if isinstance(normalized.get(key), str):
            normalized[key] = normalized[key].strip()

    api_key = (
        normalized.get("api_key")
        or os.environ.get("GMI_CLOUD_API_KEY")
        or os.environ.get("GMI_API_KEY")
    )
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError(
            "api_key is required: set it in the plugin config or the "
            "GMI_CLOUD_API_KEY environment variable"
        )
    if any(char.isspace() or ord(char) < 32 for char in api_key.strip()):
        raise ValueError("api_key must not contain whitespace or control characters")
    normalized["api_key"] = api_key.strip()

    lang = normalized.get("lang")
    if lang is not None:
        if not isinstance(lang, str) or lang.strip().lower() != "en-us":
            raise ValueError("lang must be en-us, the language this plugin advertises")
        normalized["lang"] = "en-us"

    model = normalized.get("model") or DEFAULT_MODEL
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    normalized["model"] = model.strip()

    voice = normalized.get("voice")
    if voice is not None and (not isinstance(voice, str) or not voice.strip()):
        raise ValueError("voice must be a non-empty string when set")
    family = model_family(normalized["model"])
    if family == "chatterbox" and not voice:
        raise ValueError(
            "Chatterbox models require the voice setting to contain a "
            "Resemble voice UUID"
        )

    speed = normalized.get("speed", 1.0)
    if (
        isinstance(speed, bool)
        or not isinstance(speed, (int, float))
        or not math.isfinite(float(speed))
        or not 0.25 <= float(speed) <= 4.0
        or (family == "minimax" and not 0.5 <= float(speed) <= 2.0)
        or (family == "chatterbox" and float(speed) != 1.0)
    ):
        raise ValueError(
            "speed must be 0.25 to 4.0, 0.5 to 2.0 for MiniMax, and 1.0 for Chatterbox"
        )
    normalized["speed"] = float(speed)

    if family != "inworld" and (
        normalized.get("temperature") is not None
        or normalized.get("timestamp_type") is not None
    ):
        raise ValueError("temperature and timestamp_type apply to Inworld models only")
    temperature = normalized.get("temperature")
    if temperature is not None and (
        isinstance(temperature, bool)
        or not isinstance(temperature, (int, float))
        or not math.isfinite(float(temperature))
        or not 0.0 <= float(temperature) <= 2.0
    ):
        raise ValueError("temperature must be from 0.0 to 2.0 when set")

    timestamp_type = normalized.get("timestamp_type")
    if timestamp_type is not None and timestamp_type not in ("WORD", "CHARACTER"):
        raise ValueError("timestamp_type must be WORD or CHARACTER")

    base_url = normalized.get("base_url") or DEFAULT_BASE_URL
    parsed = urlparse(base_url) if isinstance(base_url, str) else None
    if (
        parsed is None
        or parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("base_url must be an HTTPS origin URL")
    try:
        _ = parsed.port
    except ValueError as error:
        raise ValueError("base_url port is invalid") from error
    normalized["base_url"] = base_url.rstrip("/")

    poll_interval = normalized.get("poll_interval_secs", 2.0)
    if (
        isinstance(poll_interval, bool)
        or not isinstance(poll_interval, (int, float))
        or not math.isfinite(float(poll_interval))
        or not 0 < float(poll_interval) <= 30
    ):
        raise ValueError("poll_interval_secs must be greater than 0 and at most 30")
    normalized["poll_interval_secs"] = float(poll_interval)

    poll_attempts = normalized.get("poll_attempts", 90)
    if (
        isinstance(poll_attempts, bool)
        or not isinstance(poll_attempts, int)
        or not 1 <= poll_attempts <= 300
    ):
        raise ValueError("poll_attempts must be an integer from 1 to 300")
    if poll_attempts * float(poll_interval) > 600:
        raise ValueError(
            "poll_attempts times poll_interval_secs must not exceed 600 seconds"
        )
    normalized["poll_attempts"] = poll_attempts

    timeout_secs = normalized.get("timeout_secs", 60.0)
    if (
        isinstance(timeout_secs, bool)
        or not isinstance(timeout_secs, (int, float))
        or not math.isfinite(float(timeout_secs))
        or not 0 < float(timeout_secs) <= 120
    ):
        raise ValueError("timeout_secs must be greater than 0 and at most 120")
    normalized["timeout_secs"] = float(timeout_secs)

    extra_payload = normalized.get("extra_payload") or {}
    if not isinstance(extra_payload, dict):
        raise TypeError("extra_payload must be an object")
    reserved = RESERVED_PAYLOAD_KEYS.intersection(extra_payload)
    if reserved:
        raise ValueError(
            "extra_payload must not override reserved fields: "
            + ", ".join(sorted(reserved))
        )
    try:
        json.dumps(extra_payload)
    except (TypeError, ValueError) as error:
        raise ValueError("extra_payload must be JSON serializable") from error
    normalized["extra_payload"] = copy.deepcopy(extra_payload)
    return normalized


def check_wav(wav_bytes: bytes) -> None:
    """Raise GmicloudTTSError unless the bytes are readable WAV audio."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_rate = wav_file.getframerate()
            frames = wav_file.getnframes()
            sample_width = wav_file.getsampwidth()
            audio = wav_file.readframes(frames)
    except (EOFError, wave.Error) as error:
        raise GmicloudTTSError(
            f"GMI Cloud returned malformed WAV audio: {error}"
        ) from error
    if not 1 <= channels <= 2 or not 8000 <= sample_rate <= 192000 or frames < 1:
        raise GmicloudTTSError("GMI Cloud returned WAV audio outside supported bounds")
    if len(audio) != frames * channels * sample_width:
        raise GmicloudTTSError("GMI Cloud returned truncated WAV audio")


class GmicloudClient:
    """Synchronous GMI Cloud request-queue client."""

    def __init__(self, config: dict[str, Any], opener: Opener | None = None) -> None:
        self.config = validate_config(config)
        self._opener = opener or self._urlopen

    @staticmethod
    def _urlopen(request: urllib.request.Request, timeout: float) -> Any:
        opener = urllib.request.build_opener(_SafeRedirectHandler())
        return opener.open(request, timeout=timeout)

    def synthesize(self, text: str, voice: str | None = None) -> bytes:
        """Synthesize text and return validated WAV bytes."""
        if not text or not text.strip():
            raise ValueError("text must not be empty")
        if voice is not None and (not isinstance(voice, str) or not voice.strip()):
            raise ValueError("voice must be a non-empty string when set")
        voice = voice.strip() if isinstance(voice, str) else None
        body = {
            "model": self.config["model"],
            "payload": build_payload(text, self.config, voice),
        }
        data = self._request_json("POST", QUEUE_PATH, body, "synthesis request")
        data, audio_urls = self._resolve_result(data)
        if not audio_urls:
            raise GmicloudTTSError(
                self._safe_error_text(
                    "GMI Cloud TTS failed: "
                    f"status={data.get('status')!r}, request_id={data.get('request_id')!r}"
                )
            )
        last_error: Exception | None = None
        for audio_url in audio_urls:
            try:
                wav_bytes = self._download_audio(audio_url)
                check_wav(wav_bytes)
                return wav_bytes
            except GmicloudTTSError as error:
                last_error = error
        raise GmicloudTTSError(
            self._safe_error_text(f"GMI Cloud TTS audio unusable: {last_error}")
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config['api_key']}",
            "Content-Type": "application/json",
        }

    def _safe_error_text(self, text: str) -> str:
        secret = self.config.get("api_key") or ""
        safe = text.replace(secret, "***") if secret else text
        return safe[:500]

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        operation: str,
    ) -> dict[str, Any]:
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            f"{self.config['base_url']}{path}",
            data=raw,
            headers=self._headers(),
            method=method,
        )
        try:
            with self._opener(request, self.config["timeout_secs"]) as response:
                status = response.status
                payload = self._read_bounded(response, MAX_JSON_BYTES, operation)
        except urllib.error.HTTPError as error:
            detail = self._safe_error_text(self._read_error(error))
            raise GmicloudTTSError(
                f"GMI Cloud {operation} error: HTTP {error.code} - {detail}",
                status=error.code,
            ) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise GmicloudTTSError(
                f"GMI Cloud {operation} error: {self._safe_error_text(str(error))}"
            ) from error
        if not 200 <= status < 300:
            detail = self._safe_error_text(payload.decode("utf-8", "replace"))
            raise GmicloudTTSError(
                f"GMI Cloud {operation} error: HTTP {status} - {detail}",
                status=status,
            )
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise GmicloudTTSError(
                f"GMI Cloud {operation} returned malformed JSON"
            ) from error
        if not isinstance(data, dict):
            raise GmicloudTTSError(
                f"GMI Cloud {operation} returned a non-object JSON body"
            )
        return data

    @staticmethod
    def _read_error(error: urllib.error.HTTPError) -> str:
        try:
            return error.read(8192).decode("utf-8", "replace")
        except (OSError, ValueError):
            return ""

    def _read_bounded(self, response: Any, limit: int, operation: str) -> bytes:
        chunks = []
        total = 0
        deadline = time.monotonic() + self.config["timeout_secs"]
        while True:
            if time.monotonic() > deadline:
                raise GmicloudTTSError(f"GMI Cloud {operation} timed out")
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise GmicloudTTSError(f"GMI Cloud {operation} response is too large")
            chunks.append(chunk)
        return b"".join(chunks)

    def _resolve_result(self, data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        audio_urls = extract_audio_urls(data)
        request_id = data.get("request_id")
        status = str(data.get("status") or "").strip().lower()
        if audio_urls or status in TERMINAL_FAILURES or not request_id:
            return data, audio_urls

        attempts = self.config["poll_attempts"]
        interval = self.config["poll_interval_secs"]
        deadline = time.monotonic() + attempts * interval + self.config["timeout_secs"]
        last_error: GmicloudTTSError | None = None
        for _ in range(attempts):
            if time.monotonic() > deadline:
                raise GmicloudTTSError("GMI Cloud TTS queue polling timed out")
            time.sleep(interval)
            try:
                data = self._request_json(
                    "GET",
                    f"{QUEUE_PATH}/{quote(str(request_id), safe='')}",
                    None,
                    "status poll",
                )
            except GmicloudTTSError as error:
                if error.status in (401, 402, 403, 404):
                    raise
                last_error = error
                continue
            audio_urls = extract_audio_urls(data)
            status = str(data.get("status") or "").strip().lower()
            if audio_urls or status in TERMINAL_FAILURES:
                return data, audio_urls
        if last_error is not None:
            raise last_error
        return data, audio_urls

    def _download_audio(self, audio_url: str) -> bytes:
        _check_public_https_url(audio_url, resolve=self._opener == self._urlopen)
        request = urllib.request.Request(audio_url, method="GET")
        try:
            with self._opener(request, self.config["timeout_secs"]) as response:
                status = response.status
                chunks = [
                    self._read_bounded(response, MAX_AUDIO_BYTES, "audio download")
                ]
        except urllib.error.HTTPError as error:
            detail = self._safe_error_text(self._read_error(error))
            raise GmicloudTTSError(
                f"GMI Cloud audio download error: HTTP {error.code} - {detail}",
                status=error.code,
            ) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise GmicloudTTSError(
                f"GMI Cloud audio download error: {self._safe_error_text(str(error))}"
            ) from error
        if not 200 <= status < 300:
            detail = self._safe_error_text(b"".join(chunks).decode("utf-8", "replace"))
            raise GmicloudTTSError(
                f"GMI Cloud audio download error: HTTP {status} - {detail}",
                status=status,
            )
        return b"".join(chunks)


class GmicloudTTSValidator(TTSValidator):
    """Fail fast on config that cannot produce one valid GMI Cloud request."""

    def __init__(self, tts: Any) -> None:
        super().__init__(tts)
        self._plugin = tts

    def validate_instance(self) -> None:
        validate_config(getattr(self._plugin, "config", None) or {})

    def validate_lang(self) -> None:
        lang = (getattr(self._plugin, "config", None) or {}).get("lang")
        if lang is not None and str(lang).strip().lower() != "en-us":
            raise ValueError("lang must be en-us, the language this plugin advertises")


class GmicloudTTSPlugin(TTS):
    """OpenVoiceOS TTS plugin backed by GMI Cloud speech models."""

    def __init__(
        self, config: dict[str, Any] | None = None, opener: Opener | None = None
    ):
        super().__init__(
            config=config, validator=GmicloudTTSValidator(self), audio_ext="wav"
        )
        self._opener = opener
        self._client: GmicloudClient | None = None
        self._client_config: dict[str, Any] | None = None

    @classproperty
    def available_languages(cls) -> set[str]:
        return {"en-us"}

    def _get_client(self) -> GmicloudClient:
        config = copy.deepcopy(self.config or {})
        if self._client is None or config != self._client_config:
            self._client = GmicloudClient(config, opener=self._opener)
            self._client_config = config
        return self._client

    def get_tts(
        self,
        sentence: str,
        wav_file: str,
        lang: str | None = None,
        voice: str | None = None,
    ) -> tuple[str, None]:
        """Synthesize sentence, write WAV audio to wav_file, return its path."""
        if lang is not None and str(lang).strip().lower() != "en-us":
            raise ValueError("lang must be en-us, the language this plugin advertises")
        wav_bytes = self._get_client().synthesize(sentence, voice=voice)
        destination = Path(wav_file)
        parent = (
            destination.parent
            if str(destination.parent) not in ("", ".")
            else Path(".")
        )
        parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(dir=str(parent), suffix=".wav.tmp")
        try:
            with os.fdopen(handle, "wb") as temp_file:
                temp_file.write(wav_bytes)
            os.replace(temp_name, destination)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return str(destination), None


GmicloudTTSConfig = {
    "en-us": [
        {
            "lang": "en-us",
            "display_name": "GMI Cloud (en-us)",
            "priority": 50,
            "offline": False,
        }
    ]
}

__all__ = [
    "GmicloudClient",
    "GmicloudTTSConfig",
    "GmicloudTTSError",
    "GmicloudTTSPlugin",
    "GmicloudTTSValidator",
    "build_payload",
    "check_wav",
    "default_voice",
    "extract_audio_url",
    "extract_audio_urls",
    "model_family",
    "validate_config",
]
