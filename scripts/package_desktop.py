#!/usr/bin/env python3
"""Build and smoke-test the desktop operator package on the current OS."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from create_backup import PANEL_FILES
from desktop_icons import INK, PIXELS

NAME = 'COLDWIRE-Admin'
SPA = 'dist/coldwire-spa-linux-amd64'


def build_spa(destination):
    env = dict(os.environ, GOTOOLCHAIN='local', CGO_ENABLED='0', GOOS='linux', GOARCH='amd64')
    subprocess.run(['go', 'build', '-trimpath', '-buildvcs=false', '-ldflags', '-s -w',
                    '-o', destination, '.'], cwd=ROOT / 'servers/spa', env=env, check=True)


def export_icon(path):
    pixels = PIXELS['app']
    mark = Image.new('RGBA', (256, 256), '#070d13')
    draw = ImageDraw.Draw(mark)
    for y, row in enumerate(pixels):
        for x, char in enumerate(row):
            if char in INK:
                draw.rectangle((32 + 16*x, 32 + 16*y, 47 + 16*x, 47 + 16*y), fill=INK[char])
    mark.save(path)


def freeze(work, spa):
    asset = work / {'win32': 'coldwire.ico', 'darwin': 'coldwire.icns'}.get(sys.platform, 'coldwire.png')
    export_icon(asset)
    output = work / 'dist'
    command = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir', '--noupx',
               '--name', NAME, '--specpath', str(work), '--workpath', str(work / 'build'),
               '--distpath', str(output)]
    if sys.platform in ('win32', 'darwin'):
        command.extend(['--windowed', '--icon', str(asset)])
    if sys.platform == 'darwin':
        command.extend(['--osx-bundle-identifier', 'org.coldwire.admin'])
    data = [(ROOT / filename, str(Path(filename).parent)) for filename in sorted(PANEL_FILES)]
    data.append((spa, 'dist'))
    for path, target in data:
        command.extend(['--add-data', f'{path}:{target}'])
    subprocess.run([*command, str(ROOT / 'desktop_admin.py')], cwd=ROOT, check=True)
    return output, asset


def linux_package(work, output, asset, version):
    root = work / 'deb'
    program = root / 'opt' / 'coldwire-admin'
    program.parent.mkdir(parents=True)
    shutil.copytree(output / NAME, program, symlinks=True)
    (root / 'usr/bin').mkdir(parents=True)
    (root / 'usr/bin/coldwire-admin').symlink_to('/opt/coldwire-admin/' + NAME)
    desktop = root / 'usr/share/applications/coldwire-admin.desktop'
    desktop.parent.mkdir(parents=True)
    desktop.write_text('[Desktop Entry]\nType=Application\nName=COLDWIRE Admin\n'
                       'Exec=coldwire-admin\nIcon=coldwire-admin\nTerminal=false\nCategories=Network;System;\n')
    icon = root / 'usr/share/icons/hicolor/256x256/apps/coldwire-admin.png'
    icon.parent.mkdir(parents=True)
    shutil.copyfile(asset, icon)
    control = root / 'DEBIAN/control'
    control.parent.mkdir()
    arch = subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip()
    control.write_text(f'Package: coldwire-admin\nVersion: {version}\nArchitecture: {arch}\n'
                       'Maintainer: COLDWIRE contributors\n'
                       'Depends: openssh-client, libx11-6, libxext6, libxft2, libxrender1, libfontconfig1\n'
                       'Recommends: x-terminal-emulator\n'
                       'Section: net\nPriority: optional\nDescription: COLDWIRE desktop access panel\n')
    return root, arch


def package(output, version, supplied_spa=None):
    arch = platform.machine().lower().replace('amd64', 'x86_64')
    if sys.platform == 'darwin' and arch != 'arm64':
        raise ValueError('Build the macOS package with ARM64 Python on Apple Silicon')
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='coldwire-admin-build-') as tmp:
        work = Path(tmp)
        spa = work / Path(SPA).name
        if supplied_spa:
            shutil.copyfile(supplied_spa, spa)
        else:
            build_spa(spa)
        if not spa.read_bytes().startswith(b'\x7fELF'):
            raise ValueError('The bundled SPA program must be a Linux executable')
        frozen, asset = freeze(work, spa)
        verification = work / 'launch.json'
        if sys.platform == 'darwin':
            bundle = frozen / (NAME + '.app')
            artifact = output / f'{NAME}-macOS-{arch}.zip'
            subprocess.run(['codesign', '--verify', '--deep', '--strict', bundle], check=True)
            subprocess.run(['ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', bundle, artifact], check=True)
            unpacked = work / 'unpacked'
            subprocess.run(['ditto', '-x', '-k', artifact, unpacked], check=True)
            bundle = unpacked / bundle.name
            subprocess.run(['codesign', '--verify', '--deep', '--strict', bundle], check=True)
            executable = bundle / 'Contents/MacOS' / NAME
        elif sys.platform == 'win32':
            artifact = Path(shutil.make_archive(str(output / f'{NAME}-Windows-{arch}'), 'zip', frozen, NAME))
            unpacked = work / 'unpacked'
            shutil.unpack_archive(artifact, unpacked)
            executable = unpacked / NAME / (NAME + '.exe')
        else:
            root, arch = linux_package(work, frozen, asset, version)
            artifact = output / f'{NAME}-Linux-{arch}.deb'
            subprocess.run(['dpkg-deb', '--root-owner-group', '--build', root, artifact], check=True)
            unpacked = work / 'unpacked'
            subprocess.run(['dpkg-deb', '-x', artifact, unpacked], check=True)
            executable = unpacked / 'opt/coldwire-admin' / NAME
        subprocess.run([executable, '--smoke-file', verification], check=True, timeout=90)
        result = json.loads(verification.read_text())
        if result['pages'] != 6:
            raise ValueError('Desktop package did not render all six pages')
        checksum = hashlib.sha256(artifact.read_bytes()).hexdigest()
        (output / (artifact.name + '.sha256')).write_text(f'{checksum}  {artifact.name}\n')
        (output / (artifact.name + '.smoke.json')).write_text(json.dumps(result, indent=2) + '\n')
        print(artifact, result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--version', default='0.3.1')
    parser.add_argument('--spa-binary', type=Path, help='Use a previously built Linux amd64 executable')
    args = parser.parse_args()
    package(args.output.resolve(), args.version, args.spa_binary)
