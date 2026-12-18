#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2020, Kovid Goyal <kovid at kovidgoyal.net>

import os
import plistlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from uuid import uuid4

from .utils import run_shell, timeit

CODESIGN_CREDS = os.path.expanduser('~/code-signing/cert-cred')
CODESIGN_CERT = os.path.expanduser('~/code-signing/maccert.p12')
# The apple id file contains apple-id:key-id:issuer-id where key-id and
# issuer-id are for an App Store Connect API key, generated at
# https://appstoreconnect.apple.com/access/integrations/api (Team Keys,
# Developer access). The key itself must be in AuthKey_<key-id>.p8 in the same
# directory as this file. Keys do not expire unless revoked.
APPLE_ID = os.path.expanduser('~/code-signing/apple-notarization-creds')
path_to_entitlements = os.path.expanduser('~/entitlements.plist')


def run(*args):
    if len(args) == 1 and isinstance(args[0], str):
        args = shlex.split(args[0])
    if subprocess.call(args) != 0:
        raise SystemExit('Failed: {}'.format(args))


APPLE_INTERMEDIATE_CERTIFICATES = (
    'https://www.apple.com/certificateauthority/DeveloperIDG2CA.cer',
    'https://www.apple.com/certificateauthority/DeveloperIDCA.cer',
)


def find_signing_identity(keychain):
    raw = subprocess.check_output(
        ['security', 'find-identity', '-v', '-p', 'codesigning', keychain]).decode('utf-8')
    m = re.search(r'"([^"]+)"', raw)
    return m.group(1) if m else ''


def import_apple_intermediate_certificates(keychain):
    from urllib.request import urlopen
    for url in APPLE_INTERMEDIATE_CERTIFICATES:
        print('Importing intermediate certificate from:', url, file=sys.stderr)
        with urlopen(url, timeout=60) as res:
            data = res.read()
        with tempfile.NamedTemporaryFile(suffix='.cer') as f:
            f.write(data)
            f.flush()
            run('security', 'import', f.name, '-k', keychain)


@contextmanager
def make_certificate_useable():
    KEYCHAIN = tempfile.NamedTemporaryFile(suffix='.keychain',
                                           dir=os.path.expanduser('~'),
                                           delete=False).name
    os.remove(KEYCHAIN)
    KEYCHAIN_PASSWORD = '{}'.format(uuid4())
    # Create temp keychain
    run('security create-keychain -p "{}" "{}"'.format(KEYCHAIN_PASSWORD,
                                                       KEYCHAIN))
    # Append temp keychain to the user domain
    raw = subprocess.check_output(
        'security list-keychains -d user'.split()).decode('utf-8')
    existing_keychains = re.findall(r'"([^"]+)"', raw)
    run('security', 'list-keychains', '-d', 'user', '-s', KEYCHAIN, *existing_keychains)
    try:
        # Remove relock timeout
        run('security set-keychain-settings "{}"'.format(KEYCHAIN))
        # Unlock keychain
        run('security unlock-keychain -p "{}" "{}"'.format(
            KEYCHAIN_PASSWORD, KEYCHAIN))
        # Add certificate to keychain
        with open(CODESIGN_CREDS, 'r') as f:
            cert_pass = f.read().strip()
        # Add certificate to keychain and allow codesign to use it
        # Use -A instead of -T /usr/bin/codesign to allow all apps to use it
        run('security import {} -k "{}" -P "{}" -T "/usr/bin/codesign"'.format(
            CODESIGN_CERT, KEYCHAIN, cert_pass))
        cert_id = find_signing_identity(KEYCHAIN)
        if not cert_id:
            # The identity is not valid, most likely because the intermediate
            # Developer ID CA certificate that issued our certificate is not
            # present on this machine, so import it and try again.
            import_apple_intermediate_certificates(KEYCHAIN)
            cert_id = find_signing_identity(KEYCHAIN)
        if not cert_id:
            raw = subprocess.check_output(
                ['security', 'find-identity', '-p', 'codesigning', KEYCHAIN]).decode('utf-8')
            raise SystemExit(
                f'No valid code signing identity found in {CODESIGN_CERT}, the'
                f' certificate may have expired or been revoked. Output of security find-identity:\n{raw}')
        # Enable codesigning from a non user interactive shell
        run('security set-key-partition-list -S apple-tool:,apple: -s '
            f'-k "{KEYCHAIN_PASSWORD}" -D "{cert_id}" -t private "{KEYCHAIN}"')
        yield
    finally:
        # Delete temporary keychain
        run('security delete-keychain "{}"'.format(KEYCHAIN))


def codesign(items):
    if isinstance(items, str):
        items = [items]
    # If you get errors while codesigning that look like "A timestamp was
    # expected but not found" it means that codesign  failed to contact Apple's
    # time servers, probably due to network congestion
    #
    # --options=runtime enables the Hardened Runtime
    subprocess.check_call([
        'codesign', '--options=runtime', '--entitlements=' +
        path_to_entitlements, '--timestamp', '-s', 'Kovid Goyal'
    ] + list(items))


def verify_signature(appdir):
    run('codesign', '-vvv', '--deep', '--strict', appdir)
    try:
        run('spctl', '--verbose=4', '--assess', '--type', 'execute', appdir)
    except SystemExit:
        print('Verify signature failed, retrying', file=sys.stderr)
        time.sleep(1)
        run('spctl', '--verbose=4', '--assess', '--type', 'execute', appdir)


def create_entitlements_file(entitlements=None):
    with open(path_to_entitlements, 'wb') as f:
        f.write(plistlib.dumps(entitlements or {}))


def stapler_cmd():
    # Use stapler directly from the active developer directory rather than via
    # xcrun. xcrun runs xcodebuild -find to locate tools, and macOS refuses to
    # run xcodebuild from Xcode versions it considers too old (for example Xcode
    # 12.4 on Sequoia), killing it with SIGKILL, even though the stapler
    # binary itself works fine.
    try:
        dev_dir = subprocess.check_output(['xcode-select', '-p']).decode('utf-8').strip()
    except Exception:
        dev_dir = ''
    if dev_dir and os.access(q := os.path.join(dev_dir, 'usr', 'bin', 'stapler'), os.X_OK):
        return [q]
    return ['xcrun', 'stapler']


RCODESIGN = '/Users/Shared/rcodesign'
RCODESIGN_VERSION = '0.29.0'
RCODESIGN_SHA256 = 'd98372d5524226ccf9dc0eda03d4e4f5826182dabb2fc3f2bd303ed9113a748d'


def ensure_rcodesign():
    # rcodesign is a Rust re-implementation of Apple's code signing and
    # notarization tools: https://github.com/indygreg/apple-platform-rs
    # We use it instead of notarytool because it has its own HTTP/TLS stack,
    # notarytool uses the system NSURLSession which can hang on older macOS
    # versions when talking to Apple's notary servers.
    if os.access(RCODESIGN, os.X_OK):
        return RCODESIGN
    import hashlib
    import tarfile
    base = f'apple-codesign-{RCODESIGN_VERSION}-macos-universal'
    url = f'https://github.com/indygreg/apple-platform-rs/releases/download/apple-codesign/{RCODESIGN_VERSION}/{base}.tar.gz'
    print('Downloading rcodesign from', url)
    with tempfile.TemporaryDirectory() as tdir:
        tarball = os.path.join(tdir, 'rcodesign.tar.gz')
        subprocess.check_call(['curl', '--fail', '--location', '--output', tarball, url])
        with open(tarball, 'rb') as f:
            h = hashlib.sha256(f.read()).hexdigest()
        if h != RCODESIGN_SHA256:
            raise SystemExit(f'rcodesign download has incorrect SHA256: {h} != {RCODESIGN_SHA256}')
        with tarfile.open(tarball) as tf:
            src = tf.extractfile(f'{base}/rcodesign')
            data = src.read()
    tmp = RCODESIGN + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.chmod(tmp, 0o755)
    os.replace(tmp, RCODESIGN)
    return RCODESIGN


def notarize_app(app_path, name='program'):
    # See
    # https://developer.apple.com/documentation/xcode/notarizing_your_app_before_distribution/customizing_the_notarization_workflow?language=objc
    # and
    # https://developer.apple.com/documentation/xcode/notarizing_your_app_before_distribution/resolving_common_notarization_issues?language=objc
    with open(APPLE_ID) as f:
        _apple_id, key_id, issuer_id = f.read().strip().split(':')
    key_path = os.path.join(os.path.dirname(APPLE_ID), f'AuthKey_{key_id}.p8')
    if not os.path.exists(key_path):
        raise SystemExit(f'The App Store Connect API key {key_path} does not exist')
    rcodesign = ensure_rcodesign()

    zip_path = os.path.join(os.path.dirname(app_path), f'{name}.zip')
    print('Creating zip file for notarization')
    with timeit() as times:
        run('ditto', '-c', '-k', '--zlibCompressionLevel', '9', '--keepParent',
            app_path, zip_path)
    print('ZIP file of {} MB created in {} minutes and {} seconds'.format(
        os.path.getsize(zip_path) // 1024**2, *times))

    print('Submitting for notarization')
    try:
        with tempfile.TemporaryDirectory() as tdir, timeit() as times:
            api_key_file = os.path.join(tdir, 'api-key.json')
            run(rcodesign, 'encode-app-store-connect-api-key', '--output-path', api_key_file, issuer_id, key_id, key_path)
            timeout = 1 * 60 * 60
            cmd = [rcodesign, 'notary-submit', '--api-key-file', api_key_file, '--wait', '--max-wait-seconds', str(timeout), zip_path]
            try:
                cp = subprocess.run(cmd, timeout=timeout + 600)
            except subprocess.TimeoutExpired as e:
                raise TimeoutError(
                    f'Notarization did not complete in {timeout} seconds, probably, Apple\'s servers are having a meltdown. You can check the status'
                    f' of the submission with: {rcodesign} notary-log --api-key-file <encoded key JSON> <submission id printed above>') from e
            if cp.returncode != 0:
                print('Notarization failed for ZIP file:', zip_path)
                run_shell()
                raise SystemExit('Notarization failed!')
        print('Notarization done in {} minutes and {} seconds'.format(*times))
    finally:
        os.remove(zip_path)

    with timeit() as times:
        print('Stapling notarization ticket')
        # Use rcodesign to fetch and staple the ticket as Apple's stapler
        # also uses NSURLSession. Validation with stapler is offline.
        run(rcodesign, 'staple', app_path)
        run(*stapler_cmd(), 'validate', '-v', app_path)
        run('spctl', '--verbose=4', '--assess', '--type', 'execute', app_path)
    print('Stapling took {} minutes and {} seconds'.format(*times))
