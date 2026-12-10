# License: GPLv3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>


import os
import re

from bypy.constants import islinux, iswindows
from bypy.utils import qt_build, replace_in_file, require_ram


def main(args):
    require_ram(8)
    conf = '-feature-qtwebengine-build -feature-qtwebengine-widgets-build'
    conf += ' -no-feature-qtwebengine-quick-build'
    conf += ' -no-feature-webengine-rust-build'
    # we include ffmpeg for Qt Multimedia anyway we already have the proprietary codecs
    conf += ' -webengine-proprietary-codecs'
    if islinux:
        # use system ICU otherwise there is 10MB duplication
        conf += ' -webengine-icu'

    if iswindows:
        replace_in_file('cmake/QtToolchainHelpers.cmake', 'set(x64List x86_64 AMD64', 'set(x64List x86_64 AMD64 amd64') # ))
        # for some reason the MSVC version checks fail
        replace_in_file(
            'configure.cmake',
            re.compile(r'qt_webengine_configure_check\("(visual-studio|msvc-2019|msvc-2022)".+?\)', re.DOTALL),
            '')
        # With /Zc:preprocessor MSVC errors out on the undefined function-like
        # macro __has_include_next even though defined(__clang__) is false, so
        # split the check into nested conditionals
        replace_in_file(
            'src/3rdparty/chromium/third_party/dav1d/libdav1d/include/compat/msvc/stdatomic.h',
            re.compile(r'^#if\s+defined\(__clang__\)\s*&&\s*__has_include_next\(<stdatomic\.h>\)', re.MULTILINE),
            '#if defined(__clang__)\n#if __has_include_next(<stdatomic.h>)\n#define DAV1D_USE_CLANG_STDATOMIC\n#endif\n#endif\n#ifdef DAV1D_USE_CLANG_STDATOMIC')
        # MSVC fails to compile std::ranges::find with a projection from
        # std::unique_ptr to the pointee, so use std::ranges::find_if with
        # a comparison lambda instead
        replace_in_file(
            'src/3rdparty/chromium/content/browser/cookie_store/cookie_store_manager.cc',
            re.compile(r'std::ranges::find\(\s*(\w+),\s*\*(\w+),\s*&std::unique_ptr<CookieChangeSubscription>::operator\*\)'),
            r'std::ranges::find_if(\1, [&](const std::unique_ptr<CookieChangeSubscription>& p) { return *p == *\2; })')
        # In the RepeatingCallback overload of DoFileSystemOperation, MSVC
        # confuses the enclosing function template's multiple parameter packs
        # when expanding CallbackArgs inside the lambda that wraps the
        # callback, deducing the wrong number of arguments. Replace the lambda
        # with BindPostTaskToCurrentDefault() which does the same thing and is
        # what the OnceCallback overload already uses.
        replace_in_file(
            'src/3rdparty/chromium/content/browser/file_system_access/file_system_access_manager_impl.h',
            re.compile(
                r'base::BindRepeating\(\s*\[\]\(scoped_refptr<base::SequencedTaskRunner> runner,.+?'
                r'base::SequencedTaskRunner::GetCurrentDefault\(\),\s*std::move\(callback\)\)', re.DOTALL),
            'base::BindPostTaskToCurrentDefault(std::move(callback))')

    qt_build(conf, for_webengine=True)


def is_ok_to_check_universal_arches(x):
    return os.path.basename(x) not in ('gn',)
