#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import os

from virtual_machine.run import shutdown, wait_for_ssh

from .authenticode import EnsureSignedInTree, sign_path, initialize_hsm
from .conf import parse_conf_file
from .constants import base_dir
from .sign_server import run_server
from .utils import setup_build_parser, single_instance
from .vms import Rsync, get_vm_spec


def get_conf():
    ans = getattr(get_conf, 'ans', None)
    if ans is None:
        ans = get_conf.ans = parse_conf_file(
                os.path.join(base_dir(), 'windows.conf'))
    return ans


def singleinstance(arch: str) -> bool:
    name = f'bypy-windows-{arch}-singleinstance-{os.getcwd()}'
    return single_instance(name)


def setup_parser(p):
    p.add_argument('--arch', default='64', choices=('64', '32', 'arm64'), help='The architecture to build for')
    setup_build_parser(p)
    p.set_defaults(func=main)


def main(args):
    # Use windows_<arch> from virtual-machines.conf, falling back to windows
    vm = get_vm_spec('windows', args.arch, default=get_vm_spec('windows'))
    if args.action == 'shutdown':
        shutdown(vm)
        return
    output_dir = os.path.join(base_dir(), 'b', 'windows', args.arch, 'dist')
    pkg_dir = os.path.join(base_dir(), 'b', 'windows', args.arch, 'pkg')
    sources_dir = os.path.join(base_dir(), 'b', 'sources-cache')
    sign_installers = getattr(args, 'sign_installers', False)
    if sign_installers:
        initialize_hsm()
        signer = EnsureSignedInTree(pkg_dir)

    port = wait_for_ssh(vm)
    rsync = Rsync(vm, port)
    if sign_installers:
        signer.wait_till_finished_or_exit()
        print(f'Signed {signer.signed_count} dependency files in {pkg_dir}')

    os.makedirs(sources_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(pkg_dir, exist_ok=True)

    conf = get_conf()
    win_prefix, python = conf['root'], conf['python']
    perl, ruby = conf.get('perl', 'perl.exe'), conf.get('ruby', 'ruby.exe')
    mesa = conf.get('mesa', 'C:/mesa')
    nodejs = conf.get('nodejs', 'node.exe')

    drive = win_prefix[0].lower()
    path = win_prefix[2:].replace('\\', '/').replace('//', '/')
    prefix = f'/cygdrive/{drive}{path}'
    win_prefix = win_prefix.replace('/', os.sep)
    ba = f'windows-{args.arch}'
    cmd = [
        python, os.path.join(win_prefix, 'bypy'),
        f'"BYPY_ROOT={win_prefix}"', f'BUILD_ARCH={args.arch}',
        f'"PERL={perl}"', f'"RUBY={ruby}"',
        f'"MESA={mesa}"', f'BYPY_ARCH={ba}', f'"NODEJS={nodejs}"'
    ]
    if sign_installers:
        sign_server = run_server()
        remote_port = rsync.setup_port_forwarding(sign_server.server_address[1])
        cmd.append(f'"SIGN_SERVER_PORT={remote_port}"')
    if args.action == 'shell':
        return rsync.run_shell(sources_dir, pkg_dir, output_dir, cmd, ba, args, prefix=prefix, name=f'sw{args.arch}')
    if args.action == 'reconnect':
        return rsync.reconnect(sources_dir, pkg_dir, output_dir, cmd, ba, args, prefix=prefix, name=f'sw{args.arch}')

    if not singleinstance(args.arch):
        raise SystemExit(
            f'Another instance of the windows {args.arch} build is running')

    def do_sign_installers() -> None:
        if sign_installers:
            for x in os.listdir(output_dir):
                if x.lower().rpartition('.')[-1] in ('exe', 'msi'):
                    print(f'Signing: {x}')
                    sign_path(os.path.join(output_dir, x))
    rsync.main(sources_dir, pkg_dir, output_dir, cmd, args, prefix=prefix, name=f'sw{args.arch}', callback_after_get=do_sign_installers)
