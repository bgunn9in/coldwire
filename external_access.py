"""Compare how a trusted external Linux point reaches the saved COLDWIRE pair."""

from contextlib import ExitStack
from datetime import datetime
from functools import partial
from ipaddress import IPv4Address, IPv6Address
import json
from pathlib import Path
import re
import shlex
import time

from paramiko import PasswordRequiredException

import coldwire_access as panel
from convert_profile import awg_section, client_config, decode
from deploy import DeployError, Remote, Server, validate_address
from exit_config import valid_key
from external_probe import Observer, TcpInterrupted
from operator_lock import workspace_operation
from servers.spa_access import SIZE, exchange_spa, key_bytes


NODES = {'entry': 'A', 'exit': 'B'}
PHASES = {'guest': 'Без SPA', 'device': 'Клиентский SPA', 'admin': 'Административный SPA'}
TCP_STATES = {'reachable': 'Доступен', 'refused': 'Отказ', 'timeout': 'Нет ответа',
              'network_error': 'Ошибка сети'}
LEASES = {'guest': (False, False), 'device': (True, False), 'admin': (False, True)}
OBFUSCATION = {'Jc', 'Jmin', 'Jmax', 'S1', 'S2', 'S3', 'S4', 'H1', 'H2', 'H3', 'H4',
               'I1', 'I2', 'I3', 'I4', 'I5', 'HeaderProtectionKey', 'ContentPaddingAddition',
               'RekeyAfterTime', 'RekeyTimeout', 'RejectAfterTime', 'KeepaliveTimeout',
               'MaxHandshakeAttempts', 'RandomTrailers', 'DisableCookies'}
DIAGNOSTIC_ERRORS = (*panel.PANEL_ERRORS, TypeError, AttributeError)


def selected_observer(args, hosts):
    address, separator, raw_port = args.observer_address.strip().partition(':')
    address = validate_address(address, args.allow_private_endpoint)
    if address in hosts.values():
        raise ValueError('Укажите отдельную точку наблюдения, отличную от A и B.')
    if separator and not re.fullmatch(r'[0-9]{1,5}', raw_port):
        raise ValueError('Укажите SSH-порт внешней точки от 1 до 65535.')
    port = int(raw_port) if separator else 22
    key = Path(args.observer_key)
    fingerprint = args.observer_fingerprint.strip()
    if not (1 <= port <= 65535 and panel.NAME.fullmatch(args.observer_user)
            and re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', fingerprint) and panel.regular(key)):
        raise ValueError('Проверьте логин, SSH-порт, путь к ключу и отпечаток внешней точки.')
    return Server('observer', address, address, port, args.observer_user, '', '', fingerprint, key)


def connect_observer(spec, known_hosts, prompt):
    try:
        return Remote(spec, known_hosts, False, check_sudo=False)
    except (DeployError, PasswordRequiredException) as error:
        reason = str(error.__cause__ or error).lower()
        if not (isinstance(error, PasswordRequiredException)
                or ('password' in reason and ('encrypted' in reason or 'protected' in reason))):
            raise
        spec.key_passphrase = prompt('Парольная фраза SSH-ключа внешней точки: ').encode()
        try:
            return Remote(spec, known_hosts, False, check_sudo=False)
        finally:
            spec.key_passphrase = None


def diagnostic_profile(path, folder, endpoint, awg_port, spa_port):
    try:
        if not panel.regular(path) or path.stat().st_size > 1_000_000:
            raise ValueError
        profile = decode(path.read_bytes())
        if any(field in profile for field in ('userName', 'password', 'sshKey')):
            raise ValueError
        awg = awg_section(profile)
        client = client_config(awg)
        spa = client['coldwireSpa']
        if (client['hostName'] != endpoint or int(client['port']) != awg_port
                or str(awg.get('protocol_version')) != '3.1' or spa['version'] != 1 or spa['port'] != spa_port):
            raise ValueError
        key = key_bytes(spa['key'])
        peer = valid_key(client['client_pub_key'])
        if not any(row.get('spa', '').lower() == key.hex() and row.get('peer', peer) == peer
                   for row in panel.load_devices(folder / 'devices.json').values()):
            raise ValueError
        interface = client['config'].split('[Peer]', 1)[0].splitlines()
        parameters = [line.strip() for line in interface if line.partition('=')[0].strip() in OBFUSCATION]
        native = ['[Interface]', f'PrivateKey = {valid_key(client["client_priv_key"])}', *parameters, '',
                  '[Peer]', f'PublicKey = {valid_key(client["server_pub_key"])}',
                  f'PresharedKey = {valid_key(client["psk_key"])}', 'AllowedIPs = 198.18.0.1/32',
                  'PersistentKeepalive = 1']
        return key, peer, '\n'.join(native) + '\n'
    except DIAGNOSTIC_ERRORS:
        raise ValueError('Выберите отдельный клиентский профиль COLDWIRE AmneziaWG 3.1 для этой пары A/B.') from None


def nft_records(remote, command):
    return json.loads(remote.run(
        f'if command -v nft >/dev/null; then nft -j {command}; else {panel.TOOLS}/nft -j {command}; fi',
        timeout=10,
    ))['nftables']


def lease_state(remote, address):
    def contains(table, name):
        records = nft_records(remote, f'list set inet {table} {name}')
        entry = next((record['set'] for record in records if record.get('set', {}).get('name') == name), None)
        if entry is None:
            raise DeployError('Не удалось прочитать список допусков SPA.')
        found = False
        for item in entry.get('elem', []):
            value = item['elem']['val'] if isinstance(item, dict) else item
            found |= str(IPv4Address(value)) == address
        return found

    return contains('coldwire_access', 'spa_clients'), contains('coldwire_lockdown', 'spa_admins')


def wait_without_lease(remote, source, args):
    deadline = time.monotonic() + 130
    while True:
        if args.cancel.is_set():
            raise InterruptedError
        if lease_state(remote, source) == LEASES['guest']:
            return
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise DeployError('Допуск внешней точки остался активным. Чистый замер невозможен.')
        args.progress(f'Ждём истечения допуска внешней точки. Предел ожидания {remaining} с.')
        if args.cancel.wait(2):
            raise InterruptedError


def service_inventory(remote, report, role):
    sockets = []
    try:
        sockets = panel.socket_inventory(remote.run('ss -H -ltnu', privileged=False, timeout=10))
    except DIAGNOSTIC_ERRORS:
        report['partial'].append(f'{NODES[role]} · список сокетов недоступен.')

    try:
        addresses = json.loads(remote.run('ip -j -6 address show scope global', privileged=False, timeout=10))
        global_ip = any(IPv6Address(item['local']).is_global for link in addresses for item in link.get('addr_info', []))
        report['ipv6'][role] = 'Публичный IPv6 · потребуется отдельная проверка' if global_ip else 'Публичный IPv6 не найден'
        if global_ip:
            report['partial'].append(f'{NODES[role]} · публичный IPv6 снаружи не проверен.')
    except DIAGNOSTIC_ERRORS:
        report['partial'].append(f'{NODES[role]} · наличие публичного IPv6 не подтверждено.')

    try:
        rules = nft_records(remote, 'list ruleset')
    except DIAGNOSTIC_ERRORS:
        report['partial'].append(f'{NODES[role]} · правила файрвола недоступны.')
        rules = []
    return sockets, rules


def idle_peer(remote, manifest, peer):
    existing, native, _, _ = panel.panel_backends(manifest)
    if existing and native is None:
        return False
    awg = shlex.quote(native['awg']) if native else panel.NATIVE_AWG
    now, *lines = remote.run(f'date +%s\n{awg} show all latest-handshakes', timeout=10).decode().splitlines()
    timestamps = [int(fields[-1]) for line in lines if len(fields := line.split()) >= 2 and fields[-2] == peer]
    return len(timestamps) == 1 and (timestamps[0] == 0 or int(now) - timestamps[0] >= 180)


def port_inventory(node, sockets, rules, extra):
    ports = {22, node.port, *extra}
    for kind, port, _ in sockets:
        if kind == 'tcp':
            ports.add(port)
    for record in rules:
        for expression in record.get('rule', {}).get('expr', []):
            match = expression.get('match', {})
            if match.get('left') == {'payload': {'protocol': 'tcp', 'field': 'dport'}}:
                right = match.get('right')
                if isinstance(right, dict):
                    right = right.get('set', [])
                for number in right if isinstance(right, list) else (right,):
                    if type(number) is int and 1 <= number <= 65535:
                        ports.add(number)
    return ports


def local_detail(sockets, kind, port):
    addresses = [address for protocol, number, address in sockets if (protocol, number) == (kind, port)]
    return 'Сокеты · ' + ', '.join(addresses) if addresses else ''


def relay_forwards(rules):
    relay = [record for record in rules if (rule := record.get('rule', {})).get('family') == 'ip'
             and rule.get('table') == 'blackice_relay' and rule.get('chain') == 'prerouting']
    return panel.relay_inventory(json.dumps({'nftables': relay}).encode())


def make_report(report, managed, known, inventory, results, udp, via, spa_port, awg_ports):
    for node in managed:
        role = node.role
        label = NODES[role]
        sockets, rules = inventory.get(role, ([], []))
        awg_port = awg_ports[role]
        rows = report['nodes'][role]['rows']

        def append(port, service, states, details, unexpected=False):
            rows.append({'port': port, 'service': service, 'guest': states.get('guest', 'Не проверено'),
                         'device': states.get('device', 'Не проверено'), 'admin': states.get('admin', 'Не проверено'),
                         'details': details, 'unexpected': unexpected})

        found = set(known[role])
        for phase in results.values():
            found.update(port for port, state in phase[role].items() if state == 'reachable')
        for port in sorted(found):
            states = {name: phase[role][port] for name, phase in results.items() if port in phase[role]}
            violations = [PHASES[name] for name, state in states.items()
                          if state == 'reachable' and (role, port, name) != ('entry', node.port, 'admin')]
            if violations:
                report['unexpected'].append(f'{label} · TCP {port} доступен · ' + ', '.join(violations))
            append(f'{port}/TCP', 'SSH' if port == node.port else 'TCP',
                   {phase: TCP_STATES[state] for phase, state in states.items()},
                   local_detail(sockets, 'tcp', port), bool(violations))
        if role == 'entry':
            states = udp['spa']
            if states.get('guest') == 'Ответил':
                report['unexpected'].append(f'A · UDP {spa_port} ответил на запрос без ключа.')
            append(f'{spa_port}/UDP', 'SPA', states, local_detail(sockets, 'udp', spa_port),
                   states.get('guest') == 'Ответил')
        if role == 'exit':
            append(f'{node.port}/TCP', 'SSH через A', via, 'Административное подключение через A')
        states = udp[role]
        unexpected = [PHASES[name] for name, state in states.items() if state == 'Рукопожатие'
                      and (role, name) != ('entry', 'device')]
        if unexpected:
            report['unexpected'].append(f'{label} · AmneziaWG напрямую · ' + ', '.join(unexpected))
        awg_details = local_detail(sockets, 'udp', awg_port)
        if role == 'entry':
            for incoming, address, destination in relay_forwards(rules):
                if incoming == awg_port:
                    awg_details = f'Проброс на {address}:{destination}'
        append(f'{awg_port}/UDP', 'AmneziaWG' if role == 'entry' else 'AmneziaWG напрямую', states,
               awg_details, bool(unexpected))
        included = {awg_port, spa_port} if role == 'entry' else {awg_port}
        for port in sorted({number for protocol, number, _ in sockets if protocol == 'udp'} - included):
            append(f'{port}/UDP', 'Сокет UDP', {}, local_detail(sockets, 'udp', port))
        report['coverage'][role] = {name: len(phase[role]) for name, phase in results.items()}
    return report


def inspect_comparison(observer, remote_a, endpoints, folder, spa_port, awg_ports, native, keys, known, report, args):
    source = observer.route_source('entry')
    spa = partial(observer.udp, 'entry', spa_port)
    control_source = remote_a.run('printf "%s" "$SSH_CONNECTION"', privileged=False, timeout=10).decode().split()
    validate_address(source, args.allow_private_endpoint)
    if (not control_source or source == control_source[0] or source in {node.host for node in endpoints}
            or source != observer.route_source('exit')
            or source != exchange_spa(spa, keys['admin'], grant=False)):
        raise DeployError('Не удалось подтвердить независимый IPv4 внешней точки.')
    report['source'] = source

    def consistent(phase):
        if args.cancel.is_set():
            raise InterruptedError
        if lease_state(remote_a, source) != LEASES[phase]:
            raise DeployError(f'{PHASES[phase]} · состояние допуска изменилось во время проверки.')

    def handshake(role, node):
        if native is None:
            return 'Не проверено'
        port = awg_ports[role]
        config = native + f'Endpoint = {node.host}:{port}\n'
        try:
            if observer.awg(role, port, config, args.cancel):
                return 'Рукопожатие'
            return 'Нет ответа'
        except InterruptedError:
            raise
        except DIAGNOSTIC_ERRORS:
            report['partial'].append(f'{NODES[role]} · не удалось запустить пробу AmneziaWG.')
            return 'Не проверено'

    def ssh_through_entry():
        connection = observer.remote.transport.open_channel(
            'direct-tcpip', (endpoints[0].host, endpoints[0].port), ('127.0.0.1', 0), timeout=10)
        with ExitStack() as cleanup:
            cleanup.callback(connection.close)
            a = Remote(endpoints[0], folder / 'known_hosts', False, connection=connection, check_sudo=False)
            cleanup.callback(a.close)
            observed = a.run('printf "%s" "$SSH_CONNECTION"', privileged=False, timeout=10).decode().split()
            if not observed or observed[0] != source:
                raise DeployError('SSH и SPA вышли с разных адресов внешней точки.')
            b = panel.connect_exit(a, endpoints[1], folder / 'known_hosts', False)
            cleanup.callback(b.close)

    # Keep only verified phases. A partial failure must not discard earlier measurements.
    for phase in PHASES:
        wait_without_lease(remote_a, source, args)
        args.progress(PHASES[phase])
        if phase != 'guest' and exchange_spa(spa, keys[phase]) != source:
            raise DeployError('Внешняя точка сменила IPv4 во время допуска SPA.')
        consistent(phase)
        selection = ({role: range(1, 65536) for role in NODES}
                     if phase == 'guest' and args.full_tcp else known)
        if phase != 'guest':
            selection = {role: set(known[role]) | {port for port, state in report['_tcp']['guest'][role].items()
                                                   if state == 'reachable'} for role in NODES}

        def progress(done, total):
            consistent(phase)
            args.progress(f'{PHASES[phase]} · TCP {done} из {total}')

        try:
            tcp = observer.tcp(selection, args.cancel, progress)
        except TcpInterrupted as error:
            if lease_state(remote_a, source) == LEASES[phase]:
                report['_tcp'][phase] = error.results
            raise
        consistent(phase)
        report['_tcp'][phase] = tcp
        awg = {role: handshake(role, node) for role, node in zip(NODES, endpoints)}
        spa_state = 'Допуск подтверждён'
        via = 'Недоступен'
        if phase == 'guest':
            try:
                spa(bytes(SIZE))
                spa_state = 'Ответил'
            except TimeoutError:
                spa_state = 'Нет ответа'
            except ConnectionRefusedError:
                spa_state = 'Отказ'
        if tcp['entry'].get(endpoints[0].port) == 'reachable':
            try:
                ssh_through_entry()
                via = 'Доступен'
            except DIAGNOSTIC_ERRORS:
                via = 'Не подтверждён'
                report['partial'].append('Не удалось подтвердить SSH на B через A с внешней точки.')
        elif phase == 'admin':
            report['partial'].append('SSH на A недоступен после административного SPA.')
        consistent(phase)
        if any('network_error' in states.values() for states in tcp.values()):
            report['partial'].append(f'{PHASES[phase]} · часть TCP-проверок завершилась ошибкой сети.')
        if native is not None and phase == 'device' and awg['entry'] != 'Рукопожатие':
            report['partial'].append('AmneziaWG через A не подтвердил рукопожатие после клиентского SPA.')
        for role, state in awg.items():
            report['_udp'][role][phase] = state
        report['_udp']['spa'][phase] = spa_state
        report['_via'][phase] = via


@workspace_operation
def inspect_external(args):
    folder = args.folder.resolve()
    manifest = json.loads((folder / 'operator.json').read_text())
    panel.assert_operator(manifest)
    endpoints = panel.managed_servers(manifest, folder)
    hosts = {node.role: node.host for node in endpoints}
    observer_spec = selected_observer(args, hosts)
    extra = panel.diagnostic_ports(args.tcp_ports)
    awg_port, spa_port = (manifest[name] for name in ('awg_port', 'spa_port'))
    if any(type(port) is not int or not 1 <= port <= 65535 for port in (awg_port, spa_port)):
        raise ValueError('Проверьте порты AmneziaWG и SPA в operator.json.')
    device, peer, native = diagnostic_profile(Path(args.client_profile), folder, hosts['entry'], awg_port, spa_port)
    admin = key_bytes((folder / 'admin.key').read_text().strip())
    if admin == device:
        raise ValueError('Клиентский и административный ключи SPA должны различаться.')
    report = {'source': '', 'checked': datetime.now().astimezone().isoformat(timespec='seconds'),
              'ipv6': dict.fromkeys(NODES, 'Не проверено'), 'partial': [], 'unexpected': [],
              'nodes': {role: {'host': host, 'rows': []} for role, host in hosts.items()},
              'coverage': {}, '_tcp': {}, '_udp': {'entry': {}, 'exit': {}, 'spa': {}}, '_via': {}}
    inventory = {}
    known = {node.role: {22, node.port, *extra} for node in endpoints}
    awg_ports = dict.fromkeys(NODES, awg_port)
    prompt = getattr(args, 'prompt', panel.getpass)
    try:
        if args.cancel.is_set():
            raise InterruptedError
        args.progress('Подключение к внешней точке')
        with ExitStack() as cleanup:
            probe = connect_observer(observer_spec, folder / 'known_hosts', prompt)
            cleanup.callback(probe.close)
            if probe.needs_sudo_password:
                probe.server.sudo_password = prompt('observer sudo password: ')
            observer = Observer(probe, hosts)
            args.progress('Сокеты и файрвол A и B')
            panel.admit(hosts['entry'], spa_port, admin.hex())
            remote_a = Remote(endpoints[0], folder / 'known_hosts', False, check_sudo=False)
            cleanup.callback(remote_a.close)
            if remote_a.needs_sudo_password:
                remote_a.server.sudo_password = prompt('entry sudo password: ')
            inventory['entry'] = service_inventory(remote_a, report, 'entry')
            peer_idle = False
            try:
                remote_b = panel.connect_exit(remote_a, endpoints[1], folder / 'known_hosts', False)
                cleanup.callback(remote_b.close)
                if remote_b.needs_sudo_password:
                    remote_b.server.sudo_password = prompt('exit sudo password: ')
                inventory['exit'] = service_inventory(remote_b, report, 'exit')
                try:
                    peer_idle = idle_peer(remote_b, manifest, peer)
                except DIAGNOSTIC_ERRORS:
                    pass
            except DIAGNOSTIC_ERRORS:
                report['partial'].append('Инвентаризация B через A недоступна.')
            if not peer_idle:
                report['partial'].append('AmneziaWG · тестовый пир недавно подключался или его состояние неизвестно.')
            for node in endpoints:
                known[node.role] = port_inventory(node, *inventory.get(node.role, ([], [])), extra)
            forwards = relay_forwards(inventory['entry'][1])
            destinations = {target for incoming, address, target in forwards
                            if incoming == awg_port and address == hosts['exit']}
            if len(destinations) == 1:
                awg_ports['exit'] = destinations.pop()
            else:
                report['partial'].append('Порт AmneziaWG на B не подтверждён по действующему пробросу.')
            inspect_comparison(observer, remote_a, endpoints, folder, spa_port, awg_ports, native if peer_idle else None,
                               {'device': device, 'admin': admin}, known, report, args)
    except InterruptedError:
        report['partial'].append('Проверка отменена.')
    except DeployError as error:
        report['partial'].append(str(error))
    except DIAGNOSTIC_ERRORS:
        report['partial'].append('Не удалось закончить проверку. Проверьте SSH и доступность внешней точки.')
    return make_report(report, endpoints, known, inventory, report.pop('_tcp'), report.pop('_udp'), report.pop('_via'),
                       spa_port, awg_ports)
