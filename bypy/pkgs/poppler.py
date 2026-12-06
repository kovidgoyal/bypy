#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import os
import re

from bypy.constants import PREFIX, iswindows
from bypy.utils import (cmake_build, install_binaries, replace_in_file,
                        windows_cmake_build)


def main(args):
    cmake_args = dict(
        ENABLE_CPP='0',
        ENABLE_GLIB='OFF',
        ENABLE_GOBJECT_INTROSPECTION='OFF',
        ENABLE_QT5='OFF',
        ENABLE_QT6='OFF',
        ENABLE_GPGME='OFF',
        ENABLE_NSS3='OFF',
        ENABLE_BOOST='OFF',
        ENABLE_HARFBUZZ='OFF',
        ENABLE_LIBCURL='OFF',
        BUILD_GTK_TESTS='OFF',
        BUILD_QT5_TESTS='OFF',
        BUILD_CPP_TESTS='OFF',
    )
    # poppler unconditionally searches for cairo which we dont want
    replace_in_file('CMakeLists.txt',
                    re.compile(r'macro_optional_find_package\(Cairo [^)]*\)'),
                    'set(CAIRO_FOUND false)')
    if iswindows:
        # MSVC instantiates the destructor of a by-value unique_ptr
        # parameter in the inline constructor, where Array is incomplete
        replace_in_file(
            'poppler/Object.h',
            'explicit Object(std::unique_ptr<Array> arrayA)',
            'explicit Object(std::unique_ptr<Array> &&arrayA)')
        opjinc = f'{PREFIX}/include/openjpeg'.replace('\\', '/')
        opjlib = f'{PREFIX}/lib/openjp2.lib'.replace('\\', '/')
        replace_in_file(
            'CMakeLists.txt',
            'find_package(OpenJPEG)',
            'set(OpenJPEG_FOUND true)\n'
            'set(OPENJPEG_MAJOR_VERSION 2)\n'
            f'set(OPENJPEG_INCLUDE_DIRS {opjinc})\n'
        )
        replace_in_file(
            'CMakeLists.txt',
            'set(poppler_LIBS ${poppler_LIBS} openjp2)',
            'set(poppler_LIBS ${poppler_LIBS} %s)' % opjlib
        )
        # poppler finds brotli only via pkg-config, which we dont have on
        # windows, so create the imported target it expects manually
        inc = f'{PREFIX}/include'.replace('\\', '/')
        brotlilib = f'{PREFIX}/lib/brotlidec.lib'.replace('\\', '/')
        replace_in_file(
            'CMakeLists.txt',
            'find_soft_mandatory_package(ENABLE_BROTLI libbrotlidec ${BROTLI_REQUIRED_VERSION})',
            'if(ENABLE_BROTLI)\n'
            '  add_library(PkgConfig::libbrotlidec INTERFACE IMPORTED)\n'
            '  set_target_properties(PkgConfig::libbrotlidec PROPERTIES\n'
            f'    INTERFACE_INCLUDE_DIRECTORIES "{inc}"\n'
            f'    INTERFACE_LINK_LIBRARIES "{brotlilib}")\n'
            'endif()\n'
        )
        windows_cmake_build(**cmake_args)
        install_binaries('build/utils/*.exe', 'bin')
        install_binaries('build/*.dll', 'bin')
        install_binaries('build/*.lib', 'lib')
    else:
        cmake_build(**cmake_args)


def install_name_change(old_name, is_dep):
    bn = os.path.basename(old_name)
    if bn.startswith('libpoppler'):
        return os.path.join(PREFIX, 'lib', bn)
    return old_name
