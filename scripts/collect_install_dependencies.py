#!/usr/bin/env python3
"""Run only on a disposable clean Debian 13 amd64 RELEASE BUILDER, never a server.

Packages come from one fixed point in time of the official Debian archive
(snapshot.debian.org), so the locked versions stay available after Debian
updates. APT verifies signed Debian metadata and .deb hashes. Resolve once, then
sign the entire downloaded dependency closure into the release. Server
installation never resolves/downloads dependencies. A security update is a
deliberate change of apt_snapshot AND versions in the lock, followed by a new
acceptance run. If a locked version is not in the snapshot, the build fails.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile

KEYRING = '/usr/share/keyrings/debian-archive-keyring.gpg'


def snapshot_sources(timestamp):
    if not isinstance(timestamp, str) or not re.fullmatch(r'20[0-9]{6}T[0-9]{6}Z', timestamp):
        raise ValueError('apt_snapshot muss ein fester Zeitpunkt JJJJMMTTThhmmssZ sein.')
    base = 'https://snapshot.debian.org/archive'
    # Old Release files are past Valid-Until by design. Only that expiry check is
    # off, only for these sources; signatures and hashes remain mandatory.
    options = f'[arch=amd64 signed-by={KEYRING} check-valid-until=no]'
    return (f'deb {options} {base}/debian/{timestamp} trixie main\n'
            f'deb {options} {base}/debian-security/{timestamp} trixie-security main\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    lock = json.loads((Path(__file__).resolve().parents[1] / 'infrastructure/installer/debian13-amd64.lock.json').read_text())
    if args.output.exists() and any(args.output.iterdir()):
        parser.error('Neuen leeren Ausgabeordner wählen; keine alten .deb-Versionen beimischen.')
    args.output.mkdir(parents=True, exist_ok=True)
    packages = [f'{k}={v}' for k, v in lock['direct_packages'].items()]
    # Resolve against an EMPTY package status database. Otherwise APT omits
    # dependencies already present in the builder and minimal target servers fail.
    # Download-only never unpacks packages or changes the real dpkg database, and
    # the builder's own APT sources and package lists are neither used nor changed.
    with tempfile.TemporaryDirectory(prefix='fca-dependency-state-') as state:
        state = Path(state)
        (state / 'status').touch()
        (state / 'lists/partial').mkdir(parents=True)
        (state / 'sources.list').write_text(snapshot_sources(lock['apt_snapshot']))
        # APT drops privileges to _apt, which must be able to read the lists.
        state.chmod(0o755)
        isolated = [
            '-o', 'Dir::State::status=' + str(state / 'status'),
            '-o', 'Dir::State::extended_states=' + str(state / 'extended_states'),
            '-o', 'Dir::State::lists=' + str(state / 'lists'),
            '-o', 'Dir::Cache::pkgcache=', '-o', 'Dir::Cache::srcpkgcache=',
            '-o', 'Dir::Etc::sourcelist=' + str(state / 'sources.list'),
            '-o', 'Dir::Etc::sourceparts=/dev/null',
            '-o', 'Acquire::Retries=5',
        ]
        subprocess.check_call(['apt-get', *isolated, '--error-on=any', 'update'])
        subprocess.check_call(['apt-get', *isolated, '-y', '--download-only', '--no-install-recommends',
            '-o', 'Dir::Cache::archives=' + str(args.output.resolve()), 'install', *packages])
        # Include exact direct packages even if already present in the baseline image.
        subprocess.check_call(['apt-get', *isolated, 'download', *packages], cwd=args.output)
    print('Vollständigen Satz vor Freigabe in frischer Debian-VM offline installieren und testen.')


if __name__ == '__main__':
    main()
