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


def get_conf(arch='64'):
    cache = getattr(get_conf, 'cache', {})
    if arch not in cache:
        arm_conf = os.path.join(base_dir(), 'windows-arm64.conf')
        conf_path = arm_conf if (arch == 'arm64' and os.path.exists(arm_conf)) else os.path.join(base_dir(), 'windows.conf')
        cache[arch] = parse_conf_file(conf_path)
        get_conf.cache = cache
    return cache[arch]


def singleinstance():
    name = f'bypy-windows-singleinstance-{os.getcwd()}'
    return single_instance(name)


def setup_parser(p):
    p.add_argument('--arch', default='64', choices=('64', '32', 'arm64'), help='The architecture to build for')
    setup_build_parser(p)
    p.set_defaults(func=main)


def main(args):
    vm_key = 'windows-arm64' if (args.arch == 'arm64' and os.path.exists(os.path.join(base_dir(), 'windows-arm64.conf'))) else 'windows'
    vm = get_vm_spec(vm_key)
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

    conf = get_conf(args.arch)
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

    if not singleinstance():
        raise SystemExit(
            'Another instance of the windows container is running')

    def do_sign_installers() -> None:
        if sign_installers:
            for x in os.listdir(output_dir):
                if x.lower().rpartition('.')[-1] in ('exe', 'msi'):
                    print(f'Signing: {x}')
                    sign_path(os.path.join(output_dir, x))
    rsync.main(sources_dir, pkg_dir, output_dir, cmd, args, prefix=prefix, name=f'sw{args.arch}', callback_after_get=do_sign_installers)
