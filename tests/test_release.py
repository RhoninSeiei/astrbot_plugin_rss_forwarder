from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile


spec = spec_from_file_location(
    "rss_github_release",
    Path(__file__).resolve().parents[1] / ".github/scripts/release.py",
)
release = module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseMetadataTests(unittest.TestCase):
    def test_version_is_a_unique_stable_tag(self):
        self.assertEqual(release.version_from_metadata("name: rss\nversion: v0.11.0\n"), "v0.11.0")
        self.assertEqual(release.version_from_metadata("version: 1.0.0\n"), "v1.0.0")
        for invalid in ("version: v1.02.0", "version: v0.11.0-rc.1", "version: v1.0.0\nversion: v2.0.0"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                release.version_from_metadata(invalid)

    def test_release_uses_only_the_matching_changelog_section(self):
        changelog = "# Changes\n\n## [v1.1.0] - 2026-12-06\n\nNew.\n\n### Details\nStill new.\n\n## v1.0.0\nOld.\n"
        self.assertEqual(release.version_notes(changelog, "v1.1.0"), "New.\n\n### Details\nStill new.\n")
        with self.assertRaises(ValueError):
            release.version_notes(changelog, "v1.2.0")

    def test_archive_is_pinned_to_a_git_commit_and_carries_checksum(self):
        commit = release.command("git", "rev-parse", "HEAD").strip()
        with TemporaryDirectory() as temp:
            asset, checksum, notes = release.make_artifacts(Path(temp), commit, "v1.1.0", "Notes.\n")
            with ZipFile(asset) as archive:
                self.assertIn("astrbot_plugin_rss_forwarder/metadata.yaml", archive.namelist())
                self.assertTrue(all("/data/" not in name and "/.git/" not in name for name in archive.namelist()))
            self.assertEqual(checksum.read_text(), f"{release.hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}\n")
            self.assertEqual(notes.read_text(), "Notes.\n")


class PublishTests(unittest.TestCase):
    def test_new_version_creates_release_at_the_tested_sha(self):
        sha = "a" * 40
        with (
            patch.object(release, "command", side_effect=[sha, sha, "https://example.test/release"]) as command,
            patch.object(release, "existing_release", return_value=None),
            patch.object(release, "remote_tag_commit", return_value=None),
            patch.object(release, "make_artifacts", return_value=(Path("plugin.zip"), Path("sha256"), Path("notes"))) as build,
            patch.object(Path, "read_text", side_effect=["version: v9.1.2\n", "## v9.1.2\nChanges."]),
        ):
            release.publish("example/repo", sha)
        self.assertEqual(build.call_args.args[1:], (sha, "v9.1.2", "Changes.\n"))
        args = command.call_args.args
        self.assertEqual(args[:7], ("gh", "release", "create", "v9.1.2", "plugin.zip", "sha256", "--repo"))
        self.assertEqual(args[-2:], ("--target", sha))

    def test_repeat_or_stale_run_does_not_publish_again(self):
        sha = "a" * 40
        for current in (sha, "b" * 40):
            with (
                self.subTest(current=current),
                patch.object(release, "command", side_effect=[sha, current]) as command,
                patch.object(release, "existing_release", return_value={"draft": False}) as existing,
                patch.object(release, "make_artifacts") as build,
            ):
                release.publish("example/repo", sha)
                self.assertEqual(command.call_count, 2)
                build.assert_not_called()
                self.assertEqual(existing.called, current == sha)

    def test_draft_or_conflicting_tag_is_not_overwritten(self):
        sha = "a" * 40
        for existing, message in (({"draft": True}, "existing draft"), (None, "another commit")):
            with (
                self.subTest(existing=existing),
                patch.object(release, "command", side_effect=[sha, sha]),
                patch.object(release, "existing_release", return_value=existing),
                patch.object(release, "remote_tag_commit", return_value="b" * 40),
                patch.object(release, "make_artifacts") as build,
                self.assertRaisesRegex(ValueError, message),
            ):
                release.publish("example/repo", sha)
            build.assert_not_called()
