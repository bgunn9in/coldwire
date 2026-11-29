import hashlib
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


HOOK = """
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

if Path(sys.argv[0]).name == 'coldwire_access.py':
    sys.path.insert(0, str(Path.cwd()))
    import update_lists as lists
    data = lists.ROOT / 'data'
    lists.live_sources = lambda: (
        lists.read_networks(data / 'ru-networks.txt'),
        lists.read_networks(data / 'protected-vpn-networks.txt'),
        (data / 'service-addresses.txt').read_text().split(),
    )
    lists.ROOT = Path(__file__).parent

    def fixture_dns(url):
        parsed = urlsplit(url)
        assert parsed.hostname == 'dns.google'
        hostname = parse_qs(parsed.query)['name'][0]
        answers = {'dedicated.example.invalid': ['2.56.0.0', '2.56.0.1'],
                   'changed.example.invalid': ['2.56.0.1']}[hostname]
        return json.dumps({'Status': 0, 'Answer': [{'type': 1, 'data': address} for address in answers]})

    lists.fetch = fixture_dns
"""


def run_menu(root, env, allow_offline=False):
    operator = root / 'empty-operator'
    output = root / 'generated'
    before = set(output.glob('ru-lists-*'))
    launcher = ['cmd.exe', '/d', '/c', 'COLDWIRE-Admin.cmd'] if os.name == 'nt' else ['bash', 'COLDWIRE-Admin.sh']
    choices = '12\n3\n\ny\n0\n' if allow_offline else '12\n3\n\n0\n'
    run = subprocess.run([*launcher, '--folder', operator.name], input=choices,
                         text=True, encoding='utf-8', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         cwd=root, env=env, timeout=180)
    print(run.stdout, end='', flush=True)
    run.check_returncode()
    [new] = set(output.glob('ru-lists-*')) - before
    assert '12 Update split-tunneling lists' in run.stdout
    assert '3 Russian services and dedicated CDNs' in run.stdout
    assert not operator.exists()
    return new, run.stdout


def read_list(path):
    return [ipaddress.IPv4Network(item['ip']) for item in json.loads(path.read_bytes())]


archive_path = Path(sys.argv[1]).resolve()
print(f'{archive_path.name} SHA-256 {hashlib.sha256(archive_path.read_bytes()).hexdigest()}', flush=True)
with TemporaryDirectory(prefix='coldwire menu ') as temp:
    workspace = Path(temp)
    panel = workspace / 'extracted panel'
    with ZipFile(archive_path) as archive:
        assert archive.testzip() is None
        assert json.loads(archive.read('data/verified-cdn-ipv4.json')) == []
        archive.extractall(panel)
    env = dict(os.environ, PYTHONUTF8='1', PIP_NO_INPUT='1')
    allow_offline = '--allow-offline' in sys.argv[2:]
    live, messages = run_menu(panel, env, allow_offline)
    standard = {'ru-direct.amnezia.json', 'ru-services.amnezia.json'}
    assert {item.name for item in live.iterdir()} == standard
    if 'No verified dedicated CDN addresses are currently available.' in messages:
        print('PASS current sources produced both standard lists', flush=True)
    else:
        assert allow_offline and 'Use bundled snapshots instead?' in messages
        assert 'The dedicated CDN list requires current DNS data.' in messages
        for filename in standard:
            assert (live / filename).read_bytes() == (panel / filename).read_bytes()
        print('PASS network failure offered offline generation and reproduced both snapshots', flush=True)

    fixture = workspace / 'synthetic data'
    (fixture / 'data').mkdir(parents=True)
    (fixture / 'sitecustomize.py').write_text(HOOK, encoding='utf-8')
    records = [{'hostname': hostname + '.example.invalid', 'ipv4': address,
                'evidence': 'https://example.invalid/fixture'}
               for hostname, address in [('dedicated', '2.56.0.0'), ('changed', '2.56.0.2')]]
    (fixture / 'data/verified-cdn-ipv4.json').write_text(json.dumps(records), encoding='utf-8')
    env.pop('COLDWIRE_LISTS_GITHUB_TOKEN', None)
    synthetic, messages = run_menu(panel, env | {'PYTHONPATH': str(fixture)})
    cdn = 'ru-services-cdn.amnezia.json'
    assert {item.name for item in synthetic.iterdir()} == standard | {cdn}
    base = read_list(synthetic / 'ru-services.amnezia.json')
    combined = read_list(synthetic / cdn)
    assert combined == list(ipaddress.collapse_addresses([*base, ipaddress.IPv4Network('2.56.0.0/32')]))
    for address in ('2.56.0.1', '2.56.0.2'):
        assert all(ipaddress.IPv4Address(address) not in prefix for prefix in combined)
    sys.path.insert(0, str(panel))
    import update_lists
    routes = update_lists.legacy_routes(combined) + 1
    assert routes <= 2004
    assert (panel / 'data/verified-cdn-ipv4.json').read_bytes().strip() == b'[]'
    print(f'PASS fixture added a single /32. {routes}/2004 Android 10 routes including the VPN interface.')
