#!/usr/bin/env python3
"""Install SPA and a private SSH path, or manage an installed COLDWIRE relay."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime
from functools import partial
from getpass import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from threading import Event, Lock, Thread
import time
import zlib

import paramiko

from convert_profile import awg_section, client_config, convert, decode, encode
from deploy import ROOT, DeployError, Remote, Server, deploy, host_identity, probe_relay, validate_address
from desktop_files import copy_private, issue_and_export, regular
from exit_config import replace_private, valid_key, write_private
from operator_lock import locked, workspace_operation
import create_backup
import exit_migration
import legacy_profiles
import restore_backup
import update_lists
from servers.lockdown_rules import admission_gate, firewall
from servers.spa_access import key_bytes, request


CONFIG = '/etc/coldwire-lockdown'
TOOLS = '/opt/coldwire-lockdown'
STAGE = f'bash {TOOLS}/stage-lockdown.sh'
LIVE_TABLE = (f'if command -v nft >/dev/null; then nft list table inet coldwire_lockdown; '
              f'else {TOOLS}/nft list table inet coldwire_lockdown; fi')
SPA = '/etc/coldwire-access/spa-keys.json'
PILOT_SPA = 'coldwire-spa-pilot.service'
PILOT_KEYS = CONFIG + '/pilot-keys.json'
NATIVE = 'python3 /opt/awg-relay-kit/install_exit.py'
NATIVE_AWG = '/usr/local/libexec/awg-relay-kit/awg'
DEFAULT_PORT = 32497
SPA_PORT = 62201
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}')
PANEL_ERRORS = (OSError, ValueError, DeployError, KeyError, EOFError, paramiko.SSHException, zlib.error)
RECOVERY_ERRORS = (OSError, ValueError, KeyError, EOFError, tarfile.TarError)
INSTALL_STAGES = {
    'ssh': 'Check SSH',
    'prepare': 'Prepare the nodes',
    'exit': 'Install AmneziaWG on B',
    'relay': 'Install the relay on A',
    'access': 'Configure the firewall and SPA',
    'verify': 'Verify SSH and VPN',
}
PORT_ERRORS = {
    'inventory': 'Could not read the socket list over SSH.',
    'entry_ssh': 'Could not reach A through SPA and SSH.',
    'entry_required': 'Reading sockets on B requires SSH through A.',
    'exit_ssh': 'Could not reach B over SSH through A.',
}


def read_server(role, args):
    supplied = getattr(args, role)
    address, _, port = (supplied or input(f'{role} IPv4[:SSH port]: ').strip()).partition(':')
    address = validate_address(address, args.allow_private_endpoint)
    port = int(port or '22')
    user = getattr(args, role + '_user') or input(f'{role} SSH login [root]: ').strip() or 'root'
    password = getattr(args, role + '_password', None)
    key_path = getattr(args, role + '_key_path', None)
    if password is None and not key_path:
        password = os.environ.get('AWG_' + role.upper() + '_PASSWORD')
    if password is None:
        password = '' if key_path else getpass(f'{role} SSH password: ')
    if not 1 <= port <= 65535 or not NAME.fullmatch(user) or not (password or key_path) or any(c in password for c in '\r\n\0'):
        raise ValueError('Invalid address, port, SSH login or password')
    return Server(role, address, address, port, user, password, password,
                  fingerprint=getattr(args, role + '_fingerprint', ''),
                  key_path=Path(key_path) if key_path else None,
                  key_passphrase=(getattr(args, role + '_key_passphrase', '') or '').encode() or None)


def put(remote, filename, body, mode=0o600):
    parent = remote.run('mktemp -d /tmp/coldwire-file-XXXXXXXX', privileged=False).decode().strip()
    if not re.fullmatch(r'/tmp/coldwire-file-[A-Za-z0-9]+', parent):
        raise DeployError('Unexpected staging directory')
    source = parent + '/payload'
    try:
        with remote.sftp.open(source, 'wb') as stream:
            remote.sftp.chmod(source, 0o600)
            stream.write(body.encode() if isinstance(body, str) else body)
        target = shlex.quote(filename)
        remote.run(f'install -m {mode:o} {source} {target}.new && mv -T {target}.new {target}')
    finally:
        remote.run(f'rm -f {source}; rmdir {parent}', privileged=False, check=False)


def install_file(remote, name, directory, mode=0o644):
    data = (ROOT / 'servers' / name).read_bytes().replace(b'\r\n', b'\n')
    put(remote, f'{directory}/{name}', data, mode)


def connect(entry, exit_server, known_hosts, accept_new=False):
    with ExitStack() as cleanup:
        a = Remote(entry, known_hosts, accept_new, check_sudo=bool(entry.password))
        cleanup.callback(a.close)
        b = connect_exit(a, exit_server, known_hosts, accept_new)
        cleanup.callback(b.close)
        return a, b, cleanup.pop_all()


def connect_exit(entry, server, known_hosts, accept_new):
    path = entry.transport.open_channel('direct-tcpip', (server.host, server.port), ('127.0.0.1', 0), timeout=10)
    return Remote(server, known_hosts, accept_new, connection=path, check_sudo=bool(server.password))


def route(remote, subnet):
    return json.loads(remote.run(f'ip -j -4 route get {subnet}'))[0]


def fingerprint(remote):
    return remote.run("ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | cut -d ' ' -f 2").decode().strip()


def ssh_listener(remote, port, operator_public, target=None):
    user = remote.server.username
    forwarding = f'AllowTcpForwarding local\nPermitOpen {target}\n' if target else 'DisableForwarding yes\n'
    put(remote, '/etc/ssh/coldwire_authorized_keys', operator_public, 0o644)
    put(remote, CONFIG + '/sshd.conf', f'''Port {port}
AddressFamily inet
HostKey /etc/ssh/ssh_host_ed25519_key
AuthorizedKeysFile /etc/ssh/coldwire_authorized_keys
AllowUsers {user}
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
UsePAM yes
Subsystem sftp internal-sftp
{forwarding}''')
    install_file(remote, 'coldwire-lockdown-ssh.service', '/etc/systemd/system')
    remote.run(f'sshd -t -f {CONFIG}/sshd.conf; systemctl daemon-reload')


def setup_firewall(remote, preparation, final):
    remote.run(f'install -d -m 700 {CONFIG} {TOOLS} /etc/coldwire-access /opt/coldwire-access')
    install_file(remote, 'stage-lockdown.sh', TOOLS, 0o700)
    install_file(remote, 'coldwire-lockdown.service', '/etc/systemd/system')
    put(remote, CONFIG + '/stage.nft', preparation)
    put(remote, CONFIG + '/final.nft', final)
    remote.run('systemctl daemon-reload')


def protect_startup(remote):
    lockdown = 'coldwire-lockdown.service'
    ssh = ('ssh.service', 'ssh.socket')
    if remote.server.role == 'entry':
        groups = (
            (lockdown, ssh),
            (lockdown + ' coldwire-access-firewall.service',
             ('coldwire-lockdown-ssh.service', 'coldwire-spa.service', 'blackice-relay.service')),
        )
    else:
        groups = ((lockdown, ssh + ('coldwire-lockdown-ssh.service', 'awg-relay-kit-exit.service')),)
    remote.run(f'systemctl start {lockdown}')
    for dependencies, units in groups:
        dropin = f'[Unit]\nRequires={dependencies}\nAfter={dependencies}\n'
        for unit in units:
            directory = f'/etc/systemd/system/{unit}.d'
            remote.run(f'install -d -m 755 {directory}')
            put(remote, f'{directory}/40-coldwire-firewall.conf', dropin, 0o644)
    remote.run('systemctl daemon-reload')


def choose_ssh(remote):
    for port in range(22222, 22254):
        if not remote.run(f'ss -H -ltn "sport = :{port}"'):
            return port
    raise DeployError(remote.server.role + ': no free management port')


def spa_binary():
    bundled = ROOT / 'dist/coldwire-spa-linux-amd64'
    if bundled.is_file():
        return bundled.read_bytes()
    go = shutil.which('go')
    if not go:
        raise DeployError('The installer needs the bundled SPA executable or Go on the operator computer')
    cache = ROOT / 'cache/coldwire-spa-lockdown-linux-amd64'
    cache.parent.mkdir(exist_ok=True)
    subprocess.run([go, 'build', '-trimpath', '-buildvcs=false', '-ldflags', '-s -w', '-o', cache, '.'],
                   env=dict(os.environ, GOOS='linux', GOARCH='amd64', CGO_ENABLED='0'), cwd=ROOT / 'servers/spa', check=True)
    return cache.read_bytes()


def register_file(entry, config, unit='coldwire-spa.service', destination=SPA):
    previous = entry.run(f'cat {destination}')
    keys = [key_bytes(value) for value in config['devices'] + config.get('admins', [])]
    if not 1 <= len(keys) <= 4096 or len(set(keys)) != len(keys):
        raise ValueError('Invalid number or duplicate SPA keys')
    restart = f'systemctl restart {unit}; systemctl is-active --quiet {unit}'
    if unit == PILOT_SPA:
        restart += '; systemctl start coldwire-lockdown-ssh.service'
    put(entry, destination, json.dumps(config, indent=2) + '\n')
    try:
        entry.run(restart)
    except BaseException:
        put(entry, destination, previous)
        entry.run(restart)
        raise


def admit(address, port, secret):
    for attempt in range(5):
        try:
            request(address, port, key_bytes(secret))
            return
        except (TimeoutError, ConnectionRefusedError):
            if attempt == 4:
                raise
            time.sleep(0.4)


def setup_spa(entry, bind, gate, config, binary, port=SPA_PORT):
    for name in ('stage-access.sh',):
        install_file(entry, name, '/opt/coldwire-access')
    install_file(entry, 'coldwire-access-firewall.service', '/etc/systemd/system')
    put(entry, '/etc/coldwire-access/active.nft', gate)
    entry.run('systemctl daemon-reload; systemctl enable --now coldwire-access-firewall.service')
    put(entry, SPA, json.dumps(config, indent=2) + '\n')
    put(entry, '/opt/coldwire-access/coldwire-spa', binary, 0o755)
    put(entry, '/etc/coldwire-access/spa.env', f'CW_SPA_BIND={bind}\nCW_SPA_PORT={port}\n')
    install_file(entry, 'coldwire-spa.service', '/etc/systemd/system')
    entry.run('systemctl daemon-reload; systemctl enable --now coldwire-spa.service')


def managed_servers(manifest, folder, bootstrap=None):
    return [Server(item['role'], item['host'], item['host'], item['port'], item['user'],
                   bootstrap[index].password if bootstrap else '', bootstrap[index].sudo_password if bootstrap else '',
                   item['fingerprint'], folder / 'ssh') for index, item in enumerate(manifest['ssh'])]


@contextmanager
def authorized(manifest, folder, bootstrap=None, *, prompt=None):
    endpoints = managed_servers(manifest, folder, bootstrap)
    admit(endpoints[0].host, manifest['spa_port'], (folder / 'admin.key').read_text().strip())
    a, b, stack = connect(*endpoints, folder / 'known_hosts', True)
    with stack:
        if not bootstrap:
            for remote in (a, b):
                if remote.needs_sudo_password:
                    remote.server.sudo_password = (prompt or getpass)(remote.server.role + ' sudo password: ')
        yield a, b


def authorizer(args):
    prompt = getattr(args, 'prompt', None)
    return partial(authorized, prompt=prompt) if prompt else authorized


def finish_install(manifest, folder, bootstrap=None):
    with authorized(manifest, folder, bootstrap) as (new_a, new_b):
        for node in (new_a, new_b):
            node.run('test "$(id -u)" = 0')
        for node in (new_b, new_a):
            node.run(f'{STAGE} confirm')
    with authorized(manifest, folder, bootstrap) as (new_a, new_b):
        for node in (new_b, new_a):
            node.run(f'{STAGE} stage {CONFIG}/final.nft')
    with authorized(manifest, folder, bootstrap) as (new_a, new_b):
        address, port = manifest['ssh'][0]['host'], manifest['awg_port']
        new_b.run(f'python3 {TOOLS}/spa_access.py request {address} {CONFIG}/probe.key')
        probe_relay(new_b, address, port)
        new_b.run(f'rm -f {CONFIG}/probe.key')
        for node in (new_a, new_b):
            node.run(f'{STAGE} confirm')
        for node in (new_a, new_b):
            protect_startup(node)


@workspace_operation
def install(args):
    folder = args.folder.resolve()
    if (folder / 'operator.json').is_file():
        manifest = json.loads((folder / 'operator.json').read_text())
        with authorizer(args)(manifest, folder) as (a, b):
            for node in (a, b):
                node.run(f'test ! -e {CONFIG}/pending.nft; cmp -s {CONFIG}/active.nft {CONFIG}/final.nft; {LIVE_TABLE}')
        print('Existing installation verified. Use the manage or ssh command.')
        return
    progress = getattr(args, 'progress', None)
    if progress:
        progress('ssh')
    binary = spa_binary()
    first, second = (read_server(role, args) for role in ('entry', 'exit'))
    if first.address == second.address:
        raise ValueError('Use two different servers')
    if args.strict_host_keys:
        for server in (first, second):
            if not server.fingerprint:
                server.fingerprint = host_identity(server)
                if not verify_identity(server):
                    raise ValueError('SSH fingerprint was not confirmed')
    routing = {}
    if getattr(args, 'routing', None):
        add_routing_policy(routing, args.routing, {'ssh': [{'host': first.host}, {'host': second.host}]})
    folder.mkdir(parents=True, mode=0o700)
    try:
        restore_backup.restrict_directory(folder)
    except BaseException:
        folder.rmdir()
        raise
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    owner_key = Ed25519PrivateKey.generate()
    write_private(folder / 'ssh', owner_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()))
    write_private(folder / 'ssh.pub', owner_key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH) + b'\n')
    admin = secrets.token_hex(32)
    device = secrets.token_hex(32)
    write_private(folder / 'admin.key', admin + '\n')
    config = {'cookie_key': secrets.token_hex(32), 'devices': [device], 'admins': [admin]}
    known = folder / 'known_hosts'
    with ExitStack() as stack:
        a = Remote(first, known, not args.strict_host_keys)
        stack.callback(a.close)
        b = Remote(second, known, not args.strict_host_keys)
        stack.callback(b.close)
        if getattr(args, 'unattended_owner', False) and (a.needs_sudo_password or b.needs_sudo_password):
            raise DeployError('Client administration needs root or non-interactive sudo')
        if a.run('cat /etc/machine-id') == b.run('cat /etc/machine-id'):
            raise DeployError('Both addresses resolve to the same server')
        a_path, b_path = route(a, second.address), route(b, first.address)
        a_ip = str(ipaddress.IPv4Address(a_path['prefsrc']))
        if a_ip != first.address:
            raise DeployError('Entry route toward the exit uses a different source address')
        if args.strict_host_keys:
            print('Both bootstrap SSH identities verified.')
        deploy(a, b, folder / 'native', DEFAULT_PORT, args.allow_private_endpoint, progress=progress)
        if progress:
            progress('access')
        first_port, second_port = choose_ssh(a), choose_ssh(b)
        for remote, path, peer, port in ((a, a_path, second.address, first_port), (b, b_path, a_ip, second_port)):
            role = remote.server.role
            rules = (role, path['dev'], peer, DEFAULT_PORT, port)
            setup_firewall(remote, firewall(*rules, retain_ssh=remote.server.port, retain_awg=True), firewall(*rules))
            ssh_listener(remote, port, (folder / 'ssh.pub').read_bytes(),
                         f'{second.address}:{second_port}' if role == 'entry' else None)
        manifest = {'spa_port': SPA_PORT, 'awg_port': DEFAULT_PORT, 'ssh': [
            {'role': remote.server.role, 'host': remote.server.address, 'user': remote.server.username,
             'port': port, 'fingerprint': fingerprint(remote)} for remote, port in ((a, first_port), (b, second_port))]}
        write_private(folder / 'operator.json', json.dumps(manifest, indent=2) + '\n')
        profile = decode((folder / 'native/client.vpn').read_bytes())
        profile.update(routing)
        write_private(folder / 'client1.vpn', encode(convert(profile, first.address, DEFAULT_PORT, spa_key=device)))
        write_private(folder / 'devices.json', json.dumps({'client1': {'user': 'client1', 'spa': device}}) + '\n')
        install_file(b, 'spa_access.py', TOOLS)
        put(b, CONFIG + '/probe.key', device + '\n')
        for node in (a, b):
            node.run(f'{STAGE} stage {CONFIG}/stage.nft; systemctl enable --now coldwire-lockdown-ssh.service')
        setup_spa(a, a_ip, admission_gate(a_path['dev'], a_ip, DEFAULT_PORT), config, binary)
        admit(first.address, SPA_PORT, device)
        if progress:
            progress('verify')
        finish_install(manifest, folder, (first, second))
    print('Installation complete. Client profile and operator keys:', folder)


def console_install(args):
    stop, lock = Event(), Lock()
    current = None

    def report(phase):
        nonlocal current
        step = tuple(INSTALL_STAGES).index(phase) + 1
        title = f'[{step}/{len(INSTALL_STAGES)}] {INSTALL_STAGES[phase]}'
        with lock:
            current = phase, title, time.monotonic()
            print(title, flush=True)

    def heartbeat():
        while not stop.wait(5):
            with lock:
                # SSH can be waiting for credentials or fingerprint confirmation.
                if current and current[0] != 'ssh':
                    _, title, started = current
                    elapsed = int(time.monotonic() - started)
                    if elapsed >= 5:
                        print(f'{title} ({elapsed}s elapsed)', flush=True)

    monitor = Thread(target=heartbeat, daemon=True)
    monitor.start()
    completed = False
    try:
        install(argparse.Namespace(**(vars(args) | {'progress': report})))
        completed = True
    finally:
        stop.set()
        monitor.join()
        if not completed and current:
            print(f'Installation stopped at {current[1]}.', flush=True)


def load_devices(path):
    return {name: {'user': name, 'spa': value} if isinstance(value, str) else value
            for name, value in json.loads(path.read_text()).items()}


def panel_backends(manifest):
    legacy = manifest.get('legacy_exit', False)
    pilot = manifest.get('pilot_spa', legacy)
    if type(pilot) is not bool:
        raise ValueError('pilot_spa must be a boolean')
    native = manifest.get('native_exit')
    if native is not None and (
        not isinstance(native, dict) or set(native) != {'awg', 'config'} or
        any(not isinstance(path, str) or not re.fullmatch(r'/[A-Za-z0-9._/-]+', path)
            or '..' in path.split('/') for path in native.values())
    ):
        raise ValueError('native_exit needs absolute Linux paths for awg and config')
    unit, keyfile = (PILOT_SPA, PILOT_KEYS) if pilot else ('coldwire-spa.service', SPA)
    return legacy or native is not None, native, unit, keyfile


def assert_operator(manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get('ssh'), list):
        raise ValueError('Формат operator.json не распознан.')
    nodes = manifest['ssh']
    if (len(nodes) != 2 or any(not isinstance(node, dict) or not {'host', 'port'} <= node.keys() for node in nodes)
            or [node.get('role') for node in nodes] != ['entry', 'exit']):
        raise ValueError('В operator.json должны быть два узла: вход и выход.')
    for node in nodes:
        if (not isinstance(node['host'], str) or str(ipaddress.IPv4Address(node['host'])) != node['host']
                or type(node['port']) is not int or not 1 <= node['port'] <= 65535
                or not NAME.fullmatch(node.get('user', ''))):
            raise ValueError('Проверьте адреса, SSH-порты и логины в operator.json.')
    panel_backends(manifest)


def add_routing_policy(profile, mode, manifest):
    if mode not in ('all', 'ru-direct', 'ru-services'):
        raise ValueError('Unknown routing policy')
    networks = []
    if mode != 'all':
        rows = json.loads((ROOT / f'{mode}.amnezia.json').read_bytes())
        networks = [ipaddress.IPv4Network(row['ip']) for row in rows]
        for node in manifest['ssh']:
            host = ipaddress.IPv4Network(node['host'])
            networks = [part for network in networks
                        for part in (network.address_exclude(host) if host.subnet_of(network) else (network,))]
        networks = list(ipaddress.collapse_addresses(networks))
        if mode == 'ru-direct' and update_lists.legacy_routes(networks) > update_lists.DIRECT_ROUTE_BUDGET:
            protected = update_lists.read_networks(ROOT / 'data/protected-vpn-networks.txt')
            endpoints = [ipaddress.IPv4Address(node['host']) for node in manifest['ssh']]
            networks, _ = update_lists.optimize(networks, protected, endpoints)
        if not networks or len(networks) > 2048 or update_lists.legacy_routes(networks) > update_lists.DIRECT_ROUTE_BUDGET:
            raise ValueError('Routing policy exceeds the Android route budget')
    profile['format_version'] = 2
    profile['coldwireRouting'] = {'version': 1, 'mode': mode, 'ipv4': [str(network) for network in networks]}


@workspace_operation
def manage(args):
    folder = args.folder.resolve()
    registry = folder / 'devices.json'
    command = args.action or input('1 Add device, 2 revoke device, 3 list devices, 4 revoke user: ').strip()
    action = {'1': 'add', '2': 'revoke', '3': 'list', '4': 'revoke-user'}.get(command, command)
    devices = load_devices(registry)

    def save_registry():
        replace_private(registry, json.dumps(devices, indent=2) + '\n')
        checkpoint = getattr(args, 'checkpoint', None)
        if checkpoint is not None:
            checkpoint()

    if action == 'list':
        rows = []
        for name, record in sorted(devices.items(), key=lambda pair: (pair[1]['user'], pair[0])):
            paused = bool(record.get('paused') or record.get('user_paused'))
            state = 'pending' if record.get('pending') else 'paused' if paused else 'active'
            rows.append(dict(id=name, user=record['user'], state=state, pendingOn=record.get('pending', '')))
        if getattr(args, 'json', False):
            print(json.dumps(rows, ensure_ascii=False))
        else:
            for row in rows:
                print(row['user'], row['id'], row['state'])
        return
    user_action = action in ('revoke-user', 'pause-user', 'resume-user')
    pause_action = action in ('pause', 'resume', 'pause-user', 'resume-user')
    if action not in ('add', 'revoke', 'revoke-user') and not pause_action:
        raise ValueError('Choose add, revoke, pause, resume or list')
    name = args.name or input('User name: ' if user_action else 'Device name: ').strip()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', name):
        raise ValueError('Use 1–48 ASCII letters, digits, _ or -')
    user = getattr(args, 'user', None) or name
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', user):
        raise ValueError('Use the same character set for user and device names')
    manifest = json.loads((folder / 'operator.json').read_text())
    first = manifest['ssh'][0]
    existing, native, unit, keyfile = panel_backends(manifest)
    with authorizer(args)(manifest, folder) as (a, b):
        config = json.loads(a.run(f'cat {keyfile}'))
        if action == 'add':
            output = folder / (name + '.vpn')
            if name in devices or output.exists():
                raise ValueError('Device name or output profile already exists')
            if any(record['user'] == user and record.get('user_paused') for record in devices.values()):
                raise ValueError('Resume the user before adding a device')
            routing = {}
            if getattr(args, 'routing', None):
                add_routing_policy(routing, args.routing, manifest)
            device = secrets.token_hex(32)
            config['devices'].append(device)
            if existing:
                profile, public = legacy_profiles.add(b, put, (folder / 'legacy-template.vpn').read_bytes(), native=native)
            else:
                b.run(f'{NATIVE} add-client --name {name}')
                try:
                    profile = decode(b.run(f'cat /root/awg-relay-kit-clients/{name}/client.vpn'))
                    public = client_config(awg_section(profile))['client_pub_key']
                except BaseException:
                    b.run(f'{NATIVE} remove-client --name {name}')
                    raise
            written = False
            try:
                profile['description'] = name
                profile.update(routing)
                result = encode(convert(profile, first['host'], manifest['awg_port'], spa_key=device, spa_port=manifest['spa_port']))
                register_file(a, config, unit, keyfile)
                write_private(output, result)
                written = True
                devices[name] = {'user': user, 'spa': device, 'peer': public}
                save_registry()
            except BaseException:
                try:
                    if existing:
                        legacy_profiles.revoke(b, put, public, native=native)
                    else:
                        b.run(f'{NATIVE} remove-client --name {name}')
                finally:
                    config['devices'].remove(device)
                    try:
                        register_file(a, config, unit, keyfile)
                    finally:
                        if written:
                            output.unlink(missing_ok=True)
                    if devices.pop(name, None) is not None:
                        save_registry()
                raise
        else:
            names = ([device for device, record in devices.items() if record['user'] == name]
                     if user_action else [name])
            if not names or any(device not in devices for device in names):
                raise ValueError('No such device or user')
            if pause_action:
                if any(devices[device].get('pendingAction') == 'revoke' for device in names):
                    raise ValueError('Finish revoking the device before changing its pause state')
                if existing and not native:
                    raise ValueError('Pause requires a COLDWIRE-managed systemd exit')
                def update_exit(device, suspended):
                    record = devices[device]
                    if native:
                        legacy_profiles.set_pause(b, put, record['peer'], suspended, native=native)
                    else:
                        peer_name = record.get('native_name', device)
                        command = 'pause-client' if suspended else 'resume-client'
                        b.run(f'{NATIVE} {command} --name {shlex.quote(peer_name)}')

                field = 'user_paused' if user_action else 'paused'
                for device in names:
                    devices[device][field] = action.startswith('pause')
                    devices[device]['pending'] = 'exit'
                save_registry()
                paused = {device for device in names if devices[device].get('paused') or devices[device].get('user_paused')}
                for device in sorted(paused):
                    update_exit(device, True)
                denied = {devices[device]['spa'] for device in paused}
                keys = [key for key in config['devices'] if key not in denied]
                for device in names:
                    if device not in paused and devices[device]['spa'] not in keys:
                        keys.append(devices[device]['spa'])
                if keys != config['devices']:
                    for device in names:
                        devices[device]['pending'] = 'entry'
                    save_registry()
                    config['devices'] = keys
                    register_file(a, config, unit, keyfile)
                for device in names:
                    if device not in paused:
                        devices[device]['pending'] = 'exit'
                save_registry()
                for device in names:
                    if device not in paused:
                        update_exit(device, False)
                    devices[device].pop('pending', None)
                save_registry()
                print(action, name)
                return
            for device in names:
                devices[device]['pendingAction'] = 'revoke'
                devices[device]['pending'] = 'exit'
            save_registry()
            for device in names:
                if existing:
                    legacy_profiles.revoke(b, put, devices[device]['peer'], native=native)
                else:
                    peer_name = devices[device].get('native_name', device)
                    b.run(f'{NATIVE} remove-client --name {shlex.quote(peer_name)}')
            keys = {devices[device]['spa'] for device in names}
            for device in names:
                devices[device]['pending'] = 'entry'
            save_registry()
            if keys.intersection(config['devices']):
                config['devices'] = [key for key in config['devices'] if key not in keys]
                register_file(a, config, unit, keyfile)
            for device in names:
                (folder / (device + '.vpn')).unlink(missing_ok=True)
                del devices[device]
            save_registry()
    print(action, name)


@workspace_operation
def import_profile(args):
    folder = args.folder.resolve()
    manifest = json.loads((folder / 'operator.json').read_text())
    registry = folder / 'devices.json'
    devices = load_devices(registry)
    source = args.source or Path(input('AmneziaVPN .vpn file: ').strip().strip('"'))
    name = args.name or input('Device name: ').strip()
    user = args.user or name
    if not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', value) for value in (name, user)):
        raise ValueError('Use 1–48 ASCII letters, digits, _ or - for device and user names')
    output = args.output or (folder / (name + '-coldwire.vpn'))
    if output.exists():
        raise ValueError('The output file already exists')
    try:
        original = decode(source.expanduser().read_bytes())
        awg = awg_section(original)
        donor_path = args.client_profile
        if not donor_path and not awg.get('last_config') and {'userName', 'password', 'sshKey'} & original.keys():
            if args.source is None:
                donor_path = Path(input('Matching client .vpn file: ').strip().strip('"'))
        donor = decode(donor_path.expanduser().read_bytes()) if donor_path else None
        client = client_config(awg_section(donor if donor is not None else original))
        public = valid_key(client['client_pub_key'])
        server_key = valid_key(client['server_pub_key'])
        tunnel = f'{ipaddress.IPv4Address(client["client_ip"])}/32'
    except (ValueError, TypeError, AttributeError, KeyError, zlib.error):
        raise ValueError('Unsupported AmneziaWG profile. An administrator export without client data needs its matching client .vpn.') from None
    existing, native, unit, keyfile = panel_backends(manifest)
    backend = legacy_profiles.awg_command(native) if existing else NATIVE_AWG
    with authorizer(args)(manifest, folder) as (a, b):
        if b.run(f'{backend} show awg0 public-key').decode().strip() != server_key:
            raise ValueError('The profile belongs to a different exit server')
        allowed = dict(line.split(maxsplit=1) for line in b.run(f'{backend} show awg0 allowed-ips').decode().splitlines())
        if tunnel not in allowed.get(public, '').replace(',', ' ').split():
            raise ValueError('The profile peer or its tunnel IP is missing from the exit server')
        native_name = None
        if native:
            _, peers = legacy_profiles.blocks(legacy_profiles.read_config(b, native))
            if not any(legacy_profiles.fields(peer)['PublicKey'] == public for peer in peers):
                raise ValueError('The exit has no persistent registration for this peer')
        elif not existing:
            script = ('import json; s=json.load(open("/etc/awg-relay-kit-exit/server.json")); '
                      'print(json.dumps({v["public_key"]:n for n,v in s["clients"].items()}))')
            native_name = json.loads(b.run('python3 -c ' + shlex.quote(script))).get(public)
            if not native_name:
                raise ValueError('The exit has no persistent registration for this peer')
        labels = [label for label, device in devices.items() if device.get('peer') == public or
                  (native_name and device.get('native_name', label) == native_name)]
        if labels and labels != [name]:
            raise ValueError(f'This peer is already registered as {labels[0]}. Use that device name to export another copy.')
        record = devices.get(name)
        if record is not None and name not in labels:
            raise ValueError('The device name belongs to a different peer')
        config = json.loads(a.run(f'cat {keyfile}'))
        device = record['spa'] if record else secrets.token_hex(32)
        if record and device not in config['devices']:
            raise ValueError('The device SPA key has been revoked')
        payload = encode(convert(original, manifest['ssh'][0]['host'], manifest['awg_port'], donor, device, manifest['spa_port']))
        output = output.expanduser().resolve()
        write_private(output, payload)
        try:
            if record is None:
                config['devices'].append(device)
                register_file(a, config, unit, keyfile)
                devices[name] = {'user': user, 'spa': device, 'peer': public}
                if native_name:
                    devices[name]['native_name'] = native_name
                try:
                    replace_private(registry, json.dumps(devices, indent=2) + '\n')
                except BaseException:
                    config['devices'].remove(device)
                    register_file(a, config, unit, keyfile)
                    raise
        except BaseException:
            output.unlink(missing_ok=True)
            raise
    print('COLDWIRE profile:', output)


def ssh(args, *, invoke=None):
    folder = args.folder.resolve()
    manifest = json.loads((folder / 'operator.json').read_text())
    a, b = manifest['ssh']
    if args.node == 'exit':
        node = b
        jump = ['-J', 'entry']
    else:
        node = a
        jump = []
    executable = shutil.which('ssh')
    if executable is None:
        raise DeployError('OpenSSH client is required on the operator computer')
    with tempfile.TemporaryDirectory(prefix='coldwire-ssh-') as scratch:
        config = Path(scratch) / 'config'
        lines = ['Host *\n  IdentityFile ssh\n  UserKnownHostsFile known_hosts\n  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n']
        for item in (a, b):
            lines.append(f'Host {item["role"]}\n  HostName {item["host"]}\n  Port {item["port"]}\n  User {item["user"]}\n')
        write_private(config, '\n'.join(lines))
        admit(a['host'], manifest['spa_port'], (folder / 'admin.key').read_text().strip())
        return (invoke or subprocess.call)([executable, '-F', str(config), *jump, node['role'], *args.remote_command], cwd=folder)


@workspace_operation
def inspect_status(args):
    folder = args.folder.resolve()
    manifest = json.loads((folder / 'operator.json').read_text())
    rows = []
    with authorizer(args)(manifest, folder) as nodes:
        for node in nodes:
            running = node.run('systemctl is-active coldwire-lockdown-ssh.service').decode().strip()
            loaded, _ = node.run(LIVE_TABLE, check=False)
            code, _ = node.run(f'test ! -e {CONFIG}/pending.nft; cmp -s {CONFIG}/active.nft {CONFIG}/final.nft', check=False)
            firewall_state = 'missing' if loaded else ('confirmed' if code == 0 else 'staged')
            rows.append({'role': node.server.role, 'ssh': running, 'firewall': firewall_state})
    return rows


def diagnostic_ports(text):
    numbers = text.replace(',', ' ').split()
    if any(not re.fullmatch(r'[0-9]{1,5}', number) or not 1 <= int(number) <= 65535 for number in numbers):
        raise ValueError('Укажите номера TCP-портов от 1 до 65535 через пробел или запятую.')
    ports = {int(number) for number in numbers}
    if len(ports) > 16:
        raise ValueError('Укажите не больше 16 дополнительных TCP-портов за одну проверку.')
    return ports


def tcp_reachability(endpoint):
    try:
        with socket.create_connection(endpoint, timeout=1.5):
            return 'reachable'
    except ConnectionRefusedError:
        return 'refused'
    except TimeoutError:
        return 'timeout'
    except OSError:
        return 'network_error'


def socket_inventory(output):
    sockets = set()
    for line in output.decode().splitlines():
        protocol, _, _, _, local, *_ = line.split()
        address, _, port = local.rpartition(':')
        sockets.add((protocol, int(port), address.strip('[]')))
    return sorted(sockets)


def relay_inventory(output):
    forwards = set()
    for item in json.loads(output)['nftables']:
        expressions = item.get('rule', {}).get('expr', [])
        target = next((expr['dnat'] for expr in expressions if 'dnat' in expr), None)
        if not isinstance(target, dict) or type(target.get('port')) is not int:
            continue
        for expr in expressions:
            match = expr.get('match', {})
            if (match.get('left') == {'payload': {'protocol': 'udp', 'field': 'dport'}}
                    and match.get('op') == '==' and type(match.get('right')) is int):
                address = str(ipaddress.IPv4Address(target['addr']))
                forwards.add((match['right'], address, target['port']))
    return sorted(forwards)


def read_node_ports(remote, result):
    try:
        result['sockets'] = socket_inventory(remote.run('ss -H -ltnu', privileged=False, timeout=10))
    except PANEL_ERRORS:
        result['error'] = 'inventory'


@workspace_operation
def inspect_ports(args):
    folder = args.folder.resolve()
    manifest = json.loads((folder / 'operator.json').read_text())
    assert_operator(manifest)
    a, b = managed_servers(manifest, folder)
    ports = diagnostic_ports(args.tcp_ports)
    results = {node.role: {'host': node.host, 'tcp': {}, 'sockets': None, 'error': None} for node in (a, b)}
    checks = [(node, port) for node in (a, b) for port in sorted(ports | {node.port})]
    # Measure direct TCP before obtaining a new SPA lease for the SSH inventory.
    with ThreadPoolExecutor(max_workers=6) as pool:
        states = pool.map(tcp_reachability, [(node.host, port) for node, port in checks])
        for (node, port), state in zip(checks, states):
            results[node.role]['tcp'][port] = state

    entry, exit_node = results[a.role], results[b.role]
    entry['forwards'] = None
    known = folder / 'known_hosts'
    with ExitStack() as cleanup:
        try:
            admit(a.host, manifest['spa_port'], (folder / 'admin.key').read_text().strip())
            remote_a = Remote(a, known, False, check_sudo=False)
            cleanup.callback(remote_a.close)
        except PANEL_ERRORS:
            entry['error'] = 'entry_ssh'
            exit_node['error'] = 'entry_required'
            return results
        read_node_ports(remote_a, entry)
        try:
            remote_b = connect_exit(remote_a, b, known, False)
            cleanup.callback(remote_b.close)
        except PANEL_ERRORS:
            exit_node['error'] = 'exit_ssh'
        else:
            read_node_ports(remote_b, exit_node)

        try:
            request_password = getattr(args, 'relay_password', None)
            if remote_a.needs_sudo_password and request_password:
                a.sudo_password = request_password() or ''
            rule = '-j list chain ip blackice_relay prerouting'
            command = f'if command -v nft >/dev/null; then nft {rule}; else {TOOLS}/nft {rule}; fi'
            entry['forwards'] = relay_inventory(remote_a.run(
                command, privileged=not remote_a.needs_sudo_password or bool(a.sudo_password), timeout=10))
        except (TypeError, *PANEL_ERRORS):
            pass
    return results


def check_ports(args):
    def relay_password():
        try:
            return getpass('Entry A sudo password (Enter to skip UDP forwarding): ')
        except EOFError:
            return ''

    print('Checking ports on A and B...', flush=True)
    results = inspect_ports(argparse.Namespace(folder=args.folder, tcp_ports=args.tcp_ports,
                                              relay_password=relay_password))
    print('TCP reachability from this computer was checked before requesting a new SPA lease. '
          'An existing lease may affect the result.')
    for role, name in (('entry', 'Entry A'), ('exit', 'Exit B')):
        result = results[role]
        print(f'\n{name} ({result["host"]})')
        for port, state in result['tcp'].items():
            print(f'  TCP {port}: {state.replace("_", " ")}')
        if result['error']:
            print('  ' + PORT_ERRORS[result['error']])
        else:
            origin = 'SSH via A' if role == 'exit' else 'SSH'
            print(f'  Listening sockets ({origin}):')
            for protocol, port, address in result['sockets']:
                print(f'    {protocol.upper()} {port} at {address}')
            if not result['sockets']:
                print('    None')
        if role == 'entry':
            forwards = result['forwards']
            if forwards is None:
                print('  Could not read active UDP forwarding.')
            elif not forwards:
                print('  No active UDP forwarding.')
            else:
                for port, address, destination in forwards:
                    print(f'  UDP forwarding: {port} -> {address}:{destination}')


def write_status(path, rows):
    write_private(path, json.dumps({'checked': datetime.now().astimezone().isoformat(), 'nodes': rows},
                                   indent=2) + '\n')


def status(args):
    folder = args.folder.resolve()
    rows = inspect_status(args)
    manifest = json.loads((folder / 'operator.json').read_text())
    for node, row in zip(manifest['ssh'], rows):
        print(f'{row["role"].upper()} {node["host"]}:{node["port"]} | SSH {row["ssh"]} | '
              f'firewall {row["firewall"]}')
    print('Operator files:', folder)
    if getattr(args, 'output', None) is not None:
        write_status(args.output, rows)


@workspace_operation
def migrate_exit(args):
    folder = args.folder.resolve()
    operator = folder / 'operator.json'
    manifest = json.loads(operator.read_text())
    existing, native, unit, _ = panel_backends(manifest)
    if not existing or unit != PILOT_SPA:
        raise ValueError('This migration is for a Docker exit with pilot SPA on A')
    if args.action == 'stage' and (native is not None or not 60 <= args.timeout <= 3600):
        raise ValueError('Stage needs a Docker operator configuration and a timeout of 60–3600 seconds')
    report = getattr(args, 'report', print)
    with authorizer(args)(manifest, folder) as (a, b):
        if args.action == 'stage':
            entry = ipaddress.IPv4Address(manifest['ssh'][0]['host'])
            a.run(f'systemctl is-active --quiet {PILOT_SPA}')
            exit_migration.stage(entry, b, folder, args.timeout, put)
            return
        current = exit_migration.state(b)
        if args.action == 'status':
            report(f'B: {current}. Panel: {"native" if native else "docker"}.')
        elif args.action == 'rollback':
            if current != 'pending':
                raise ValueError('Only a pending migration can be rolled back')
            b.run(f'{exit_migration.DRIVER} rollback', timeout=150)
            report('B restored the original Docker service. The panel still uses Docker.')
        else:
            if current == 'pending':
                b.run(f'{exit_migration.DRIVER} confirm', timeout=50)
            elif current != 'native':
                raise ValueError('B has no native migration to confirm')
            b.run('systemctl is-active --quiet awg-relay-kit-exit.service')
            updated = manifest | {'legacy_exit': False, 'pilot_spa': True, 'native_exit': exit_migration.NATIVE_EXIT}
            if updated != manifest:
                replace_private(operator, json.dumps(updated, indent=2) + '\n')
            report('Native B confirmed. The panel uses native peers through pilot SPA on A.')


def migration_menu(folder):
    actions = {
        '1': ('status', None),
        '2': ('stage', 'Switch B to native AmneziaWG and arm the 10-minute rollback? [y/N] '),
        '3': ('confirm', 'Have you verified SSH and your existing VPN profile? [y/N] '),
        '4': ('rollback', 'Restore the Docker exit now? [y/N] '),
    }
    while True:
        print('\nExit migration\n1 Migration status\n2 Start migration\n3 Confirm migration\n4 Roll back\n0 Back')
        try:
            choice = input('> ').strip()
            if choice == '0':
                return
            if choice in actions:
                action, question = actions[choice]
                if question is None or input(question).strip().lower() in {'y', 'yes'}:
                    migrate_exit(argparse.Namespace(folder=folder, action=action, timeout=600))
        except EOFError:
            return
        except PANEL_ERRORS as error:
            print(f'COLDWIRE: {error}', file=sys.stderr)


def restore_action(args):
    if args.action == 'operator' and args.to is None:
        args.to = args.folder
    if args.action != 'check' and args.to is None:
        raise ValueError('Use --to to choose a new destination')
    restore_backup.recover(args, prompt=getattr(args, 'prompt', None), report=getattr(args, 'report', print))


@workspace_operation
def backup_workspace(args):
    return create_backup.create(args.folder.resolve(), args.to, args.portable_key, authorizer(args),
                                prompt=getattr(args, 'prompt', None))


def backup_action(args):
    archive, key = backup_workspace(args)
    print(f'Backup verified and saved to {archive}')
    print(f'Recovery key saved to {key}')


def recovery_menu():
    actions = {'1': 'check', '2': 'operator', '3': 'export-nodes', '4': 'portable-key'}
    base = restore_backup.data_home()
    while True:
        print('\nRestore from backup\n1 Check backup\n2 Restore operator folder\n'
              '3 Export A and B for recovery\n4 Save a portable recovery key\n0 Back')
        try:
            choice = input('> ').strip()
            if choice == '0':
                return
            if choice not in actions:
                continue
            archive = input('Backup file (Enter for most recent local backup): ').strip().strip('"')
            if archive:
                backup = Path(archive).expanduser()
            else:
                backup = max((base / 'backups').glob('*.cwbackup'), key=lambda p: p.stat().st_mtime_ns, default=None)
                if backup is None:
                    raise ValueError('No local .cwbackup file found. Enter its path')
                print(f'Using {backup}')
            key = input('Key file (Enter for the matching local key): ').strip().strip('"')
            action = actions[choice]
            destination = None
            if action != 'check':
                if action in ('operator', 'export-nodes'):
                    print('Recovery files contain private keys. Choose a new folder on a private local disk.')
                path = input('New destination path: ').strip().strip('"')
                if not path:
                    continue
                destination = Path(path)
            restore_action(argparse.Namespace(action=action, backup=backup, to=destination,
                                              key=Path(key).expanduser() if key else None))
        except (EOFError, KeyboardInterrupt):
            return
        except RECOVERY_ERRORS as error:
            print(f'COLDWIRE: {error}', file=sys.stderr)


def lists_menu(folder=None):
    try:
        choice = input('1 Fetch current data (default)\n2 Use bundled snapshots\n'
                       '3 Choose destination and node exclusions\n0 Back\n> ').strip()
        if choice == '0':
            return
        if choice not in ('', '1', '2', '3'):
            print('Choose 1, 2, 3 or 0.')
            return
        previous = input('Folder with previous lists (Enter to skip comparison): ').strip().strip('"')
        arguments = ['--compare-with', previous] if previous else []
        if choice == '3':
            output = local_path('Folder for the new lists (Enter for default): ')
            if output:
                arguments += ['--output', str(output)]
            if folder and regular(folder / 'operator.json') and yes('Keep A and B in the VPN? [y/N] '):
                manifest = json.loads((folder / 'operator.json').read_text())
                assert_operator(manifest)
                arguments += ['--entry', manifest['ssh'][0]['host'], '--exit', manifest['ssh'][1]['host']]
            if yes('Use bundled snapshots? [y/N] '):
                choice = '2'
        if choice == '2':
            arguments.append('--offline')
        if update_lists.main(arguments) == update_lists.ONLINE_SOURCE_FAILED and choice != '2':
            if input('Use bundled snapshots instead? [y/N] ').strip().lower() in ('y', 'yes'):
                update_lists.main([*arguments, '--offline'])
    except (EOFError, KeyboardInterrupt):
        return


def yes(label):
    return input(label).strip().lower() in {'y', 'yes'}


def local_path(label):
    value = input(label).strip().strip('"')
    return Path(value).expanduser().absolute() if value else None


def verify_identity(server):
    return yes(f'{server.host}:{server.port} {server.fingerprint}\n'
               'Does this match the SSH fingerprint in your provider console? [y/N] ')


def replacement(args):
    from node_replacement import replace_node
    args.identity = verify_identity
    output = replace_node(args)
    print('New operator folder:', output)
    print('Import updated VPN profiles for the new A.' if args.node == 'entry' else
          'Use your existing COLDWIRE profiles with the new B.')
    return output


def files_menu(folder):
    home = restore_backup.data_home()
    files = [home / 'desktop.json', *(folder / name for name in ('operator.json', 'devices.json', 'known_hosts')),
             *sorted(folder.glob('*.vpn')), *sorted((home / 'backups').glob('*.cwbackup')),
             *sorted((home / 'backup-keys').glob('*.key.*'))]
    paths = [path for path in files if regular(path)]
    for index, path in enumerate(paths, 1):
        print(f'{index:2}  {path}')
    print('Enter a number or a path to a profile, backup, recovery key or routing list. Enter to return.')
    answer = input('File: ').strip().strip('"')
    if not answer:
        return
    if answer.isdecimal() and 1 <= int(answer) <= len(paths):
        path = paths[int(answer) - 1]
    else:
        path = Path(answer).expanduser().absolute()
        if path.suffix.lower() not in ('.vpn', '.cwbackup', '.cwkey', '.dpapi') and not path.name.endswith('.amnezia.json'):
            raise ValueError('Choose a COLDWIRE file')
    if not regular(path):
        raise ValueError('Choose a regular file')
    action = input('1 Copy to a folder\n2 Delete local file\n0 Back\n> ').strip()
    if action == '1':
        directory = local_path('Destination folder: ')
        if directory is not None:
            copy_private(path, directory / path.name)
    elif action == '2':
        if path.suffix in ('.cwkey', '.dpapi'):
            print('The backup may be unusable without another recovery key.')
        if path.name in ('operator.json', 'devices.json', 'known_hosts'):
            print('The panel will lose installation information. The servers keep their current state.')
        if yes(f'Delete {path.name} from this computer? [y/N] '):
            with locked(folder):
                path.unlink()


def select_operator(args, folder):
    args.folder = folder = folder.resolve()
    settings = getattr(args, 'settings', None)
    if settings is not None:
        settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            values = json.loads(settings.read_text(encoding='utf-8')) if regular(settings) else {}
        except ValueError:
            values = {}
        if not isinstance(values, dict):
            values = {}
        replace_private(settings, json.dumps(values | {'operator': str(folder)}, ensure_ascii=False, indent=2) + '\n')


def panel(args):
    while True:
        try:
            operator = args.folder / 'operator.json'
            installed = regular(operator)
            existing, unit = False, None
            if installed:
                try:
                    manifest = json.loads(operator.read_text())
                    assert_operator(manifest)
                    existing, _, unit, _ = panel_backends(manifest)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    print(f'COLDWIRE: Cannot read the operator folder: {error}', file=sys.stderr)
                    installed = False
            migration = existing and unit == PILOT_SPA
            can_replace = installed and not existing and unit != PILOT_SPA
            print('\nCOLDWIRE')
            if installed:
                print('1 Status\n2 List users and devices\n3 Add device and export profile\n'
                      '4 Revoke device\n5 SSH to entry\n6 SSH to exit\n7 Revoke user and all their devices\n'
                      '8 Import an AmneziaVPN profile' + ('\n9 Exit migration' if migration else ''))
                print('11 Create backup\n14 Save status report\n17 New installation')
                if can_replace:
                    print('18 Replace A or B')
                print('19 Check ports on A and B')
            else:
                print('1 Install COLDWIRE')
            print('10 Restore from backup\n12 Update split-tunneling lists\n'
                  '13 Open operator folder\n15 Copy or delete files\n0 Exit')
            print('Operator folder:', args.folder)
            choice = input('> ').strip()
            if choice == '0':
                return
            if choice == '13':
                folder = local_path('Operator folder: ')
                if folder:
                    assert_operator(json.loads((folder / 'operator.json').read_text()))
                    select_operator(args, folder)
            elif choice == '15':
                files_menu(args.folder)
            elif (choice == '1' and not installed) or (choice == '17' and installed):
                destination = local_path('New operator folder: ' if installed else
                                         f'New operator folder (Enter for {args.folder}): ')
                if destination is None and not installed:
                    destination = args.folder
                if destination is not None:
                    setup = argparse.Namespace(**vars(args))
                    setup.folder, setup.strict_host_keys = destination, True
                    setup.entry = setup.exit = setup.entry_user = setup.exit_user = None
                    console_install(setup)
                    select_operator(args, destination)
            elif choice in ('1', '14') and installed:
                output = local_path('New JSON report file: ') if choice == '14' else None
                if choice == '1' or output:
                    status(argparse.Namespace(folder=args.folder, output=output))
            elif choice == '19' and installed:
                ports = input('Additional TCP ports (up to 16, space or comma separated; Enter for SSH only): ')
                check_ports(argparse.Namespace(folder=args.folder, tcp_ports=ports))
            elif choice in ('2', '3', '4', '7') and installed:
                args.action, args.name = {'2': 'list', '3': 'add', '4': 'revoke', '7': 'revoke-user'}[choice], None
                args.user = None
                if choice == '3':
                    args.name = input('Device name: ').strip()
                    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', args.name):
                        raise ValueError('Use 1–48 ASCII letters, digits, _ or -')
                    args.user = input('User name (Enter to use the device name): ').strip()
                    stored = args.folder / (args.name + '.vpn')
                    destination = local_path(f'Save profile as (Enter for {stored}): ') or stored
                    _, message = issue_and_export(lambda: manage(args), stored, destination)
                    print(message)
                elif choice == '2':
                    manage(args)
                else:
                    args.name = input('User name: ' if choice == '7' else 'Device name: ').strip()
                    if args.name and yes(f'Revoke access for {args.name}? [y/N] '):
                        manage(args)
            elif choice in ('5', '6') and installed:
                args.node = 'entry' if choice == '5' else 'exit'
                args.remote_command = []
                ssh(args)
            elif choice == '8' and installed:
                args.source = args.output = args.client_profile = None
                args.name = input('Device name: ').strip()
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', args.name):
                    raise ValueError('Use 1–48 ASCII letters, digits, _ or -')
                args.user = input('User name (Enter to use the device name): ').strip()
                stored = args.folder / (args.name + '-coldwire.vpn')
                destination = local_path(f'Save profile as (Enter for {stored}): ') or stored
                _, message = issue_and_export(lambda: import_profile(args), stored, destination)
                print(message)
            elif choice == '9' and migration:
                migration_menu(args.folder)
            elif choice == '10':
                recovery_menu()
            elif choice == '11' and installed:
                path = input('Backup folder (Enter for the local backup folder): ').strip().strip('"')
                portable = os.name == 'nt' and input('Use a portable recovery key? [y/N] ').strip().lower() in ('y', 'yes')
                backup_action(argparse.Namespace(folder=args.folder, to=Path(path) if path else None,
                                                  portable_key=portable))
            elif choice == '12':
                lists_menu(args.folder)
            elif choice == '18' and can_replace:
                node = {'a': 'entry', 'b': 'exit'}.get(input('Replace A (entry) or B (exit)? ').strip().lower())
                if node:
                    print('A replacement requires updated profiles. After switching B, reconnect with the same profile if needed.')
                    destination = local_path('New operator folder: ')
                    if destination and yes('Configure and switch the relay to the replacement? [y/N] '):
                        options = {'node': node, 'to': destination, node: None, node + '_user': None}
                        select_operator(args, replacement(argparse.Namespace(**(vars(args) | options))))
        except (EOFError, KeyboardInterrupt):
            return
        except (*PANEL_ERRORS, *RECOVERY_ERRORS, subprocess.CalledProcessError) as error:
            print(f'COLDWIRE: {error}', file=sys.stderr)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    default = ROOT / 'private/coldwire-installation'
    home = restore_backup.data_home()
    installed = home / 'access-panel'
    if not (default / 'operator.json').is_file() and (installed / 'operator.json').is_file():
        default = installed
    settings = home / 'desktop.json'
    if regular(settings):
        try:
            saved = Path(json.loads(settings.read_text(encoding='utf-8'))['operator'])
            if regular(saved / 'operator.json'):
                default = saved
        except (OSError, ValueError, TypeError, KeyError):
            pass
    parser.add_argument('--folder', type=Path, default=default)
    parser.add_argument('--allow-private-endpoint', action='store_true', help='Allow local VM/LAN addresses for setup')
    commands = parser.add_subparsers(dest='command')
    setup = commands.add_parser('install')
    setup.add_argument('--allow-private-endpoint', action='store_true', default=argparse.SUPPRESS)
    setup.add_argument('--strict-host-keys', action='store_true')
    for role in ('entry', 'exit'):
        setup.add_argument('--' + role)
        setup.add_argument('--' + role + '-user')
        setup.add_argument('--' + role + '-fingerprint')
    users = commands.add_parser('manage')
    users.add_argument('action', nargs='?', choices=('add', 'revoke', 'revoke-user', 'list',
                                                   'pause', 'resume', 'pause-user', 'resume-user'))
    users.add_argument('name', nargs='?')
    users.add_argument('--user')
    users.add_argument('--routing', choices=('all', 'ru-services', 'ru-direct'))
    users.add_argument('--json', action='store_true')
    login = commands.add_parser('ssh')
    login.add_argument('node', choices=('entry', 'exit'))
    login.add_argument('remote_command', nargs=argparse.REMAINDER)
    commands.add_parser('status').add_argument('--output', type=Path)
    ports = commands.add_parser('ports', help='Check TCP reachability and list listening sockets on A and B')
    ports.add_argument('--tcp-ports', default='', help='Up to 16 extra TCP ports separated by spaces or commas')
    replace = commands.add_parser('replace-node', help='Move A or B to a clean native server')
    replace.add_argument('node', choices=('entry', 'exit'))
    replace.add_argument('--to', required=True, type=Path, help='New operator folder')
    for role in ('entry', 'exit'):
        replace.add_argument('--' + role)
        replace.add_argument('--' + role + '-user')
        replace.add_argument('--' + role + '-fingerprint')
    migration = commands.add_parser('import-profile', help='Enroll an existing AmneziaWG peer and export its COLDWIRE profile')
    migration.add_argument('source', type=Path)
    migration.add_argument('name')
    migration.add_argument('--client-profile', type=Path)
    migration.add_argument('--output', type=Path)
    migration.add_argument('--user')
    cutover = commands.add_parser('migrate-exit', help='Move B from Docker to systemd')
    cutover.add_argument('action', choices=('stage', 'status', 'confirm', 'rollback'))
    cutover.add_argument('--timeout', type=int, default=600, help='Rollback timeout in seconds (stage only)')
    restore_backup.parser_options(commands.add_parser('restore', help='Check a backup or recover an installation'))
    backup = commands.add_parser('backup', help='Back up A, B and the operator folder')
    backup.add_argument('--to', type=Path, help='Destination folder for the encrypted archive')
    backup.add_argument('--portable-key', action='store_true', help='Protect the recovery key with a passphrase instead of Windows DPAPI')
    update_lists.parser_options(commands.add_parser('update-lists', help='Generate the two AmneziaVPN split-tunneling lists'))
    args = parser.parse_args()
    args.settings = settings
    try:
        return {None: panel, 'install': console_install, 'manage': manage, 'ssh': ssh, 'status': status, 'ports': check_ports,
                'import-profile': import_profile, 'migrate-exit': migrate_exit, 'replace-node': replacement,
                'restore': restore_action, 'backup': backup_action, 'update-lists': update_lists.generate}[args.command](args)
    except (*PANEL_ERRORS, *RECOVERY_ERRORS, subprocess.CalledProcessError) as error:
        parser.exit(1, f'COLDWIRE: {type(error).__name__}: {error}\n')


if __name__ == '__main__':
    sys.exit(main())
