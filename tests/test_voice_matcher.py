import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from voice_command_matcher import VoiceCommandMatcher


class ConfiguredKeywordTests(unittest.TestCase):
    """Every keyword in the default config must map to its command."""
    def setUp(self):
        self.m = VoiceCommandMatcher()

    def cmd(self, text):
        r = self.m.find_matching_command(text)
        return r[0] if r else None

    def test_config_keywords(self):
        for word, expected in [("next", "next"), ("forward", "next"), ("advance", "next"),
                               ("back", "back"), ("previous", "back"), ("backward", "back"),
                               ("pause", "pause"), ("stop", "pause"), ("halt", "pause"),
                               ("resume", "resume"), ("play", "resume"), ("go", "resume"), ("start", "resume")]:
            self.assertEqual(self.cmd(word), expected, word)

    def test_unrelated_speech_ignored(self):
        self.assertIsNone(self.cmd("banana"))


if __name__ == "__main__":
    unittest.main()
