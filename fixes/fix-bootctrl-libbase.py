#!/usr/bin/env python3
"""给设备树的 bootctrl/Android.bp 补 libbase，修 A16 下的链接失败。

背景（run #20 实测，2026-12-16）：
    ninja 跑到 96%（29961/30890）时链接
      //device/xiaomi/pearl/bootctrl:android.hardware.boot@1.2-mtkimpl
    报一串 undefined symbol，全是 android::base::*：
      GetIntProperty<int> / StringPrintf / Join / Basename / WriteFully / ReadFully / HexString
    因为该模块 static_libs 只有 ["libboot_control", "libfstab"]，
    而这两个静态库引用的 libbase 在 Android 16 下不再传递到最终链接。

为什么用 static 而不是 shared：
    该模块 recovery_available，被 recovery 里的 bootctl 使用；recovery 的库集合很小，
    静态链 libbase 保证 .so 自包含，不依赖 libbase.so 出现在 recovery ramdisk 上。

用法: fix-bootctrl-libbase.py <device_tree_dir>
退出码: 0 = 已补或本来就对；2 = 找不到目标模块；3 = 补完回读校验失败
"""
import re
import sys
import os

MODULE = "android.hardware.boot@1.2-mtkimpl"


def find_block(src, module):
    """返回 (start, end) —— 名为 module 的 cc_library_* 块（含花括号）。"""
    for m in re.finditer(r"cc_library_(?:shared|static)\s*\{", src):
        depth, i = 0, m.end() - 1
        while i < len(src):
            if src[i] == "{":
                depth += 1
            elif src[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        block = src[m.start():i + 1]
        nm = re.search(r'name:\s*"([^"]+)"', block)
        if nm and nm.group(1) == module:
            return m.start(), i + 1
    return None


def has_libbase(block):
    st = re.search(r"static_libs:\s*\[(.*?)\]", block, re.S)
    return bool(st and re.search(r'"libbase"', st.group(1)))


def main():
    tree = sys.argv[1].rstrip("/\\")
    path = os.path.join(tree, "bootctrl", "Android.bp")
    if not os.path.isfile(path):
        print(f"fix-bootctrl-libbase: 跳过（没有 {path}）")
        return 0

    src = open(path, encoding="utf-8").read()
    span = find_block(src, MODULE)
    if not span:
        print(f"fix-bootctrl-libbase: FATAL 在 {path} 找不到模块 {MODULE}")
        return 2
    start, end = span
    block = src[start:end]

    if has_libbase(block):
        print(f"fix-bootctrl-libbase: OK 已经是 {MODULE} static_libs += libbase")
        return 0

    st = re.search(r"static_libs:\s*\[", block)
    if not st:
        print(f"fix-bootctrl-libbase: FATAL {MODULE} 没有 static_libs 段，需人工看")
        return 2

    # 在 static_libs: [ 之后插入一行，缩进沿用段内首行
    insert_at = start + st.end()
    indent_m = re.search(r"\n(\s+)\"", block[st.end():])
    indent = indent_m.group(1) if indent_m else "        "
    new_block = block[:st.end()] + f'\n{indent}"libbase",' + block[st.end():]
    out = src[:start] + new_block + src[end:]
    open(path, "w", encoding="utf-8", newline="\n").write(out)

    # 回读校验：不看退出码，看文件内容
    check = open(path, encoding="utf-8").read()
    span2 = find_block(check, MODULE)
    ok = bool(span2) and has_libbase(check[span2[0]:span2[1]])
    st2 = re.search(r"static_libs:\s*\[(.*?)\]", check[span2[0]:span2[1]], re.S)
    libs = re.findall(r'"([^"]+)"', st2.group(1)) if st2 else []
    print(f"fix-bootctrl-libbase: +++ {MODULE} static_libs = {libs}")
    if not ok:
        print("fix-bootctrl-libbase: FATAL 写入后回读校验失败")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
