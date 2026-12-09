"""Network checks from a trusted SSH observer to the configured relay nodes."""

import base64
import ipaddress
from itertools import islice
import json
import re
import secrets
import shlex

from deploy import DeployError
from servers.spa_access import AUTHORIZE, DISCOVER, SIZE


_TCP_BATCH = 512
_TCP_WORKERS = 128
_FULL_CONNECTS_PER_SECOND = 256
_TCP_STATES = frozenset({'reachable', 'refused', 'timeout', 'network_error'})

_TCP = """\
import asyncio
import json
import socket
import sys

async def main():
    endpoints = json.loads(sys.argv[1])
    timeout = float(sys.argv[2])
    limit = asyncio.Semaphore(int(sys.argv[3]))
    rate = int(sys.argv[4])
    loop = asyncio.get_running_loop()

    async def probe(index, host, port):
        if rate:
            await asyncio.sleep(index / rate)
        async with limit:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
                    conn.setblocking(False)
                    await asyncio.wait_for(loop.sock_connect(conn, (host, port)), timeout)
                return 'reachable'
            except ConnectionRefusedError:
                return 'refused'
            except (asyncio.TimeoutError, TimeoutError):
                return 'timeout'
            except OSError:
                return 'network_error'

    print(json.dumps(await asyncio.gather(*(probe(index, *endpoint) for index, endpoint in enumerate(endpoints)))))

asyncio.run(main())
"""

_UDP = """\
import base64
import socket
import sys

try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as conn:
        conn.settimeout(2)
        conn.connect((sys.argv[1], int(sys.argv[2])))
        conn.send(base64.b64decode(sys.argv[3]))
        print(base64.b64encode(conn.recv(int(sys.argv[4]))).decode('ascii'))
except socket.timeout:
    sys.exit(2)
except ConnectionRefusedError:
    sys.exit(3)
"""

_AWG = """\
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

interface, config_file = sys.argv[1:]
config = Path(config_file)
bin_dir = Path('/usr/local/libexec/awg-relay-kit')

def command(*args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=3)

def interrupted(signum, frame):
    raise SystemExit(128 + signum)

signal.signal(signal.SIGHUP, interrupted)
signal.signal(signal.SIGTERM, interrupted)

process = None
owned = False
try:
    if command('ip', 'link', 'show', 'dev', interface).returncode == 0:
        raise RuntimeError
    awg = shutil.which('awg')
    if awg and command('ip', 'link', 'add', 'dev', interface, 'type', 'amneziawg').returncode == 0:
        owned = True
        if command(awg, 'setconf', interface, config).returncode != 0:
            if command('ip', 'link', 'del', 'dev', interface).returncode != 0:
                raise RuntimeError
            owned = False
    if not owned:
        awg = bin_dir / 'awg'
        daemon = bin_dir / 'amneziawg-go'
        if not (os.access(awg, os.X_OK) and os.access(daemon, os.X_OK) and Path('/dev/net/tun').exists()):
            print('KIT_ERROR=OBSERVER_AWG_UNAVAILABLE', file=sys.stderr)
            sys.exit(1)
        process = subprocess.Popen([daemon, '-f', interface], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env=dict(os.environ, GOMAXPROCS='1', GOMEMLIMIT='32MiB'))
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError
            if command(awg, 'show', interface, 'public-key').returncode == 0:
                owned = True
                break
            time.sleep(0.1)
        else:
            raise RuntimeError
        if command(awg, 'setconf', interface, config).returncode != 0:
            raise RuntimeError

    config.unlink()
    if command('ip', 'link', 'set', 'dev', interface, 'up').returncode != 0:
        raise RuntimeError
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        latest = command(awg, 'show', interface, 'latest-handshakes')
        if latest.returncode != 0:
            raise RuntimeError
        fields = latest.stdout.split()
        if len(fields) == 2 and int(fields[1]) > 0:
            print('handshake')
            break
        time.sleep(0.25)
    else:
        print('timeout')
except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
    print('KIT_ERROR=OBSERVER_AWG_FAILED', file=sys.stderr)
    sys.exit(1)
finally:
    try:
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if owned and command('ip', 'link', 'show', 'dev', interface).returncode == 0:
            if command('ip', 'link', 'del', 'dev', interface).returncode != 0:
                print('KIT_ERROR=OBSERVER_AWG_CLEANUP', file=sys.stderr)
                sys.exit(1)
    finally:
        config.unlink(missing_ok=True)
        try:
            config.parent.rmdir()
        except FileNotFoundError:
            pass
"""


def _python(source, *arguments):
    return shlex.join(['python3', '-c', source, *map(str, arguments)])


def _port(number):
    if type(number) is not int or not 1 <= number <= 65535:
        raise ValueError('Observer port must be between 1 and 65535.')
    return number


def _check_cancel(cancel):
    if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
        raise InterruptedError('External port check cancelled.')


class TcpInterrupted(InterruptedError):
    def __init__(self, results):
        super().__init__('External TCP check cancelled.')
        self.results = results


class Observer:
    """Run probes on the selected observer with the saved pair as the only targets."""

    def __init__(self, remote, addresses):
        if set(addresses) != {'entry', 'exit'}:
            raise ValueError('Observer requires addresses for the saved A and B nodes.')
        self.remote = remote
        self.addresses = {role: str(ipaddress.IPv4Address(address)) for role, address in addresses.items()}

    def route_source(self, role):
        output = self.remote.run(f'ip -j -4 route get {self.addresses[role]}', privileged=False, timeout=5)
        route = json.loads(output)[0]
        source = route.get('prefsrc') or route.get('src')
        return str(ipaddress.IPv4Address(source))

    def tcp(self, ports, cancel, progress=None):
        targets = {role: sorted({_port(port) for port in numbers}) for role, numbers in ports.items()}
        if not set(targets) <= self.addresses.keys():
            raise ValueError('Unexpected observer target role.')
        total = sum(map(len, targets.values()))
        results = {role: {} for role in targets}
        checks = ((role, port) for role, numbers in targets.items() for port in numbers)
        full = total > _TCP_BATCH
        timeout, workers = (0.75, _TCP_WORKERS) if full else (1.5, 16)
        batch_size = _TCP_BATCH if full else 64
        checked = 0
        try:
            _check_cancel(cancel)
            while batch := list(islice(checks, batch_size)):
                endpoints = [(self.addresses[role], port) for role, port in batch]
                command = _python(_TCP, json.dumps(endpoints), timeout, workers,
                                  _FULL_CONNECTS_PER_SECOND if full else 0)
                states = json.loads(self.remote.run(command, privileged=False, timeout=12, output_limit=16_384))
                if (not isinstance(states, list) or len(states) != len(batch)
                        or any(not isinstance(state, str) or state not in _TCP_STATES for state in states)):
                    raise DeployError('Observer returned invalid TCP results.')
                for (role, port), state in zip(batch, states):
                    results[role][port] = state
                checked += len(batch)
                if progress is not None:
                    progress(checked, total)
                _check_cancel(cancel)
        except InterruptedError as error:
            raise TcpInterrupted(results) from error
        return results

    def udp(self, role, port, payload):
        if (not isinstance(payload, bytes) or len(payload) != SIZE
                or (payload != bytes(SIZE) and payload[:4] not in (DISCOVER, AUTHORIZE))):
            raise ValueError('Observer UDP requires a COLDWIRE SPA frame.')
        encoded = base64.b64encode(payload).decode('ascii')
        command = _python(_UDP, self.addresses[role], _port(port), encoded, SIZE + 1)
        status, response = self.remote.run(command, privileged=False, check=False, timeout=5, output_limit=256)
        if status == 2:
            raise TimeoutError('No SPA reply from the selected node.')
        if status == 3:
            raise ConnectionRefusedError('The observer received a UDP refusal.')
        if status:
            raise DeployError('Observer UDP command failed.')
        data = base64.b64decode(response.strip(), validate=True)
        if len(data) > SIZE + 1:
            raise DeployError('Observer returned an oversized UDP response.')
        return data

    def awg(self, role, endpoint_port, config_text, cancel):
        endpoint = f'{self.addresses[role]}:{_port(endpoint_port)}'
        config_text = config_text.replace('\r\n', '\n')
        original_size = len(config_text.encode())
        sections = re.findall(r'^\s*\[([^\]]+)\][ \t]*$', config_text, re.MULTILINE)
        endpoints = re.findall(r'^[ \t]*Endpoint[ \t]*=[ \t]*([^\r\n#;]+)', config_text, re.MULTILINE | re.IGNORECASE)
        if (original_size > 65_536 or '\0' in config_text or sections != ['Interface', 'Peer']
                or [item.strip() for item in endpoints] != [endpoint]):
            raise ValueError('Observer AWG requires a single-peer profile for the selected node.')
        nonprobe_fields = r'^[ \t]*(?:ListenPort|FwMark|PersistentKeepalive)[ \t]*=.*(?:\n|$)'
        config_text = re.sub(nonprobe_fields, '', config_text, flags=re.MULTILINE | re.IGNORECASE)
        config = (config_text.rstrip() + '\nPersistentKeepalive = 1\n').encode()
        _check_cancel(cancel)
        base = self.remote.run('mktemp -d /tmp/cw-observer-XXXXXXXX', privileged=False, timeout=5).decode().strip()
        if not re.fullmatch(r'/tmp/cw-observer-[A-Za-z0-9]{8}', base):
            raise DeployError('Unexpected observer temporary directory.')
        path = base + '/profile.conf'
        interface = 'cwp' + secrets.token_hex(4)
        try:
            with self.remote.sftp.open(path, 'wb') as stream:
                stream.chmod(0o600)
                stream.write(config)
            _check_cancel(cancel)
            result = self.remote.run(_python(_AWG, interface, path), timeout=28, output_limit=1024).strip()
            _check_cancel(cancel)
        finally:
            try:
                self.remote.sftp.remove(path)
            except FileNotFoundError:
                pass
            finally:
                try:
                    self.remote.sftp.rmdir(base)
                except FileNotFoundError:
                    pass
        if result not in (b'handshake', b'timeout'):
            raise DeployError('Observer returned an invalid AWG result.')
        return result == b'handshake'
