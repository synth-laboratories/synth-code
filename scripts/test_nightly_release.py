"""Exercise the release-channel admission rules without credentials or network."""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path

import verify_publish as publisher


def _stable_version() -> str:
    project = Path(__file__).resolve().parents[1] / "python" / "pyproject.toml"
    if project.is_file():
        raw = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
        return raw.split(".dev", 1)[0]
    return "0.0.7"


class ReleaseChannelTests(unittest.TestCase):
    def test_only_nightly_accepts_a_stamped_dev_version_without_a_tag(self) -> None:
        nightly = publisher.Channel.NIGHTLY
        stable = _stable_version()
        version = f"{stable}.dev1"
        publisher.request(None, "a" * 64, version=version, channel=nightly)
        for refused_version in (stable, f"{stable}.dev0", f"{stable}.dev01", f"{stable}.dev10000", version + "+g1"):
            with self.subTest(version=refused_version), self.assertRaises(publisher.PublishRefused):
                publisher.request(None, "a" * 64, version=refused_version, channel=nightly)
        with self.assertRaises(publisher.PublishRefused):
            publisher.request(f"synth-code-v{stable}", "a" * 64, version=version, channel=nightly)
        with self.assertRaisesRegex(publisher.PublishRefused, "nightly requires --version"):
            publisher.request(None, "a" * 64, channel=nightly)
        with self.assertRaises(publisher.PublishRefused):
            publisher.request(None, "a" * 64, version=version)

    def test_stable_still_requires_its_exact_tag(self) -> None:
        stable = _stable_version()
        other = "0.0.1" if stable != "0.0.1" else "0.0.2"
        self.assertEqual(publisher.request(f"synth-code-v{stable}", "a" * 64), stable)
        with self.assertRaises(publisher.PublishRefused):
            publisher.request(f"synth-code-v{other}", "a" * 64, version=stable)


if __name__ == "__main__":
    unittest.main()
