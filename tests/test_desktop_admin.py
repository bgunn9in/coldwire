import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from convert_profile import encode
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
            saved, message = issue_and_export(create, profile, output)
        create.assert_called_once()
        self.assertIsNone(saved)
        self.assertIn(str(profile), message)
        self.assertEqual(profile.read_bytes(), b'local profile')
        self.assertFalse(output.exists())

    def test_export_conflict_does_not_track_the_other_file(self):
        profile = self.folder / 'source.vpn'
        output = self.folder / 'target.vpn'

        def create():
            profile.write_bytes(b'new profile')
            output.write_bytes(b'other file')

        app = Mock()
        Admin.profile_ready(app, issue_and_export(create, profile, output))
        app.remember.assert_not_called()
        self.assertEqual(output.read_bytes(), b'other file')

    def test_malformed_import_reports_a_gui_error_before_enrolling(self):
        source = self.folder / 'input.vpn'
        app = Mock(running=False)
        app.choose.return_value = source
        app.device_fields.return_value = {'user': 'guest', 'name': 'phone'}
        for containers in ([42], [{'container': 'amnezia-awg2', 'awg': []}]):
            with self.subTest(containers=containers):
                source.write_bytes(encode({'defaultContainer': 'amnezia-awg2', 'containers': containers}))
                app.failure.reset_mock()
                Admin.safe(app, lambda: Admin.import_device(app))
                app.failure.assert_called_once()
                self.assertIsInstance(app.failure.call_args.args[0], ValueError)
                app.run.assert_not_called()

    def test_two_panels_cannot_mutate_the_same_workspace(self):
        with locked(self.folder):
            with self.assertRaisesRegex(ValueError, 'Another COLDWIRE operation'):
                with locked(self.folder):
                    self.fail('Lock was acquired twice')
        with locked(self.folder):
            pass
