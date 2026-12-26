# ovos-tts-plugin-gmicloud

An OpenVoiceOS text-to-speech plugin for GMI Cloud's multimodal inference
engine. Community-maintained by @Jayanng (GMI Cloud Ambassador). This is not
an official GMI Cloud or OpenVoiceOS project.

One plugin covers the speech model families behind GMI Cloud's request-queue
API: Inworld Realtime TTS, MiniMax speech synthesis and Resemble AI
Chatterbox. The plugin picks each family's request shape from the model id
and resolves both synchronous and queued responses to WAV audio.

## Models

| Model id | Family | Default voice |
| --- | --- | --- |
| `inworld-tts-2` | Inworld | `Dennis` |
| `minimax-tts-speech-2.8-turbo` | MiniMax | `English_expressive_narrator` |
| `Chatterbox-tts` | Chatterbox | your Resemble `voice_uuid`, set as `voice` |

Live-verified through this plugin on 2026-12-26: Inworld and MiniMax
above, one 41-character sentence each, WAV returned through `get_tts()`.
Chatterbox is mapped but not live-verified through this plugin. See
`MODELS.md`. Only `en-us` is advertised until another language is proven
live.

Any GMI Cloud audio model id can be set through `model`. Ids that match
neither the MiniMax nor the Chatterbox prefix use the Inworld request shape.
Provider-specific fields pass through `extra_payload`, apart from the fields
the plugin owns (`text`, `voice_id`, `speed` and the rest of the reserved
set), which are rejected so a request can never carry two meanings.

## Install

```bash
pip install ovos-tts-plugin-gmicloud
```

Install into the same Python environment OpenVoiceOS runs in, so the plugin
manager can discover the `opm.tts` entry point. You also need a GMI Cloud
API key from the [GMI Cloud console](https://console.gmicloud.ai/).

## Configure

Add the plugin to `~/.config/mycroft/mycroft.conf`:

```json
{
  "tts": {
    "module": "ovos-tts-plugin-gmicloud",
    "ovos-tts-plugin-gmicloud": {
      "api_key": "your GMI Cloud API key",
      "model": "inworld-tts-2",
      "voice": "Dennis",
      "lang": "en-us"
    }
  }
}
```

The API key can also come from the `GMI_CLOUD_API_KEY` environment variable
(`GMI_API_KEY` works too), so it never has to sit in the config file.

## Settings

| Setting | Default | Description |
| --- | --- | --- |
| `api_key` | environment | GMI Cloud API key |
| `model` | `inworld-tts-2` | Any GMI Cloud audio model id |
| `voice` | per family | Inworld voice id, MiniMax voice id, or Resemble voice UUID for Chatterbox (required there) |
| `speed` | `1.0` | Speaking-rate multiplier, mapped to each family's rate field |
| `temperature` | model default | Randomness, Inworld family only |
| `timestamp_type` | unset | `WORD` or `CHARACTER` alignment request, Inworld family only |
| `extra_payload` | `{}` | Provider-specific fields merged into the request unchanged |
| `base_url` | `https://console.gmicloud.ai` | GMI Cloud console API base URL |
| `poll_interval_secs` | `2.0` | Seconds between status polls for queued generations |
| `poll_attempts` | `90` | Maximum status polls before giving up |
| `timeout_secs` | `60.0` | Per-request HTTP timeout in seconds |

Invalid settings fail at startup through the plugin validator, with the
setting named in the error. Vendor error text is redacted before it reaches
an exception, so the API key never appears in logs. Returned audio is
checked as complete WAV before it is written atomically to the output
file. Audio downloads are accepted over HTTPS only, up to 25 MiB, from
public hosts; redirects stay on HTTPS and the API key never crosses hosts.

## Use without the full OVOS stack

```python
from ovos_plugin_manager.tts import find_tts_plugins

plugins = find_tts_plugins()
tts_class = plugins["ovos-tts-plugin-gmicloud"]
tts = tts_class(config={"api_key": "your GMI Cloud API key", "lang": "en-us", "voice": "Dennis"})
tts.validator.validate()
tts.get_tts("Hello world", "hello.wav")
```

See `examples/synthesize.py` for a runnable version using the plugin class
directly.

## Development

```bash
python -m pytest tests/test_plugin.py -q
```

The tests run offline against a fake HTTP opener: payload shapes for all
three families, config validation, synchronous and queued responses, HTTP
error redaction, and WAV checking.

## License

Apache-2.0. See `LICENSE`. Speech synthesis runs on GMI Cloud under GMI
Cloud's own terms, and each model family keeps its provider's terms.
