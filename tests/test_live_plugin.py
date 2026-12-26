"""Live tests, skipped unless GMI_CLOUD_LIVE=1 and a key is set."""

import os
import tempfile
import unittest
from pathlib import Path

from ovos_tts_plugin_gmicloud import GmicloudTTSPlugin


@unittest.skipUnless(
    os.environ.get("GMI_CLOUD_LIVE") == "1" and os.environ.get("GMI_CLOUD_API_KEY"),
    "live GMI Cloud test not enabled",
)
class LivePluginTests(unittest.TestCase):
    def test_live_inworld(self):
        plugin = GmicloudTTSPlugin(
            config={"model": "inworld-tts-2", "voice": "Dennis", "lang": "en-us"}
        )
        plugin.validator.validate()
        with tempfile.TemporaryDirectory() as tmp:
            path, phonemes = plugin.get_tts(
                "Hello from OpenVoiceOS.", str(Path(tmp) / "a.wav")
            )
            self.assertIsNone(phonemes)
            self.assertGreater(Path(path).stat().st_size, 1000)


if __name__ == "__main__":
    unittest.main()
