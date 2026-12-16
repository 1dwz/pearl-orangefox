#!/usr/bin/env python3
"""verify-vendor-boot.py —— 校验 pearl 的 vendor_boot.img（recovery）结构与内容。

为什么需要它：CI 只会告诉你 "make 成功"，但 vendor_boot 里到底有没有 recovery 的
init.recovery.mt6895.rc、twrp.flags、crypto HAL、内核模块，只有解开镜像才知道。
刷机前先在 PC 上过一遍，比把手机刷成黑砖再排查便宜得多。

检查项：
  1. header 是 VNDRBOOT v4，page size 4096，dtb 大小/偏移与坑位（0x07C88000）一致；
  2. cmdline 与分区大小（<= 64MiB，否则刷不进 vendor_boot 分区）；
  3. 解压 vendor ramdisk（gzip / lz4 legacy / lz4 frame / xz / zstd）并读 cpio newc；
  4. 断言关键条目存在：init、init.recovery.mt6895.rc、twrp.flags、recovery.fstab、
     system/bin/arec 等 pearl-fix 注入的东西；
  5. 打印体积统计，便于和 stock / 旧 TWRP 镜像对比。

用法:
  python verify-vendor-boot.py <vendor_boot.img> [--stock <stock_vendor_boot.img>] [--list]
"""

import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile

PAGE = 4096
STOCK_DTB_SIZE = 327372
STOCK_DTB_OFFSET = 0x47C80000
STOCK_CMDLINE = b"bootopt=64S3,32N2,64N2"
MAX_SIZE = 64 * 1024 * 1024

REQUIRED = [
    "init",
    "init.recovery.mt6895.rc",
    "system/etc/twrp.flags",
    "system/etc/recovery.fstab",
    "system/bin/arec",
    "first_stage_ramdisk/fstab.mt6895",
]


class Fail(Exception):
    pass


def parse_header(data):
    """vendor_boot v3/v4 的 header 是定长结构（cmdline 2048、name 16、header_size 2128）。"""
    if data[:8] != b"VNDRBOOT":
        raise Fail("不是 vendor_boot（magic=%r）" % data[:8])
    version, page_size, kernel_addr, ramdisk_addr, ramdisk_size = \
        struct.unpack("<5I", data[8:28])
    cmdline = data[28:28 + 2048].rstrip(b"\0")
    tags_addr = struct.unpack("<I", data[2076:2080])[0]
    name = data[2080:2096].rstrip(b"\0")
    header_size, dtb_size = struct.unpack("<II", data[2096:2104])
    dtb_addr = struct.unpack("<Q", data[2104:2112])[0]
    tbl_size, tbl_num, tbl_esz, bootconfig_size = \
        struct.unpack("<4I", data[2112:2128])
    return dict(version=version, page_size=page_size,
                kernel_addr=kernel_addr, ramdisk_addr=ramdisk_addr,
                ramdisk_size=ramdisk_size, cmdline=cmdline,
                tags_addr=tags_addr, name=name,
                header_size=header_size, dtb_size=dtb_size, dtb_addr=dtb_addr,
                tbl_size=tbl_size, tbl_num=tbl_num, tbl_esz=tbl_esz,
                bootconfig_size=bootconfig_size)


def decompress(blob):
    magics = (("gzip", b"\x1f\x8b"), ("lz4legacy", b"\x02\x21\x4c\x18"),
              ("lz4frame", b"\x04\x22\x4d\x18"), ("xz", b"\xfd7zXZ\x00"),
              ("zstd", b"\x28\xb5\x2f\xfd"))
    tag = "raw"
    for t, m in magics:
        if blob.startswith(m):
            tag = t
            break

    if tag == "gzip":
        import gzip
        return tag, gzip.decompress(blob)
    if tag == "xz":
        import lzma
        return tag, lzma.decompress(blob)
    if tag in ("lz4legacy", "lz4frame"):
        # python 的 lz4 模块不认 legacy 格式（02 21 4c 18），交给 lz4 命令行
        exe = shutil.which("lz4")
        if not exe:
            raise Fail("需要 lz4 命令行来解 %s ramdisk" % tag)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".lz4") as fi:
            fi.write(blob)
            src = fi.name
        dst = src + ".out"
        try:
            subprocess.run([exe, "-d", "-f", "-q", src, dst],
                           check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            return tag, open(dst, "rb").read()
        finally:
            for p in (src, dst):
                if os.path.exists(p):
                    os.unlink(p)
    if tag == "zstd":
        import zstandard
        return tag, zstandard.ZstdDecompressor().decompress(blob, max_output_size=1 << 30)
    return tag, blob


def read_cpio(raw):
    """解析 cpio newc；返回 [(name, size, mode)]。"""
    entries, i = [], 0
    while True:
        if raw[i:i + 6] not in (b"070701", b"070702"):
            if entries:
                break
            raise Fail("ramdisk 不是 cpio newc（在 %d 处看到 %r）" % (i, raw[i:i + 16]))

        def fld(k, n):
            return int(raw[i + k:i + k + n], 16)

        mode, filesize, namesize = fld(14, 8), fld(54, 8), fld(94, 8)
        name = raw[i + 110:i + 110 + namesize - 1].decode("utf-8", "replace")
        entries.append((name, filesize, mode))
        i = (i + 110 + namesize + 3) & ~3
        i = (i + filesize + 3) & ~3
        if name == "TRAILER!!!":
            break
    return entries


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--stock", help="stock vendor_boot.img 用来对比 dtb/cmdline")
    ap.add_argument("--list", action="store_true", help="打印全部 ramdisk 条目")
    a = ap.parse_args()

    data = open(a.image, "rb").read()
    print("=== %s (%d bytes)" % (a.image, len(data)))
    errs, warns = [], []

    print("体积: %d / %d bytes (余 %d)" % (len(data), MAX_SIZE, MAX_SIZE - len(data)))
    if len(data) > MAX_SIZE:
        errs.append("体积 %d > 64MiB，刷不进 vendor_boot 分区" % len(data))

    h = parse_header(data)
    print("header v%d page=%d ramdisk=%d dtb=%d dtb_addr=0x%08X"
          % (h["version"], h["page_size"], h["ramdisk_size"],
             h["dtb_size"], h["dtb_addr"]))
    print("cmdline: %r" % h["cmdline"])
    if h["version"] != 4:
        errs.append("header version=%d，pearl 需要 4" % h["version"])
    if h["page_size"] != PAGE:
        errs.append("page_size=%d != 4096" % h["page_size"])
    if h["dtb_size"] != STOCK_DTB_SIZE:
        errs.append("dtb_size=%d != stock %d" % (h["dtb_size"], STOCK_DTB_SIZE))
    if h["dtb_addr"] != STOCK_DTB_OFFSET:
        errs.append("dtb_addr=0x%X != stock 0x%X" % (h["dtb_addr"], STOCK_DTB_OFFSET))
    if STOCK_CMDLINE not in h["cmdline"]:
        warns.append("cmdline 里没有 %r（stock 是 '%s ...'）"
                     % (STOCK_CMDLINE, STOCK_CMDLINE.decode()))

    if a.stock:
        sh = parse_header(open(a.stock, "rb").read())
        print("--- stock: ramdisk=%d dtb=%d cmdline=%r"
              % (sh["ramdisk_size"], sh["dtb_size"], sh["cmdline"]))
        if sh["dtb_size"] != h["dtb_size"]:
            warns.append("dtb 大小与 stock 不同：%d vs %d"
                         % (h["dtb_size"], sh["dtb_size"]))

    # vendor ramdisk 紧跟在 header 之后，page 对齐
    page = h["page_size"]
    off = (h["header_size"] + page - 1) // page * page
    blob = data[off:off + h["ramdisk_size"]]
    tag, raw = decompress(blob)
    print("ramdisk: %d bytes (%s) -> %d bytes 解压" % (len(blob), tag, len(raw)))
    entries = read_cpio(raw)
    print("cpio 条目: %d" % len(entries))

    sizes = {n: s for n, s, _ in entries}
    for req in REQUIRED:
        if req in sizes:
            print("  OK   %-40s %d bytes" % (req, sizes[req]))
        else:
            errs.append("缺 %s" % req)

    # 关键能力（缺了可能还能开机，但功能不全 → 只告警）
    for opt, why in (("system/bin/lptools", "lptools（动态分区）"),
                     ("system/bin/busybox", "busybox"),
                     ("system/etc/init/hw/init.rc", "init.rc"),
                     ("lib/modules/mtk-mmc.ko", "UFS/EMMC 驱动模块")):
        if opt not in sizes:
            warns.append("缺 %s（%s）" % (opt, why))

    if a.list:
        for n, s, _ in entries:
            print("   %9d %s" % (s, n))

    print("--- 结论")
    for w in warns:
        print("WARN %s" % w)
    for e in errs:
        print("FAIL %s" % e)
    if errs:
        print("镜像不可用")
        return 1
    print("结构检查通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fail as e:
        print("FAIL %s" % e)
        sys.exit(1)
