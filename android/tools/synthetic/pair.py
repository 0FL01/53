"""Run from the control host with two installed, provisioned .gate APKs. No install or reset."""
import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
import zipfile

PKG = 'org.dmsg.client.gate'
TRACES = re.compile(r'synthetic-(?:[0-9]+|profile)\.csv')


def check_target(apk):
    # Fail before touching either phone, including when given an older test APK.
    # Each current test method also checks the actual CallAudio field at runtime.
    with zipfile.ZipFile(apk) as archive:
        for name in archive.namelist():
            if re.fullmatch(r'classes[0-9]*\.dex', name) and b'Lorg/dmsg/client/SyntheticAudio;' in archive.read(name):
                return
    raise ValueError('Expected synthetic target APK')


class Phone:
    def __init__(self, base, role, serial, device, hashes, ssh=None):
        self.out = base / role
        self.out.mkdir()
        self.ssh = ssh
        self.adb = ['adb', '-s', serial]
        for key, want in [('ro.serialno', serial), ('ro.product.device', device)]:
            if self.read('shell', 'getprop', key).decode().strip() != want:
                raise ValueError(f'{role}: wrong device')
        for pkg, want in zip((PKG, PKG + '.test'), hashes):
            path = self.read('shell', 'pm', 'path', pkg).decode().strip().removeprefix('package:')
            if pkg + '-' not in path or not re.fullmatch(r'/data/app/[\w/+.=~-]+/base.apk', path):
                raise ValueError(f'{role}: unexpected installation')
            if self.read('shell', 'sha256sum', path).decode().split()[0] != want:
                raise ValueError(f'{role}: wrong {pkg}')
        self.hashes = hashes
        for name in self.files():
            self.read('shell', 'run-as', PKG, 'rm', 'cache/' + name)
        if self.files():
            raise ValueError('Stale synthetic trace')

    def cmd(self, *args):
        cmd = self.adb + list(args)
        if not self.ssh:
            return cmd
        return self.ssh + ['env -i HOME="$HOME" PATH=/usr/bin:/bin ' + shlex.join(cmd)]

    def read(self, *args):
        return subprocess.check_output(self.cmd(*args), timeout=60)

    def files(self):
        names = self.read('shell', 'run-as', PKG, 'ls', '-1', 'cache').decode().splitlines()
        return sorted((n for n in names if TRACES.fullmatch(n)), key=lambda n: (len(n), n))

    def run(self, method, seconds, ready=None):
        cmd = self.cmd('shell', 'am', 'instrument', '-w', '-r', '-e', 'class',
                       'org.dmsg.client.CallClientGatesTest#synthetic' + method,
                       '-e', 'signal_seconds', str(seconds), '-e', 'call_cloud_resolver', 'false',
                       PKG + '.test/androidx.test.runner.AndroidJUnitRunner')
        codes = []
        final = None
        ok = listener = False
        start = time.monotonic()
        frames = []
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as proc:
            for line in proc.stdout:
                line = line.strip()
                if line == 'INSTRUMENTATION_STATUS: client_call_listener_ready=true' and ready:
                    listener = True
                    ready.set()
                elif line.startswith('INSTRUMENTATION_STATUS_CODE: '):
                    codes.append(int(line.split(': ')[1]))
                elif line.startswith('INSTRUMENTATION_CODE: '):
                    final = int(line.split(': ')[1])
                elif line == 'OK (1 test)':
                    ok = True
                elif match := re.search(r'CallClientGatesTest.kt:\d+', line):
                    frames.append(match[0])
                elif line.startswith('INSTRUMENTATION_STATUS: client_call_state='):
                    state = json.loads(line.split('=', 1)[1])
                    with (self.out / 'states.jsonl').open('a') as f:
                        print(json.dumps({k: state.get(k) for k in ('phase', 'reason', 'media_epoch',
                              'audio_failure', 'native_failed', 'captured_samples', 'submitted_samples')}), file=f)
        passed = ok and final == -1 and proc.returncode == 0 and 1 in codes and min(codes) >= 0 and codes[-1] == 0
        receipt = dict(framework=passed, ok=ok, final=final, adb=proc.returncode, codes=codes, frames=frames,
                       elapsed=round(time.monotonic() - start, 3), listener=listener, method=method,
                       seconds=seconds, installed=self.hashes)
        (self.out / 'receipt.json').write_text(json.dumps(receipt) + '\n')
        print(method, receipt, flush=True)
        empty_epochs = []
        with (self.out / 'signal.csv').open('xb') as signal:
            for name in self.files():
                data = self.read('exec-out', 'run-as', PKG, 'cat', 'cache/' + name)
                if not data and name != 'synthetic-profile.csv':
                    # Teardown can precede both PCM workers. Keep collecting subsequent epochs.
                    empty_epochs.append(int(name.removeprefix('synthetic-').removesuffix('.csv')))
                    continue
                if not data or len(data) > 8_000_000 or not re.fullmatch(rb'[a-zA-Z0-9_,.\n\r-]+', data):
                    raise ValueError(f'Invalid {name}')
                if name == 'synthetic-profile.csv':
                    (self.out / 'profile.csv').write_bytes(data)
                else:
                    signal.write(data)
        if empty_epochs:
            receipt['empty_epochs'] = empty_epochs
            (self.out / 'receipt.json').write_text(json.dumps(receipt) + '\n')
            return False
        return passed and (self.out / 'profile.csv').is_file() and (self.out / 'signal.csv').stat().st_size > 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('apk_dir', type=Path, help='directory with target.apk, test.apk')
    parser.add_argument('output', type=Path, help='new directory per call')
    parser.add_argument('seconds', type=int, choices=range(30, 621), metavar='30..620')
    args = parser.parse_args()
    os.umask(0o077)
    check_target(args.apk_dir / 'target.apk')
    args.output.mkdir()
    hashes = [hashlib.sha256((args.apk_dir / n).read_bytes()).hexdigest() for n in ('target.apk', 'test.apk')]
    ssh = ['ssh', '-F', str(Path.home() / '.config/53/ssh.conf'), 'oneplus-adb']
    moto = Phone(args.output, 'moto', 'ZY22JFJ5LP', 'cancunf', hashes)
    one = Phone(args.output, 'oneplus', '2bcd17fa', 'OnePlus7Pro', hashes, ssh)
    ready = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        incoming = pool.submit(one.run, 'Incoming', args.seconds, ready)
        while not ready.wait(0.5):
            if incoming.done():
                incoming.result()
                raise RuntimeError('No listener')
        caller = moto.run('Outgoing', args.seconds)
        return 0 if incoming.result() and caller else 1


if __name__ == '__main__':
    raise SystemExit(main())
