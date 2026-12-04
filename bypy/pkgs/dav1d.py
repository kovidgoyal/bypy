#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

from bypy.constants import is_arm64, iswindows
from bypy.utils import meson_build


needs_lipo = True


def main(args):
    kw = dict(
        enable_tools="false",
        enable_tests="false",
        enable_examples="false",
        default_library="shared",
    )
    if iswindows and is_arm64:
        kw["enable_asm"] = "false"
    meson_build(needs_nasm=not (iswindows and is_arm64), **kw)
