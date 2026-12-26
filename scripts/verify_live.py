"""Live check: synthesize one sentence with the configured model.

Requires GMI_CLOUD_API_KEY. Spends GMI credit for one short sentence.
"""

import os
import sys

from ovos_tts_plugin_gmicloud import GmicloudTTSPlugin


def main() -> int:
    if not os.environ.get("GMI_CLOUD_API_KEY"):
        print("Set GMI_CLOUD_API_KEY first.")
        return 2
    plugin = GmicloudTTSPlugin(
        config={"model": "inworld-tts-2", "voice": "Dennis", "lang": "en-us"}
    )
    plugin.validator.validate()
    path, _ = plugin.get_tts("OpenVoiceOS can now speak with GMI Cloud.", "hello.wav")
    print(f"Audio saved to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
