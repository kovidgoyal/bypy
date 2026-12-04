#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import glob
import os
from bypy.constants import CL, is_arm64, iswindows, ismacos
from bypy.utils import walk, run, install_binaries, msbuild, current_build_arch, replace_in_file


needs_lipo = True


def main(args):
    if iswindows:
        if is_arm64:
            inc_dirs = [
                '.',
                'common/include',
                'image/sys',
                'jxrgluelib',
                'jxrtestlib',
            ]
            c_files = (
                sorted(glob.glob('image/sys/*.c'))
                + sorted(glob.glob('image/decode/*.c'))
                + sorted(glob.glob('image/encode/*.c'))
                + sorted(glob.glob('jxrgluelib/*.c'))
                + sorted(glob.glob('jxrtestlib/*.c'))
                + ['jxrencoderdecoder/JxrDecApp.c']
            )
            run(
                CL, '/nologo', '/MD', '/O2', '/DWIN32', '/DDISABLE_PERF_MEASUREMENT',
                *[f'/I{d}' for d in inc_dirs], *c_files, '/Fe:JXRDecApp-calibre.exe',
            )
            install_binaries('JXRDecApp-calibre.exe', 'bin')
        else:
            sln = r'jxrencoderdecoder\JXRDecApp_vc14.vcxproj'
            msbuild(sln)

            def fname_map(x):
                return os.path.basename(x).rpartition('.')[0] + '-calibre.exe'

            for f in walk():
                if f.endswith('.exe'):
                    install_binaries(f, 'bin', fname_map=fname_map)
    else:
        if ismacos:
            flags = ''
            if current_build_arch():
                flags += f'-arch {current_build_arch()} '
            replace_in_file('Makefile', 'CFLAGS=', f'CFLAGS={flags}')
            replace_in_file('Makefile', 'CXXFLAGS=', f'CXXFLAGS={flags}')
            replace_in_file('jxrgluelib/JXRGlueJxr.c', '#include <JXRGlue.h>', '#include <JXRGlue.h>\n#include <wchar.h>')
            replace_in_file('image/decode/segdec.c', '#include "strcodec.h"', '''
#include "strcodec.h"
#include <libkern/OSByteOrder.h>
#define _byteswap_ulong OSSwapInt32
''')
        run('make', os.path.join(os.getcwd(), 'build/JxrDecApp'))
        install_binaries('build/JxrDecApp', 'bin')
