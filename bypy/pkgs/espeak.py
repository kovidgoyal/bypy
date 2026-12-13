#!/usr/bin/env python
# License: GPLv3 Copyright: 2025, Kovid Goyal <kovid at kovidgoyal.net>

from bypy.constants import iswindows
from bypy.utils import cmake_build, replace_in_file


def main(args):
    if iswindows:
        # MSVC does not support __has_include_next and errors out when it is
        # used in a #if so define it to 0 as there are no system versions of
        # these headers on Windows anyway
        for x in ('endian', 'getopt', 'unistd'):
            replace_in_file(
                f'src/include/compat/{x}.h', '#if __has_include_next(',
                '#ifndef __has_include_next\n#define __has_include_next(header) 0\n#endif\n#if __has_include_next(')
    cmake_build(
        BUILD_SHARED_LIBS='ON', USE_MBROLA='OFF', USE_LIBSONIC='OFF', USE_LIBPCAUDIO='OFF', USE_SPEECHPLAYER='OFF',
    )
