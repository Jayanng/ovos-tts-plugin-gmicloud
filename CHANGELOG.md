# Changelog

## 0.1.1

- Fix audio download rejection in proxied setups whose local DNS returns
  synthetic fake-IP answers for public hosts. When urllib sends the audio
  request through an HTTPS proxy, the proxy resolves the hostname, so the
  local resolver answer is no longer checked. Direct connections still
  reject hostnames resolving to non-public addresses, and literal private
  addresses and localhost are rejected with or without a proxy.

## 0.1.0

- First release. OpenVoiceOS TTS plugin for GMI Cloud speech models through
  the request-queue API, with Inworld, MiniMax and Chatterbox request shapes,
  synchronous and queued response handling, and WAV output.
