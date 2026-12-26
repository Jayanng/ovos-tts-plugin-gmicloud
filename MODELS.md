# Models

Live-verified through this plugin on 2026-12-26 with the sentence
"OpenVoiceOS can now speak with GMI Cloud." (41 characters):

| Model id | Family | Voice | Result |
| --- | --- | --- | --- |
| `inworld-tts-2` | Inworld | `Dennis` | WAV, 48000 Hz mono, 3.07 s, 3.0 s latency |
| `minimax-tts-speech-2.8-turbo` | MiniMax | `English_expressive_narrator` | WAV, 32000 Hz stereo, 3.41 s, 16.9 s latency |

Mapped but not live-verified through this plugin: Chatterbox
(`Chatterbox-tts`, requires a Resemble voice UUID as `voice`). Other GMI
Cloud audio model ids can be set through `model`; ids matching neither the
MiniMax nor the Chatterbox prefix use the Inworld request shape. Only
`en-us` is advertised until another language is proven live.
