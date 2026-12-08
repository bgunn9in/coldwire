import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from desktop_admin import Admin, Canceled
from desktop_files import copy_private, issue_and_export
from operator_lock import locked


class DesktopOperationsTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.folder = Path(sandbox.name)

    def test_cancel_save_dialog_before_creating_peer(self):
        app = Mock()
        app.device_fields.return_value = {'user': 'guest', 'name': 'phone'}
        app.destination.side_effect = Canceled
        with self.assertRaises(Canceled):
            Admin.add_device(app)
        app.run.assert_not_called()
        app.operator_args.assert_not_called()

    def test_copy_and_cancel_on_existing_destination(self):
        profile = self.folder / 'source.vpn'
        output = self.folder / 'target.vpn'
        profile.write_bytes(b'local profile')
        copy_private(profile, output)
        self.assertEqual(output.read_bytes(), profile.read_bytes())
        create = Mock()
        with self.assertRaises(FileExistsError):
            issue_and_export(create, profile, output)
        create.assert_not_called()
        self.assertEqual(output.read_bytes(), b'local profile')
        if os.name != 'nt':
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_failed_export_keeps_recoverable_profile(self):
        profile = self.folder / 'source.vpn'
        output = self.folder / 'target.vpn'
        create = Mock(side_effect=lambda: profile.write_bytes(b'local profile'))
        with patch('desktop_files.copy_private', side_effect=PermissionError('destination unavailable')):
            result = issue_and_export(create, profile, output)
        create.assert_called_once()
        self.assertIn(str(profile), result)
        self.assertEqual(profile.read_bytes(), b'local profile')
        self.assertFalse(output.exists())

    def test_two_panels_cannot_mutate_the_same_workspace(self):
        with locked(self.folder):
            with self.assertRaisesRegex(ValueError, 'Another COLDWIRE operation'):
                with locked(self.folder):
                    self.fail('Lock was acquired twice')
        with locked(self.folder):
            pass
