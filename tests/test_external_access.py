from argparse import Namespace
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import Mock, patch

from deploy import DeployError, Server
import external_access as access


class ExternalAccessTests(unittest.TestCase):
    def setUp(self):
        self.observer = Mock()
        self.observer.route_source.return_value = '192.168.100.30'
        self.observer.udp.side_effect = TimeoutError
        self.a = Mock()
        self.a.run.return_value = b'192.168.100.40 1234 192.168.100.10 22'
        self.endpoints = [Server(role, ip, ip, 22222, 'tester', '', '')
                          for role, ip in (('entry', '192.168.100.10'), ('exit', '192.168.100.20'))]
        self.awg_ports = {'entry': 32497, 'exit': 40123}
        self.known = {'entry': {22, 22222}, 'exit': {22, 22222}}
        self.report = {'source': '', 'partial': [], '_tcp': {}, '_udp': {'entry': {}, 'exit': {}, 'spa': {}}, '_via': {}}
        self.args = Namespace(cancel=Event(), progress=Mock(), allow_private_endpoint=True, full_tcp=True)
        self.keys = {'device': bytes(32), 'admin': b'\x11' * 32}

    def scan(self):
        access.inspect_comparison(self.observer, self.a, self.endpoints, Path.cwd(), 62201, self.awg_ports,
                                  'test config\n', self.keys, self.known, self.report, self.args)

    def test_guest_full_sweep_auth_compares_discovered_tcp_and_probes_the_dnat_port_on_b(self):
        self.observer.awg.side_effect = (False, False, True, False, False, False)
        active = access.LEASES['guest']

        def wait(*_):
            nonlocal active
            active = access.LEASES['guest']

        def spa(_, key, *, grant=True):
            nonlocal active
            if grant:
                active = access.LEASES['device' if key == self.keys['device'] else 'admin']
            return '192.168.100.30'

        def tcp(ports, _, progress):
            if active == access.LEASES['guest']:
                self.assertEqual(ports, {'entry': range(1, 65536), 'exit': range(1, 65536)})
            else:
                self.assertEqual(ports['entry'], {22, 22222, 38001})
            progress(4, 4)
            return {'entry': {22222: 'timeout', 38001: 'reachable'}, 'exit': {22222: 'timeout'}}

        self.observer.tcp.side_effect = tcp
        with (patch.object(access, 'wait_without_lease', side_effect=wait),
              patch.object(access, 'lease_state', side_effect=lambda *_: active),
              patch.object(access, 'exchange_spa', side_effect=spa) as exchange):
            self.scan()
        self.assertFalse(exchange.call_args_list[0].kwargs['grant'])
        self.assertEqual(set(self.report['_tcp']), set(access.PHASES))
        self.assertEqual(self.report['_udp']['entry']['device'], 'Рукопожатие')
        self.assertEqual(self.report['_udp']['spa']['guest'], 'Нет ответа')
        for call in self.observer.awg.call_args_list[1::2]:
            self.assertEqual(call.args[:2], ('exit', 40123))
            self.assertIn('Endpoint = 192.168.100.20:40123', call.args[2])

    def test_shared_source_does_not_run_guest_probes(self):
        self.a.run.return_value = b'192.168.100.30 1234 192.168.100.10 22'
        with self.assertRaisesRegex(DeployError, 'независимый IPv4'):
            self.scan()
        self.observer.tcp.assert_not_called()
        self.observer.udp.assert_not_called()

    def test_live_lease_change_discards_contaminated_baseline(self):
        self.args.full_tcp = False
        self.observer.tcp.return_value = {'entry': {22222: 'reachable'}, 'exit': {22222: 'timeout'}}
        self.observer.awg.return_value = False
        with (patch.object(access, 'wait_without_lease'),
              patch.object(access, 'lease_state', side_effect=[(False, False), (False, True)]),
              patch.object(access, 'exchange_spa', return_value='192.168.100.30')):
            with self.assertRaisesRegex(DeployError, 'допуска изменилось'):
                self.scan()
        self.assertEqual(self.report['_tcp'], {})

    def test_recent_or_unregistered_peer_prevents_an_awg_probe(self):
        remote = Mock()
        for output, idle in ((b'300\nawg0 peer 299\n', False), (b'300\nawg0 peer 0\n', True),
                             (b'300\nawg0 peer 20\n', True), (b'300\nawg0 other 0\n', False)):
            with self.subTest(output=output):
                remote.run.return_value = output
                self.assertEqual(access.idle_peer(remote, {}, 'peer'), idle)
