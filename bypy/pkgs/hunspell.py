#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import glob
import os
import shutil

from bypy.constants import BIN, CL, current_build_arch, is_arm64, ismacos
from bypy.utils import (
    ModifiedEnv, copy_headers, current_dir, install_binaries, iswindows,
    msbuild, replace_in_file, run, simple_build, walk
)

needs_lipo = True


def main(args):
    if iswindows:
        if is_arm64:
            # Hunspell.sln only ships x86/x64 project platforms; compile directly with MSVC ARM64
            hsrc = os.path.abspath('src/hunspell')
            msvc_dir = os.path.abspath('msvc')
            cfg_h = os.path.join(msvc_dir, 'config.h')
            if os.path.exists(cfg_h):
                shutil.copy2(cfg_h, os.path.join(hsrc, 'config.h'))
            vis_in = os.path.join(hsrc, 'hunvisapi.h.in')
            if os.path.exists(vis_in):
                with open(vis_in, 'r', encoding='utf-8') as f:
                    vis = f.read().replace('@HUNSPELL_STATIC_ONLY@', '0').replace('@HAVE_VISIBILITY@', '0')
                with open(os.path.join(hsrc, 'hunvisapi.h'), 'w', encoding='utf-8') as f:
                    f.write(vis)
            cxx_files = sorted(glob.glob(os.path.join(hsrc, '*.cxx')))
            with current_dir(hsrc):
                run(
                    CL, '/nologo', '/MD', '/EHsc', '/LD', '/O2',
                    '/DBUILDING_LIBHUNSPELL', '/DWIN32',
                    f'/I{hsrc}', f'/I{msvc_dir}',
                    *cxx_files, '/Fe:libhunspell.dll',
                )
                install_binaries('libhunspell.dll', 'bin')
                install_binaries('libhunspell.lib', 'lib')
        else:
            with current_dir('msvc'):
                msbuild('Hunspell.sln', configuration='Release_dll')
                dll = lib = False
                for f in walk('.'):
                    if os.path.basename(f) == 'libhunspell.dll':
                        install_binaries(f, 'bin')
                        dll = True
                    elif os.path.basename(f) == 'libhunspell.lib':
                        install_binaries(f, 'lib')
                        lib = True
                if not dll or not lib:
                    raise Exception('Failed to find the hunspell dlls')
        # from bypy.utils import run_shell
        # run_shell()
        copy_headers('src/hunspell/*.hxx', destdir='include/hunspell')
        copy_headers('src/hunspell/*.h', destdir='include/hunspell')
        copy_headers('msvc/*.h', destdir='include/hunspell')
    else:
        env = {}
        if ismacos:
            env['PATH'] = BIN + os.pathsep + os.environ['PATH']
            env['LIBTOOLIZE'] = 'glibtoolize'
            env['LIBTOOL'] = 'glibtool'
        with ModifiedEnv(**env):
            run('autoreconf -fv')
        if ismacos:
            replace_in_file('configure', '-keep_private_externs', f'-keep_private_externs -arch {current_build_arch()} ')
        conf = '--disable-dependency-tracking'
        env = {}
        simple_build(conf)
