"""Package consistency checks. All negative fixtures are confined to a temporary folder."""
import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import app_server
import auto_compact as ac
from tools import build_release as source
from tools import verify_release as verify


class ReleaseTests(unittest.TestCase):
    def test_single_source_of_version_and_all_entry_points_packaged(self):
        self.assertEqual(source.VERSION, ac.VERSION)
        self.assertEqual(app_server.VERSION, ac.VERSION)
        source.validate_versions()
        for name in ("app_version.py", "auto_compact.py", "rollout_events.py", "control_panel.py", "uia_compact.ps1"):
            self.assertIn(name, source.FILES)

    def test_reject_stale_guide_and_dirty_working_copy(self):
        original = source.payload

        def stale(name):
            return b"v1.1.3" if name == "Portable.txt" else original(name)

        with patch.object(source, "payload", side_effect=stale), self.assertRaisesRegex(ValueError, "Portable.txt"):
            source.validate_versions()
        with patch.object(source.subprocess, "run", return_value=Mock(stdout=b" M auto_compact.py")), \
                self.assertRaisesRegex(ValueError, "Commit source"):
            source.revision()

    def test_mixed_install_rejects_stale_or_missing_runtime_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for name in source.FILES:
                (folder / name).write_bytes(source.payload(name))
            verify.verify_installed_sources(folder)
            (folder / "rollout_events.py").write_bytes(b"stale")
            with self.assertRaisesRegex(ValueError, "rollout_events.py"):
                verify.verify_installed_sources(folder)
            (folder / "app_version.py").unlink()
            with self.assertRaisesRegex(ValueError, "app_version.py"):
                verify.verify_installed_sources(folder)

    def test_source_reproducible_rejects_wrong_revision_tamper_and_local_data(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(source, "revision", return_value="f" * 40), \
                contextlib.redirect_stdout(io.StringIO()):
            folder = Path(tmp)
            archive = folder / source.NAME
            source.main(folder)
            original = archive.read_bytes()
            source.main(folder)
            self.assertEqual(original, archive.read_bytes())
            verify.check_metadata(folder, "f" * 40, (source.NAME,))
            self.assertEqual(json.loads((folder / source.INFO).read_text())["version"], ac.VERSION)
            with self.assertRaises(ValueError):
                verify.check_metadata(folder, "a" * 40, (source.NAME,))
            with zipfile.ZipFile(archive, "a") as bundle:
                bundle.writestr("panel_settings.json", "private")
            with self.assertRaises(ValueError):
                source.verify_source(archive)
            with self.assertRaises(ValueError):
                verify.check_metadata(folder, "f" * 40, (source.NAME,))
