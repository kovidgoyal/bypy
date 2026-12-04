#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import os
import re

from bypy.constants import CL, is_arm64, ismacos, iswindows
from bypy.utils import (
    copy_headers, current_build_arch, install_binaries,
    is_cross_half_of_lipo_build, msbuild, replace_in_file, run
)

needs_lipo = True


def main(args):
    replace_in_file('dll.cpp', 'WideToChar', 'WideToUtf')
    if iswindows:
        if is_arm64:
            # UnRARDll.vcxproj only defines Win32/x64 configurations; build directly with MSVC ARM64
            with open('UnRARDll.vcxproj', 'r', encoding='utf-8') as f:
                vcx = f.read()
            cpp_files = [m for m in re.findall(r'<ClCompile\s+Include="([^"]+\.cpp)"', vcx) if os.path.exists(m)]
            link_args = ['/link', 'advapi32.lib', 'shell32.lib', 'ole32.lib', 'powrprof.lib', 'user32.lib', 'version.lib']
            if os.path.exists('dll.def'):
                link_args.append('/DEF:dll.def')
            run(
                CL, '/nologo', '/MD', '/EHsc', '/LD', '/O2', '/std:c++17',
                '/D_WIN32', '/DWIN32', '/DRARDLL', '/DSILENT', '/DUNRAR', '/D_UNICODE', '/DUNICODE',
                *cpp_files, '/Fe:unrar.dll', *link_args,
            )
            install_binaries('unrar.dll', 'bin')
            install_binaries('unrar.lib', 'lib', fname_map=lambda x: 'UnRAR.lib')
        else:
            msbuild('UnRARDll.vcxproj')
            install_binaries('./build/*/Release/unrar.dll', 'bin')
            install_binaries('./build/*/Release/UnRAR.lib', 'lib')
        # from bypy.utils import run_shell
        # run_shell()
    else:
        flags = '-fPIC'
        if ismacos:
            replace_in_file('makefile', 'libunrar.so', 'libunrar.dylib')
            if is_cross_half_of_lipo_build():
                flags += f' -arch {current_build_arch()}'
            replace_in_file('makefile', 'LDFLAGS=', f'LDFLAGS=-arch {current_build_arch()} ')
            flags += ' -std=c++11'
        replace_in_file('makefile', 'CXXFLAGS=', f'CXXFLAGS={flags} ')
        run('make -j4 lib')
        install_binaries('libunrar.' + ('dylib' if ismacos else 'so'), 'lib')
    copy_headers('*.hpp', destdir='include/unrar')
