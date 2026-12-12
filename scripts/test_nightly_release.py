"""Exercise the release-channel admission rules without credentials or network."""

from __future__ import annotations

import unittest

import verify_publish as publisher


class ReleaseChannelTests(unittest.TestCase):
    def test_only_nightly_accepts_a_stamped_dev_version_without_a_tag(self) -> None:
        nightly = publisher.Channel.NIGHTLY
        version = "0.0.5.dev2026121100"
        publisher.request(None, "a" * 64, version=version, channel=nightly)
        for refused_version in ("0.0.5", "0.0.5.dev0", "0.0.5.dev2026023000", version + "+g1"):
            with self.subTest(version=refused_version), self.assertRaises(publisher.PublishRefused):
                publisher.request(None, "a" * 64, version=refused_version, channel=nightly)
        with self.assertRaises(publisher.PublishRefused):
            publisher.request("synth-code-v0.0.5", "a" * 64, version=version, channel=nightly)
        with self.assertRaisesRegex(publisher.PublishRefused, "nightly requires --version"):
            publisher.request(None, "a" * 64, channel=nightly)
        with self.assertRaises(publisher.PublishRefused):
            publisher.request(None, "a" * 64, version=version)

    def test_stable_still_requires_its_exact_tag(self) -> None:
        self.assertEqual(publisher.request("synth-code-v0.0.5", "a" * 64), "0.0.5")
        with self.assertRaises(publisher.PublishRefused):
            publisher.request("synth-code-v0.0.4", "a" * 64, version="0.0.5")


if __name__ == "__main__":
    unittest.main()
