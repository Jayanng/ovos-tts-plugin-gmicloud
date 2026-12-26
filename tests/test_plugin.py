"""Unit tests with a fake HTTP opener. No network and no GMI Cloud calls."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def install_fake_ovos() -> None:
    """Provide the small OVOS surface the plugin imports, for offline tests."""
    if "ovos_plugin_manager.templates.tts" in sys.modules:
        return

    class classproperty:
        def __init__(self, fget):
            self.fget = fget

        def __get__(self, obj, objtype=None):
            return self.fget(objtype or type(obj))

    class TTSValidator:
        def __init__(self, tts):
            self.tts = tts

        def validate(self):
            self.validate_dependencies()
            self.validate_instance()
            self.validate_filename()
            self.validate_lang()
            self.validate_connection()

        def validate_dependencies(self):
            pass

        def validate_instance(self):
            pass

        def validate_filename(self):
            pass

        def validate_lang(self):
            pass

        def validate_connection(self):
            pass

    class TTS:
        def __init__(self, config=None, validator=None, audio_ext="wav"):
            self.config = config or {}
            self.validator = validator or TTSValidator(self)
            self.audio_ext = audio_ext

    ovos_utils = types.ModuleType("ovos_utils")
    ovos_utils.classproperty = classproperty
    templates = types.ModuleType("ovos_plugin_manager.templates")
    tts_module = types.ModuleType("ovos_plugin_manager.templates.tts")
    tts_module.TTS = TTS
    tts_module.TTSValidator = TTSValidator
    manager = types.ModuleType("ovos_plugin_manager")
    sys.modules.setdefault("ovos_utils", ovos_utils)
    sys.modules.setdefault("ovos_plugin_manager", manager)
    sys.modules.setdefault("ovos_plugin_manager.templates", templates)
    sys.modules.setdefault("ovos_plugin_manager.templates.tts", tts_module)


install_fake_ovos()

from ovos_tts_plugin_gmicloud import (
    GmicloudClient,
    GmicloudTTSConfig,
    GmicloudTTSError,
    GmicloudTTSPlugin,
    _check_public_https_url,
    build_payload,
    check_wav,
    default_voice,
    extract_audio_url,
    model_family,
    validate_config,
)

API_KEY = "test-key-value"
BASE_CONFIG = {"api_key": API_KEY, "poll_interval_secs": 0.001, "poll_attempts": 3}


def make_wav(frames: int = 480) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(48000)
        wav_file.writeframes(b"\x01\x00" * frames)
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = io.BytesIO(body)
        self.status = status

    def read(self, size: int = -1) -> bytes:
        return self._body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    """Queue of responses or exceptions, recording every request."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []
        self.timeouts = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        self.timeouts.append(timeout)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def json_response(data: dict, status: int = 200) -> FakeResponse:
    return FakeResponse(json.dumps(data).encode("utf-8"), status=status)


SUCCESS = {"status": "success", "outcome": {"audio_url": "https://media.example/a.wav"}}


class PayloadTests(unittest.TestCase):
    def test_model_family(self):
        self.assertEqual(model_family("inworld-tts-2"), "inworld")
        self.assertEqual(model_family("minimax-tts-speech-2.8-turbo"), "minimax")
        self.assertEqual(model_family("Chatterbox-tts"), "chatterbox")
        self.assertEqual(model_family("future-model"), "inworld")

    def test_default_voices(self):
        self.assertEqual(default_voice("inworld-tts-2"), "Dennis")
        self.assertEqual(
            default_voice("minimax-tts-speech-2.8-turbo"), "English_expressive_narrator"
        )
        self.assertIsNone(default_voice("Chatterbox-tts"))

    def test_inworld_payload(self):
        payload = build_payload("Hello", {"model": "inworld-tts-2"}, None)
        self.assertEqual(
            payload,
            {
                "text": "Hello",
                "audio_encoding": "WAV",
                "speaking_rate": 1.0,
                "voice_id": "Dennis",
            },
        )

    def test_inworld_payload_options_and_voice_override(self):
        config = {
            "model": "inworld-tts-2",
            "voice": "Alex",
            "temperature": 0.7,
            "timestamp_type": "WORD",
            "speed": 1.25,
        }
        payload = build_payload("Hello", config, "Luna")
        self.assertEqual(payload["voice_id"], "Luna")
        self.assertEqual(payload["temperature"], 0.7)
        self.assertEqual(payload["timestamp_type"], "WORD")
        self.assertEqual(payload["speaking_rate"], 1.25)

    def test_minimax_payload(self):
        payload = build_payload(
            "Hello", {"model": "minimax-tts-speech-2.8-turbo", "speed": 1.5}, None
        )
        self.assertEqual(
            payload,
            {
                "text": "Hello",
                "speed": 1.5,
                "format": "wav",
                "voice_id": "English_expressive_narrator",
            },
        )

    def test_chatterbox_payload(self):
        config = {"model": "Chatterbox-tts", "voice": "voice-uuid-1"}
        payload = build_payload("Hello", config, None)
        self.assertEqual(
            payload,
            {"data": "Hello", "voice_uuid": "voice-uuid-1", "output_format": "wav"},
        )

    def test_chatterbox_requires_voice(self):
        with self.assertRaises(ValueError):
            build_payload("Hello", {"model": "Chatterbox-tts"}, None)

    def test_extra_payload_merges(self):
        config = {
            "model": "minimax-tts-speech-2.8-turbo",
            "extra_payload": {"emotion": "happy"},
        }
        self.assertEqual(build_payload("Hi", config, None)["emotion"], "happy")

    def test_extra_payload_reserved_rejected(self):
        config = {"model": "inworld-tts-2", "extra_payload": {"voice_id": "X"}}
        with self.assertRaises(ValueError):
            build_payload("Hi", config, None)

    def test_extract_audio_url_shapes(self):
        self.assertEqual(extract_audio_url(SUCCESS), "https://media.example/a.wav")
        self.assertEqual(
            extract_audio_url({"outcome": {"media_urls": ["https://m.example/b.wav"]}}),
            "https://m.example/b.wav",
        )
        self.assertEqual(
            extract_audio_url(
                {"outcome": {"medias": [{"url": "https://m.example/c.wav"}]}}
            ),
            "https://m.example/c.wav",
        )
        self.assertIsNone(extract_audio_url({"status": "queued"}))
        self.assertIsNone(extract_audio_url({"outcome": {"audio_url": ""}}))


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = validate_config({"api_key": API_KEY})
        self.assertEqual(config["model"], "inworld-tts-2")
        self.assertEqual(config["base_url"], "https://console.gmicloud.ai")
        self.assertEqual(config["poll_attempts"], 90)
        self.assertEqual(config["timeout_secs"], 60.0)

    def test_api_key_from_environment(self):
        with mock.patch.dict(os.environ, {"GMI_CLOUD_API_KEY": "env-key"}, clear=True):
            self.assertEqual(validate_config({})["api_key"], "env-key")

    def test_missing_api_key_rejected(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            validate_config({})

    def test_bad_speed_rejected(self):
        for speed in (0.1, 5.0, "fast", True):
            with self.assertRaises(ValueError):
                validate_config({"api_key": API_KEY, "speed": speed})

    def test_minimax_speed_range(self):
        with self.assertRaises(ValueError):
            validate_config(
                {
                    "api_key": API_KEY,
                    "model": "minimax-tts-speech-2.8-turbo",
                    "speed": 3.0,
                }
            )

    def test_bad_temperature_and_timestamp_rejected(self):
        with self.assertRaises(ValueError):
            validate_config({"api_key": API_KEY, "temperature": 2.5})
        with self.assertRaises(ValueError):
            validate_config({"api_key": API_KEY, "timestamp_type": "SENTENCE"})

    def test_bad_base_url_rejected(self):
        for url in (
            "http://console.gmicloud.ai",
            "https://user:pw@x.example",
            "https://x.example/path",
            "not a url",
        ):
            with self.assertRaises(ValueError):
                validate_config({"api_key": API_KEY, "base_url": url})

    def test_bad_poll_and_timeout_rejected(self):
        for extra in (
            {"poll_attempts": 0},
            {"poll_attempts": 1.5},
            {"poll_interval_secs": 0},
            {"timeout_secs": -1},
        ):
            with self.assertRaises(ValueError):
                validate_config({"api_key": API_KEY, **extra})

    def test_chatterbox_config_requires_voice(self):
        with self.assertRaises(ValueError):
            validate_config({"api_key": API_KEY, "model": "Chatterbox-tts"})

    def test_reserved_extra_payload_rejected_in_config(self):
        with self.assertRaises(ValueError):
            validate_config({"api_key": API_KEY, "extra_payload": {"text": "x"}})


class ClientTests(unittest.TestCase):
    def test_synchronous_success(self):
        opener = FakeOpener([json_response(SUCCESS), FakeResponse(make_wav())])
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        self.assertEqual(client.synthesize("Hello world"), make_wav())
        request = opener.requests[0]
        self.assertEqual(
            request.full_url,
            "https://console.gmicloud.ai/api/v1/ie/requestqueue/apikey/requests",
        )
        self.assertEqual(request.get_header("Authorization"), f"Bearer {API_KEY}")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["model"], "inworld-tts-2")
        self.assertEqual(body["payload"]["voice_id"], "Dennis")
        self.assertEqual(opener.timeouts, [60.0, 60.0])

    def test_queued_polling_success(self):
        opener = FakeOpener(
            [
                json_response({"status": "queued", "request_id": "req-1"}),
                json_response({"status": "dispatched", "request_id": "req-1"}),
                json_response(SUCCESS),
                FakeResponse(make_wav()),
            ]
        )
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        self.assertEqual(client.synthesize("Hello"), make_wav())
        self.assertTrue(opener.requests[1].full_url.endswith("/requests/req-1"))

    def test_failed_status_is_terminal(self):
        opener = FakeOpener([json_response({"status": "failed", "request_id": "r"})])
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        with self.assertRaises(GmicloudTTSError):
            client.synthesize("Hello")
        self.assertEqual(len(opener.requests), 1)

    def test_cancelled_status_is_terminal(self):
        opener = FakeOpener(
            [
                json_response({"status": "queued", "request_id": "r"}),
                json_response({"status": "cancelled", "request_id": "r"}),
            ]
        )
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        with self.assertRaises(GmicloudTTSError):
            client.synthesize("Hello")

    def test_poll_attempts_exhausted(self):
        opener = FakeOpener(
            [json_response({"status": "queued", "request_id": "r"})]
            + [json_response({"status": "queued", "request_id": "r"}) for _ in range(3)]
        )
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        with self.assertRaises(GmicloudTTSError):
            client.synthesize("Hello")

    def test_http_error_redacts_api_key(self):
        error = urllib.error.HTTPError(
            "https://console.gmicloud.ai",
            401,
            "Unauthorized",
            {},
            io.BytesIO(f"bad key {API_KEY}".encode()),
        )
        client = GmicloudClient(BASE_CONFIG, opener=FakeOpener([error]))
        with self.assertRaises(GmicloudTTSError) as caught:
            client.synthesize("Hello")
        self.assertEqual(caught.exception.status, 401)
        self.assertNotIn(API_KEY, str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_poll_auth_error_is_terminal(self):
        error = urllib.error.HTTPError(
            "https://console.gmicloud.ai",
            402,
            "Payment Required",
            {},
            io.BytesIO(b"no credit"),
        )
        opener = FakeOpener(
            [json_response({"status": "queued", "request_id": "r"}), error]
        )
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        with self.assertRaises(GmicloudTTSError) as caught:
            client.synthesize("Hello")
        self.assertEqual(caught.exception.status, 402)
        self.assertEqual(len(opener.requests), 2)

    def test_malformed_json_rejected(self):
        client = GmicloudClient(BASE_CONFIG, opener=FakeOpener([FakeResponse(b"nope")]))
        with self.assertRaises(GmicloudTTSError):
            client.synthesize("Hello")

    def test_http_audio_url_rejected(self):
        data = {
            "status": "success",
            "outcome": {"audio_url": "http://media.example/a.wav"},
        }
        client = GmicloudClient(BASE_CONFIG, opener=FakeOpener([json_response(data)]))
        with self.assertRaises(GmicloudTTSError):
            client.synthesize("Hello")

    def test_malformed_wav_rejected(self):
        opener = FakeOpener([json_response(SUCCESS), FakeResponse(b"not wav data")])
        client = GmicloudClient(BASE_CONFIG, opener=opener)
        with self.assertRaises(GmicloudTTSError):
            client.synthesize("Hello")

    def test_empty_text_rejected(self):
        client = GmicloudClient(BASE_CONFIG, opener=FakeOpener([]))
        with self.assertRaises(ValueError):
            client.synthesize("   ")

    def test_check_wav(self):
        check_wav(make_wav())
        with self.assertRaises(GmicloudTTSError):
            check_wav(b"")


class PluginTests(unittest.TestCase):
    def test_available_languages_and_config(self):
        self.assertEqual(GmicloudTTSPlugin.available_languages, {"en-us"})
        entry = GmicloudTTSConfig["en-us"][0]
        self.assertEqual(entry["lang"], "en-us")
        self.assertFalse(entry["offline"])

    def test_get_tts_writes_wav_file(self):
        opener = FakeOpener([json_response(SUCCESS), FakeResponse(make_wav())])
        plugin = GmicloudTTSPlugin(config=BASE_CONFIG, opener=opener)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "nested" / "hello.wav"
            path, phonemes = plugin.get_tts("Hello world", str(target))
            self.assertEqual(path, str(target))
            self.assertIsNone(phonemes)
            self.assertEqual(target.read_bytes(), make_wav())

    def test_validator_accepts_good_config(self):
        plugin = GmicloudTTSPlugin(config=BASE_CONFIG, opener=FakeOpener([]))
        plugin.validator.validate()

    def test_validator_rejects_missing_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            plugin = GmicloudTTSPlugin(config={}, opener=FakeOpener([]))
            with self.assertRaises(ValueError):
                plugin.validator.validate()

    def test_entry_points_declared(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('[project.entry-points."opm.tts"]', pyproject)
        self.assertIn(
            'ovos-tts-plugin-gmicloud = "ovos_tts_plugin_gmicloud:GmicloudTTSPlugin"',
            pyproject,
        )
        self.assertIn('[project.entry-points."opm.tts.config"]', pyproject)
        self.assertIn(
            '"ovos-tts-plugin-gmicloud.config" = '
            '"ovos_tts_plugin_gmicloud:GmicloudTTSConfig"',
            pyproject,
        )


class AuditRegressionTests(unittest.TestCase):
    def test_truncated_wav_rejected(self):
        with self.assertRaises(GmicloudTTSError):
            check_wav(make_wav()[:60])

    def test_completed_status_with_audio_succeeds(self):
        opener = FakeOpener(
            [
                json_response(
                    {
                        "status": "completed",
                        "outcome": {"audio_url": "https://media.example/a.wav"},
                    },
                    status=201,
                ),
                FakeResponse(make_wav()),
            ]
        )
        self.assertEqual(
            GmicloudClient(BASE_CONFIG, opener=opener).synthesize("Hello"), make_wav()
        )

    def test_terminal_error_status_stops_polling(self):
        opener = FakeOpener(
            [
                json_response({"status": "queued", "request_id": "r"}),
                json_response({"status": "error", "request_id": "r"}),
            ]
        )
        with self.assertRaises(GmicloudTTSError):
            GmicloudClient(BASE_CONFIG, opener=opener).synthesize("Hello")
        self.assertEqual(len(opener.requests), 2)

    def test_success_without_audio_keeps_polling(self):
        opener = FakeOpener(
            [
                json_response({"status": "success", "request_id": "r"}),
                json_response(SUCCESS),
                FakeResponse(make_wav()),
            ]
        )
        self.assertEqual(
            GmicloudClient(BASE_CONFIG, opener=opener).synthesize("Hello"), make_wav()
        )

    def test_private_audio_url_rejected(self):
        opener = FakeOpener(
            [
                json_response(
                    {
                        "status": "success",
                        "outcome": {"audio_url": "https://127.0.0.1/a.wav"},
                    }
                )
            ]
        )
        with self.assertRaises(GmicloudTTSError):
            GmicloudClient(BASE_CONFIG, opener=opener).synthesize("Hello")

    def test_proxied_audio_url_allows_local_fake_ip_dns(self):
        # Proxied setups return synthetic 198.18.0.0/15 answers locally for
        # public hosts while the proxy resolves the real address. The local
        # answer is never connected to, so it must not reject the URL.
        with (
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:3128"},
            ),
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.proxy_bypass",
                return_value=False,
            ),
            mock.patch(
                "ovos_tts_plugin_gmicloud.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("198.18.197.86", 443))],
            ),
        ):
            _check_public_https_url("https://media.example/a.wav", resolve=True)

    def test_proxied_audio_url_private_dns_still_rejected(self):
        with (
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:3128"},
            ),
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.proxy_bypass",
                return_value=False,
            ),
            mock.patch(
                "ovos_tts_plugin_gmicloud.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("192.168.1.1", 443))],
            ),
            self.assertRaises(GmicloudTTSError),
        ):
            _check_public_https_url("https://media.example/a.wav", resolve=True)

    def test_proxy_bypass_checked_with_explicit_port(self):
        # ProxyHandler checks NO_PROXY against host:port, so a
        # port-qualified entry must be seen by this check too.
        bypass = mock.Mock(return_value=True)
        with (
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:3128"},
            ),
            mock.patch("ovos_tts_plugin_gmicloud.urllib.request.proxy_bypass", bypass),
            mock.patch(
                "ovos_tts_plugin_gmicloud.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("10.0.0.1", 443))],
            ),
            self.assertRaises(GmicloudTTSError),
        ):
            _check_public_https_url("https://media.example:8443/a.wav", resolve=True)
        bypass.assert_called_once_with("media.example:8443")

    def test_noncanonical_numeric_audio_host_rejected(self):
        for host in (
            "2130706433",
            "0x7f000001",
            "0177.0.0.1",
            "localhost.",
            "foo.localhost",
            "db.internal",
            "nas.home.arpa",
            "intranet",
        ):
            with self.assertRaises(GmicloudTTSError, msg=host):
                _check_public_https_url(f"https://{host}/a.wav", resolve=True)

    def test_direct_audio_url_private_dns_rejected(self):
        for address in ("198.18.1.1", "10.0.0.1", "192.168.1.1"):
            with (
                mock.patch(
                    "ovos_tts_plugin_gmicloud.urllib.request.getproxies",
                    return_value={},
                ),
                mock.patch(
                    "ovos_tts_plugin_gmicloud.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", (address, 443))],
                ),
                self.assertRaises(GmicloudTTSError, msg=address),
            ):
                _check_public_https_url("https://media.example/a.wav", resolve=True)

    def test_no_proxy_bypass_audio_url_still_dns_checked(self):
        with (
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:3128"},
            ),
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.proxy_bypass",
                return_value=True,
            ),
            mock.patch(
                "ovos_tts_plugin_gmicloud.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("10.0.0.1", 443))],
            ),
            self.assertRaises(GmicloudTTSError),
        ):
            _check_public_https_url("https://media.example/a.wav", resolve=True)

    def test_proxied_literal_private_audio_url_still_rejected(self):
        with (
            mock.patch(
                "ovos_tts_plugin_gmicloud.urllib.request.getproxies",
                return_value={"https": "http://proxy.example:3128"},
            ),
            self.assertRaises(GmicloudTTSError),
        ):
            _check_public_https_url("https://127.0.0.1/a.wav", resolve=True)

    def test_wav_candidate_preferred_over_thumbnail(self):
        opener = FakeOpener(
            [
                json_response(
                    {
                        "status": "success",
                        "outcome": {
                            "media_urls": [
                                "https://media.example/thumb.png",
                                "https://media.example/a.wav",
                            ]
                        },
                    }
                ),
                FakeResponse(make_wav()),
            ]
        )
        self.assertEqual(
            GmicloudClient(BASE_CONFIG, opener=opener).synthesize("Hello"), make_wav()
        )

    def test_config_bounds_and_lang(self):
        for bad in (
            {"poll_interval_secs": 31},
            {"poll_attempts": 301},
            {"timeout_secs": 121},
            {"lang": "de-de"},
            {"api_key": "bad key"},
            {"base_url": "https://x.example:99999"},
            {"extra_payload": {"x": b"bytes"}},
            {"model": "minimax-tts-x", "temperature": 1.0},
            {"model": "Chatterbox-tts", "voice": "uuid", "speed": 2.0},
        ):
            config = dict(BASE_CONFIG)
            config.update(bad)
            with self.assertRaises(ValueError, msg=str(bad)):
                validate_config(config)

    def test_get_tts_rejects_other_lang(self):
        plugin = GmicloudTTSPlugin(config=BASE_CONFIG, opener=FakeOpener([]))
        with self.assertRaises(ValueError):
            plugin.get_tts("Hallo", "x.wav", lang="de-de")

    def test_failure_message_redacts_key(self):
        opener = FakeOpener(
            [json_response({"status": "failed", "request_id": API_KEY})]
        )
        with self.assertRaises(GmicloudTTSError) as caught:
            GmicloudClient(BASE_CONFIG, opener=opener).synthesize("Hello")
        self.assertNotIn(API_KEY, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
