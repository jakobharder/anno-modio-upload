import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import upload_modio as upload


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.event = {"action": "released", "release": {
            "id": 42, "draft": False, "prerelease": False, "body": "Release notes"}}
        self.client = Mock()
        self.client.assets.return_value = []
        self.client.files.return_value = []
        self.client.upload.return_value = 123

    def archive(self, name="mod.zip", anno=7, mod=10, notes=None, nested=True):
        path = self.root / name
        base = "Main/" if nested else ""
        metadata = {"Anno": anno, "Version": "1.2.3"}
        if mod is not None:
            metadata["ModioResourceId"] = mod
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(base + "modinfo.json", json.dumps(metadata))
            # Bundled mod has an ID too: it must not get an independent upload.
            archive.writestr(base + "bundle/modinfo.json", json.dumps({
                "Anno": 7, "Version": "9.9.9", "ModioResourceId": 999}))
            if notes is not None:
                archive.writestr(base + "README.md", notes)
        return path

    def assets(self, paths):
        self.client.assets.return_value = [
            {"id": index, "name": path.name, "size": path.stat().st_size}
            for index, path in enumerate(paths)]
        self.client.download.side_effect = lambda asset, dest: shutil.copyfile(paths[asset["id"]], dest)

    def publish(self):
        directory = self.root / "downloads"
        directory.mkdir(exist_ok=True)
        return upload.publish(self.event, self.client, directory)

    def test_packaged_metadata_and_notes_for_both_games(self):
        paths = [self.archive(anno=7, notes="# Changes\n\n## [v1.2.3] - 2026-11-29\nFixed.\n### Details\nMore.\n## 1.2.2\nOld."),
                 self.archive("117.zip", anno=8, nested=False)]
        self.assets(paths)
        statuses = self.publish()
        self.assertEqual(len(statuses), 2)
        first, second = [call.args[0] for call in self.client.upload.call_args_list]
        self.assertEqual((first["game"], first["mod"], first["version"]), (4169, 10, "1.2.3"))
        self.assertEqual(first["changelog"], "Fixed.\n### Details\nMore.")
        self.assertEqual(second["game"], 11358)
        self.assertEqual(second["changelog"], "Release notes")
        self.assertEqual(first["path"].read_bytes(), paths[0].read_bytes())

    def test_shared_mod_skipped_even_with_bundled_id(self):
        self.assets([self.archive(mod=None)])
        self.assertIn("Skipped", self.publish()[0])
        self.client.files.assert_not_called()
        self.client.upload.assert_not_called()

    def test_same_version_and_hash_is_skipped_on_retry(self):
        path = self.archive()
        digest = hashlib.md5(path.read_bytes()).hexdigest()
        self.client.files.return_value = [{"version": "1.2.3", "filehash": {"md5": digest}}]
        self.assets([path])
        self.assertIn("Already uploaded", self.publish()[0])
        self.client.upload.assert_not_called()

    def test_conflict_fails_before_any_upload(self):
        self.assets([self.archive(), self.archive("second.zip", mod=11)])
        self.client.files.side_effect = [[], [{"version": "1.2.3", "filehash": {"md5": "different"}}]]
        with self.assertRaisesRegex(ValueError, "different bytes"):
            self.publish()
        self.client.upload.assert_not_called()

    def test_duplicate_destination_fails_before_any_upload(self):
        self.assets([self.archive(), self.archive("second.zip")])
        with self.assertRaisesRegex(ValueError, "Multiple release ZIPs"):
            self.publish()
        self.client.upload.assert_not_called()

    def test_multiple_main_mods_are_rejected(self):
        path = self.archive()
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("Other/modinfo.json", "{}")
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            upload.inspect_zip(path, "")

    def test_unsupported_game_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported Anno"):
            upload.inspect_zip(self.archive(anno=9), "")

    def test_no_matching_version_falls_back(self):
        item = upload.inspect_zip(self.archive(notes="## 1.2.2\nOld."), "Fallback")
        self.assertEqual(item["changelog"], "Fallback")

    def test_readme_nested_version_chapter_and_fenced_examples(self):
        readme = ("# Mod\n```markdown\n## 1.2.3\nExample only\n```\n"
                  "## Changes\n### 1.2.3\nFixed.\n#### Details\nMore.\n"
                  "### 1.2.2\nOld.\n## Credits\nThanks.")
        self.assertEqual(upload.version_notes(readme, "1.2.3"), "Fixed.\n#### Details\nMore.")

    def test_prerelease_draft_and_other_events_rejected(self):
        for key in ("draft", "prerelease"):
            with self.subTest(key=key):
                self.event["release"][key] = True
                with self.assertRaisesRegex(ValueError, "stable release"):
                    self.publish()
                self.event["release"][key] = False
        self.event["action"] = "edited"
        with self.assertRaisesRegex(ValueError, "stable release"):
            self.publish()
        self.client.assets.assert_not_called()

    def test_non_zip_assets_are_ignored(self):
        self.client.assets.return_value = [{"name": "checksum.txt"}]
        self.assertIn("No mod ZIPs", self.publish()[0])
        self.client.download.assert_not_called()

    def test_api_pagination(self):
        client = upload.Client("owner/repo", "gh", "modio")
        client.request = Mock(side_effect=[list(range(100)), [100]])
        self.assertEqual(list(client.assets(42)), list(range(101)))
        self.assertIn("page=2", client.request.call_args.args[0])
        client.request = Mock(side_effect=[{"data": [{"id": 1}], "result_total": 2},
                                           {"data": [{"id": 2}], "result_total": 2}])
        self.assertEqual(list(client.files(4169, 10)), [{"id": 1}, {"id": 2}])
        self.assertIn("_offset=1", client.request.call_args.args[0])

    @patch("upload_modio.subprocess.run")
    def test_token_kept_out_of_command_and_upload_not_retried(self, run):
        run.return_value = Mock(returncode=0, stdout='{"id":123}')
        client = upload.Client("owner/repo", "github-secret", "modio-secret")
        item = upload.inspect_zip(self.archive(), "Notes")
        self.assertEqual(client.upload(item, self.root), 123)
        args, kwargs = run.call_args
        self.assertNotIn("modio-secret", " ".join(args[0]))
        self.assertIn("modio-secret", kwargs["input"])
        self.assertNotIn("--retry", args[0])
        self.assertIn("active=true", args[0])


if __name__ == "__main__":
    unittest.main()
