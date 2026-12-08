"""Move one node of a native COLDWIRE installation to a clean host."""

from contextlib import contextmanager
import json
import os
import re
import shlex
import zlib

import coldwire_access as panel
from convert_profile import awg_section, client_config, convert, decode, encode
from deploy import DeployError, ENTRY_FILES, EXIT_FILES, REMOTE, Remote, host_identity, package
from desktop_files import copy_private, regular
from exit_config import write_private
from operator_lock import locked, workspace_operation
from restore_backup import restrict_directory

RELAY = '/etc/blackice-relay.nft'
EXIT_STATE = '/etc/awg-relay-kit-exit/server.json'


def substitute_address(text, previous, current, *, minimum=1):
    pattern = r'(?<![\d.])' + re.escape(previous) + r'(?![\d.])'
    updated, count = re.subn(pattern, current, text)
    if count < minimum:
        raise DeployError('The confirmed configuration does not contain the expected peer address')
    return updated


def export_profiles(source, destination, manifest, new_host):
    address = manifest['ssh'][0]['host']
    devices = panel.load_devices(source / 'devices.json')
    device_keys = {item['spa'].lower() for item in devices.values()}
    for path in sorted(source.glob('*.vpn')):
        if not regular(path):
            continue
        if new_host == address:
            copy_private(path, destination / path.name)
            continue
        try:
            profile = decode(path.read_bytes())
            client = client_config(awg_section(profile))
            key = client['coldwireSpa']['key'].lower()
        except (ValueError, KeyError, TypeError, AttributeError, zlib.error):
            continue
        if key in device_keys and client['hostName'] == address and client['port'] == manifest['awg_port']:
            updated = convert(profile, new_host, manifest['awg_port'], spa_key=key, spa_port=manifest['spa_port'])
            updated['description'] = profile.get('description', 'AmneziaWG')
            write_private(destination / path.name, encode(updated))


@contextmanager
def temporary_directory(remote):
    directory = remote.run('mktemp -d /tmp/cw-node-XXXXXXXX').decode().strip()
    if not re.fullmatch(r'/tmp/cw-node-[A-Za-z0-9]+', directory):
        raise DeployError('Unexpected remote temporary path')
    try:
        yield directory
    finally:
        remote.run(f'rm -rf -- {directory}', check=False)


def verify_vpn(a, b, manifest):
    _, _, _, keyfile = panel.panel_backends(manifest)
    keys = json.loads(a.run(f'cat {keyfile}'))['devices']
    address, port = manifest['ssh'][0]['host'], manifest['awg_port']
    if keys:
        with temporary_directory(b) as tmp:
            panel.install_file(b, 'spa_access.py', tmp)
            panel.put(b, f'{tmp}/probe.key', keys[0] + '\n')
            b.run(f'python3 {tmp}/spa_access.py request {address} {tmp}/probe.key --port {manifest["spa_port"]}')
    else:
        # All devices were revoked. Probe the relay with a short, root-only test lease.
        origin = b.server.address
        a.run(f"nft add element inet coldwire_access spa_clients '{{ {origin} timeout 60s }}'")
    panel.probe_relay(b, address, port)


def stage_retained(remote, rules, directory):
    panel.install_file(remote, 'stage-lockdown.sh', panel.TOOLS, 0o700)
    panel.put(remote, f'{directory}/lockdown.nft', rules)
    ticket = remote.run(f'{panel.STAGE} stage-node {directory}/lockdown.nft; '
                        f'cat {panel.CONFIG}/pending.timer').decode().strip()
    if not re.fullmatch(r'coldwire-lockdown-rollback-[0-9a-f-]{36}', ticket):
        raise DeployError('Unexpected firewall rollback ticket')
    return ticket


def prepare_new(remote, peer, path, manifest, exit_port, folder):
    is_entry = remote.server.role == 'entry'
    spa = manifest['spa_port']
    relay_port = manifest['awg_port']
    ssh_port = panel.choose_ssh(remote)
    rules = (remote.server.role, path['dev'], peer['host'], exit_port, ssh_port, spa, relay_port)
    panel.setup_firewall(remote, panel.firewall(*rules, retain_ssh=remote.server.port), panel.firewall(*rules))
    panel.ssh_listener(remote, ssh_port, (folder / 'ssh.pub').read_bytes(),
                       f'{peer["host"]}:{peer["port"]}' if is_entry else None)
    return {'role': remote.server.role, 'host': remote.server.host, 'port': ssh_port,
            'user': remote.server.username, 'fingerprint': panel.fingerprint(remote)}


def guarded_install(new, retained, manifest, future, folder, exit_port, args, setup):
    is_entry = new.server.role == 'entry'
    index = 0 if is_entry else 1
    peer = manifest['ssh'][1 - index]
    former = manifest['ssh'][index]
    path = panel.route(new, peer['host'])
    if path.get('prefsrc') != new.server.address:
        raise DeployError('The replacement route must use the supplied node address')
    retained_old_path = panel.route(retained, former['host'])
    retained_new_path = panel.route(retained, new.server.address)
    if any(retained_old_path.get(key) != retained_new_path.get(key) for key in ('dev', 'prefsrc')):
        raise DeployError('The retained node uses a different interface or source address toward the replacement')
    candidate = prepare_new(new, peer, path, manifest, exit_port, folder)
    future['ssh'][index] = candidate
    active = retained.run(f'cat {panel.CONFIG}/active.nft').decode()
    rules = substitute_address(active, former['host'], candidate['host'])
    pending = folder / 'operator.pending.json'
    write_private(pending, json.dumps(future, indent=2) + '\n')
    # Keep the new bootstrap connection until the retained host and both managed listeners are verified.
    confirmed = False
    retained_ticket = None
    try:
        new.run(f'CW_ROLLBACK_AFTER=10min {panel.STAGE} stage {panel.CONFIG}/stage.nft; '
                'systemctl enable --now coldwire-lockdown-ssh.service')
        setup()
        with temporary_directory(retained) as tmp:
            stage_rules = (substitute_address(active, former['host'], f'{{ {former["host"]}, {candidate["host"]} }}')
                           if is_entry else rules)
            retained_ticket = stage_retained(retained, stage_rules, tmp)
            if not is_entry:
                relay = substitute_address(retained.run(f'cat {RELAY}').decode(),
                                           former['host'], candidate['host'], minimum=3)
                sshd = retained.run(f'cat {panel.CONFIG}/sshd.conf').decode()
                old_open = f'PermitOpen {former["host"]}:{former["port"]}'
                lines = sshd.splitlines()
                if lines.count(old_open) != 1:
                    raise DeployError('Unexpected SSH forwarding configuration on A')
                lines[lines.index(old_open)] = f'PermitOpen {candidate["host"]}:{candidate["port"]}'
                panel.put(retained, f'{tmp}/relay.nft', relay)
                panel.put(retained, f'{tmp}/sshd.conf', '\n'.join(lines) + '\n')
                retained.run(f'{panel.STAGE} redirect {tmp}/relay.nft {tmp}/sshd.conf '
                             f'{peer["host"]} {manifest["awg_port"]}')
        bootstrap = (new.server, retained.server) if is_entry else (retained.server, new.server)
        authorized = panel.authorizer(args)
        with authorized(future, folder, bootstrap) as (a, b):
            (a if is_entry else b).run(f'{panel.STAGE} confirm; {panel.STAGE} stage {panel.CONFIG}/final.nft')
        with authorized(future, folder, bootstrap) as (a, b):
            verify_vpn(a, b, future)
            fresh = a if is_entry else b
            fresh.run(f'{panel.STAGE} confirm')
            panel.protect_startup(fresh)
            if is_entry:
                with temporary_directory(b) as tmp:
                    panel.put(b, f'{tmp}/lockdown.nft', rules)
                    b.run(f'{panel.STAGE} update-node {tmp}/lockdown.nft')
                a.run('bash /var/lib/awg-relay-kit/confirm-entry.sh')
            (b if is_entry else a).run(f'{panel.STAGE} confirm')
            confirmed = True
        pending.replace(folder / 'operator.json')
    finally:
        if not confirmed:
            tasks = [(new, '')]
            if retained_ticket:
                tasks.insert(0, (retained, ' ' + retained_ticket))
            for remote, ticket in tasks:
                try:
                    remote.run(f'{panel.STAGE} rollback{ticket}', check=False, timeout=20)
                except panel.PANEL_ERRORS:
                    pass  # The remote timer also rolls back after losing the connection.


@workspace_operation
def replace_node(args):
    source, chosen = args.folder.resolve(), args.to.expanduser()
    destination = chosen.resolve()
    if source in destination.parents or os.path.lexists(chosen):
        raise ValueError('Choose a new operator folder outside the current folder')
    manifest = json.loads((source / 'operator.json').read_text())
    panel.assert_operator(manifest)
    if panel.panel_backends(manifest)[:3] != (False, None, 'coldwire-spa.service'):
        raise ValueError('Node replacement needs the native COLDWIRE installer on both nodes')
    if args.node not in ('entry', 'exit'):
        raise ValueError('Choose entry or exit')
    for name in ('spa_port', 'awg_port'):
        if type(manifest[name]) is not int or not 1 <= manifest[name] <= 65535:
            raise ValueError('Invalid UDP port in operator.json')
    new_server = panel.read_server(args.node, args)
    if new_server.host in {node['host'] for node in manifest['ssh']}:
        raise ValueError('Enter an IPv4 address different from both installed nodes')
    identity = getattr(args, 'identity', None)
    if not new_server.fingerprint:
        new_server.fingerprint = host_identity(new_server)
        if not identity or not identity(new_server):
            raise ValueError('Replacement SSH fingerprint was not confirmed')
    future = manifest | {'ssh': list(manifest['ssh'])}
    is_entry = args.node == 'entry'
    with locked(destination):
        destination.mkdir(mode=0o700)
        restrict_directory(destination)
        for name in ('admin.key', 'ssh', 'ssh.pub', 'known_hosts', 'devices.json'):
            copy_private(source / name, destination / name)
        new_entry = new_server.address if is_entry else manifest['ssh'][0]['host']
        export_profiles(source, destination, manifest, new_entry)
        with panel.authorizer(args)(manifest, source) as (old_a, old_b):
            for node in (old_a, old_b):
                node.run(f'test ! -e {panel.CONFIG}/pending.nft; '
                         f'cmp -s {panel.CONFIG}/active.nft {panel.CONFIG}/final.nft; {panel.LIVE_TABLE}')
            new = Remote(new_server, destination / 'known_hosts', False)
            try:
                if new.run('cat /etc/machine-id') in (old_a.run('cat /etc/machine-id'), old_b.run('cat /etc/machine-id')):
                    raise DeployError('Replacement resolves to an installed host')
                exit_port = json.loads(old_b.run(f'cat {EXIT_STATE}'))['port']
                if type(exit_port) is not int or not 1 <= exit_port <= 65535:
                    raise ValueError('Invalid port on the current exit')
                files = ENTRY_FILES if is_entry else EXIT_FILES + ('servers/preflight-host.sh',)
                new.upload(package(files))
                new.run(f'bash {new.kit}/servers/preflight-host.sh --bootstrap')
                new.promote()
                new.run(f'rm -rf -- {shlex.quote(new.stage)}', privileged=False)
                new.stage = None
                private = ' --allow-private-endpoint' if args.allow_private_endpoint else ''
                if is_entry:
                    peer = manifest['ssh'][1]['host']
                    relay_port = manifest['awg_port']
                    env = f'env AWG_ALLOW_PRIVATE_ENDPOINT={int(args.allow_private_endpoint)}'
                    new.run(f'{env} bash {REMOTE}/servers/install-entry.sh {new_server.host} {peer} {relay_port} {exit_port}')
                    config = json.loads(old_a.run(f'cat {panel.SPA}'))
                    binary = panel.spa_binary()
                    iface = panel.route(new, peer)['dev']
                    gate = panel.admission_gate(iface, new_server.host, relay_port)
                    guarded_install(new, old_b, manifest, future, destination, exit_port, args,
                                    lambda: panel.setup_spa(new, new_server.host, gate, config, binary, manifest['spa_port']))
                else:
                    old_a.run('command -v conntrack >/dev/null || '
                              '(apt-get update -o Acquire::Retries=3 && '
                              'env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends conntrack)')
                    with temporary_directory(old_b) as origin:
                        snapshot = old_b.run(f'{panel.NATIVE} backup --output {origin}/backup >&2; '
                                             f'tar -czf - -C {origin}/backup .', output_limit=64_000_000)
                    new.run('command -v nft >/dev/null || '
                            '(apt-get update -o Acquire::Retries=3 && '
                            'env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends nftables)')

                    def restore():
                        with temporary_directory(new) as target:
                            panel.put(new, f'{target}/backup.tar.gz', snapshot)
                            new.run(f'tar -xzf {target}/backup.tar.gz -C {target}; rm -f {target}/backup.tar.gz; '
                                    f'{panel.NATIVE} restore --backup {target} --endpoint {new_server.address} '
                                    f'--entry {new_entry} --entry-port {manifest["awg_port"]} --under-lockdown{private}')

                    guarded_install(new, old_a, manifest, future, destination, exit_port, args, restore)
            finally:
                try:
                    if new.stage and re.fullmatch(r'/tmp/awg-relay-deploy-[A-Za-z0-9]+', new.stage):
                        new.run(f'rm -rf -- {shlex.quote(new.stage)}', privileged=False, check=False)
                finally:
                    new.close()
    return destination
