import base64
import json
import shlex
from threading import Event
import unittest
from unittest.mock import MagicMock

from deploy import DeployError
from external_probe import Observer, TcpInterrupted
from servers.spa_access import SIZE


class ExternalProbeTests(unittest.TestCase):
    def setUp(self):
        self.remote = MagicMock()
        self.observer = Observer(self.remote, {'entry': '192.0.2.1', 'exit': '192.0.2.2'})

    def test_tcp_batches_only_use_the_saved_addresses(self):
        batches = []

        def tcp(command, **options):
            self.assertFalse(options['privileged'])
            arguments = shlex.split(command)
            endpoints = json.loads(arguments[3])
            self.assertLessEqual(len(endpoints), 512)
            self.assertEqual(arguments[6], '256')
            self.assertTrue(all(host in ('192.0.2.1', '192.0.2.2') for host, _ in endpoints))
            batches.append(len(endpoints))
            return json.dumps(['timeout'] * len(endpoints)).encode()

        self.remote.run.side_effect = tcp
        progress = MagicMock()
        results = self.observer.tcp({'entry': range(1, 702), 'exit': [22]}, Event(), progress)
        self.assertEqual(len(results['entry']), 701)
        self.assertEqual(results['exit'], {22: 'timeout'})
        self.assertEqual(batches, [512, 190])
        progress.assert_called_with(702, 702)

    def test_tcp_cancel_does_not_start_the_next_batch(self):
        self.remote.run.return_value = json.dumps(['timeout'] * 512).encode()
        cancel = Event()
        with self.assertRaises(TcpInterrupted) as stopped:
            self.observer.tcp({'entry': range(1, 702)}, cancel, lambda *_: cancel.set())
        self.assertEqual(len(stopped.exception.results['entry']), 512)
        self.remote.run.assert_called_once()

    def test_udp_checks_only_spawn_for_spa_frames(self):
        self.remote.run.return_value = (2, b'')
        with self.assertRaises(ValueError):
            self.observer.udp('entry', 62201, bytes(SIZE - 1))
        self.remote.run.assert_not_called()
        with self.assertRaises(TimeoutError):
            self.observer.udp('entry', 62201, bytes(SIZE))
        args = shlex.split(self.remote.run.call_args.args[0])
        self.assertEqual(args[3:5], ['192.0.2.1', '62201'])
        self.assertEqual(base64.b64decode(args[5]), bytes(SIZE))

    def test_awg_keeps_key_out_of_commands_and_cleans_up_on_error(self):
        path = '/tmp/cw-observer-aBc123De'
        config = ('[Interface]\r\nPrivateKey = fixture\r\nListenPort = 901\r\nFwMark = 23\r\n'
                  '[Peer]\r\nPublicKey = fixture\r\nEndpoint = 192.0.2.2:1234\r\nPersistentKeepalive = 25\r\n')
        self.remote.run.side_effect = [path.encode(), DeployError('no privileges')]
        with self.assertRaises(DeployError):
            self.observer.awg('exit', 1234, config, Event())

        stream = self.remote.sftp.open.return_value.__enter__.return_value
        uploaded = stream.write.call_args.args[0]
        stream.chmod.assert_called_once_with(0o600)
        self.assertIn(b'PrivateKey = fixture', uploaded)
        self.assertIn(b'PersistentKeepalive = 1\n', uploaded)
        self.assertNotIn(b'ListenPort', uploaded)
        self.assertNotIn(b'FwMark', uploaded)
        self.assertTrue(all('fixture' not in call.args[0] for call in self.remote.run.call_args_list))
        self.remote.sftp.remove.assert_called_once_with(path + '/profile.conf')
        self.remote.sftp.rmdir.assert_called_once_with(path)

    def test_awg_rejects_an_endpoint_outside_the_selected_role(self):
        config = '[Interface]\nPrivateKey = fixture\n[Peer]\nEndpoint = 192.0.2.1:1234\n'
        with self.assertRaises(ValueError):
            self.observer.awg('exit', 1234, config, Event())
        self.remote.run.assert_not_called()
