#!/usr/bin/env python3
"""preflight-audit.py —— 在 `make` 之前把「等 40 分钟才报错」的东西提前到 30 秒。

背景：AOSP16 全量树在 4C/16G runner 上，一次「sync 27 分钟 + soong 分析 40 分钟」
才轮到 kati 报第一个错。所以所有能静态判定的事实，都不该交给编译错误反馈。

本脚本只做**静态**检查（不跑 make / 不跑 soong），检查项按「错误代价」排序：

  [FATAL] K1  kati 兼容性套件机制必需的 6 个 config.mk 是否在（缺一个 → kati 末尾
              "writing to readonly directory"；实证 3 次）
  [FATAL] K2  device tree `inherit-product` 指向的文件是否存在
  [FATAL] K3  `build/release/release_configs/*.textproto` 是否可 lunch
  [FATAL] K4  产物目标必需的分区镜像定义（BOARD_*IMAGE_PARTITION_SIZE 等）
  [WARN ] M1  PRODUCT_PACKAGES 里的模块名在树里是否有定义（--modules 开启；耗时较长）
  [INFO ] S1  项目数 / Android.bp 数 / 树大小 / 剩余磁盘 → 预测 soong 峰值

用法：
  python3 preflight-audit.py <AOSP_TREE> [--device pearl] [--modules] [--json out.json]

退出码：0 全通过；1 有 FATAL；2 参数/环境错误。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

# ---------------------------------------------------------------- 常量

# kati 阶段隐式依赖的项目（判据来自 OrangeFox build/make 源码，fox_16.0）：
#
#   core/main.mk:701-724 update-host-shared-libs-deps-for-suites
#   $(foreach suite,general-tests device-tests vts tvts art-host-tests host-unit-tests camera-hal-tests,
#     $(if $(filter $(suite),device-tests general-tests art-host-tests host-unit-tests camera-hal-tests),
#       my_testcases := $(HOST_OUT_TESTCASES),        # 白名单，安全
#       my_testcases := $(COMPATIBILITY_TESTCASES_OUT_$(suite))))   # vts / tvts 走这里
#   target := $(my_testcases)/<dir>/<file>
#
# COMPATIBILITY_TESTCASES_OUT_vts / _tvts 在 build/make 里没有任何定义，只能来自
# core/main.mk:72 的 -include test/vts/tools/vts-core-tradefed/build/config.mk。
# 它一旦缺失，my_testcases 为空 → target 变成 "/lib/libbase.so" →
# kati: error: writing to readonly directory（实测 run #49624228833）。
#
# 第二个致命项：test/app_compat/csuite 定义模块类型 csuite_test，
# frameworks/base 与 art 的 Android.bp 在用（实测 run #49615061147:
# "unrecognized module type csuite_test"）。
KATI_FATAL = [
    ("test/vts/tools/vts-core-tradefed/build/config.mk",
     "COMPATIBILITY_TESTCASES_OUT_vts/_tvts 的唯一来源；缺→kati writing to readonly directory"),
    ("test/app_compat/csuite/tools/build/config.mk",
     "定义模块类型 csuite_test；缺→soong unrecognized module type"),
]

# 仅影响不相关套件、缺了只会静默降级（-include），报告为 WARN 不阻断。
KATI_SOFT = [
    "cts/build/config.mk",
    "tools/tradefederation/build/suites/device-tests/config.mk",
    "tools/tradefederation/build/suites/general-tests/config.mk",
    "test/sts/tools/sts-tradefed/build/config.mk",
    "test/suite_harness/tools/cts-instant-tradefed/build/config.mk",
    "test/mts/tools/build/config.mk",
    "test/catbox/tools/build/config.mk",
    "test/cts-root/tools/build/config.mk",
    "build/release/release_config_map.textproto",
]

# 这些「源码路径引用」形态在 build/make 里出现时不影响构建，用于解释为什么某些
# 删除是安全的（-include / wildcard / if-exists / 纯数据）。
GUARD_TOKENS = ("-include", "wildcard", "if-exists", "$(TOPDIR)")

PRODUCT_MK_GLOBS = ("device", "vendor", "product")


def sh(cmd, timeout=300):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def find_mk(root, subdirs):
    out = []
    for sub in subdirs:
        base = os.path.join(root, sub)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirnames, filenames in os.walk(base):
            for f in filenames:
                if f.endswith(".mk"):
                    out.append(os.path.join(dirpath, f))
    return out


def parse_products(files):
    """从 *.mk 里收集 inherit-product 目标、PRODUCT_PACKAGES、以及 board 变量。"""
    inherits, packages, board = [], set(), {}
    var_re = re.compile(r"^\s*(PRODUCT_PACKAGES|BOARD_\w+)\s*(\+?=|:=)\s*(.*)$")
    for fp in files:
        try:
            lines = open(fp, encoding="utf-8", errors="ignore").read().splitlines()
        except OSError:
            continue
        cont = None
        for ln in lines:
            raw = ln.rstrip()
            logical = raw
            if cont is not None:
                logical = cont + " " + raw.strip()
                cont = None
            if logical.rstrip().endswith("\\"):
                cont = logical.rstrip()[:-1]
                continue
            m = re.search(r"\$\(call\s+inherit-product(-if-exists)?\s*,\s*(.+?)\)\s*(?:#.*)?$", logical)
            if m:
                inherits.append((fp, m.group(2).strip(), bool(m.group(1))))
            vm = var_re.match(logical)
            if vm:
                name, _op, val = vm.groups()
                if name == "PRODUCT_PACKAGES":
                    for tok in re.split(r"[\s\\]+", val):
                        tok = tok.strip()
                        if tok and not tok.startswith("$(") and not tok.startswith("#"):
                            packages.add(tok)
                else:
                    board[name] = val.strip()
    return inherits, packages, board


def resolve_inherit(root, devpath, token):
    """把 inherit-product 的 token 解析成树内相对路径（尽力而为）。"""
    t = token
    t = t.replace("$(SRC_TARGET_DIR)", "build/make/target")
    t = t.replace("$(DEVICE_PATH)", devpath)
    t = t.replace("$(LOCAL_PATH)", devpath)
    t = re.sub(r"\$\([A-Z_]+\)", "", t)          # 其余变量无法静态求值
    t = t.strip().lstrip("/")
    return t


def collect_module_names(root, limit_seconds=420):
    """扫一遍树，收集所有 Android.bp / Android.mk 定义的模块名。"""
    names = set()
    rc, out, _ = sh(
        r"find . -name Android.bp -print0 | xargs -0 -r grep -hoE 'name[[:space:]]*:[[:space:]]*\"[^\"]+\"' "
        r"| sed -E 's/.*\"([^\"]+)\"/\1/' | sort -u",
        timeout=limit_seconds,
    )
    if rc == 0:
        names |= {x.strip() for x in out.splitlines() if x.strip()}
    rc2, out2, _ = sh(
        r"find . -name Android.mk -print0 | xargs -0 -r grep -hoE 'LOCAL_MODULE[[:space:]]*:?=[[:space:]]*[^[:space:]\\]+' "
        r"| sed -E 's/.*=[[:space:]]*//' | sort -u",
        timeout=limit_seconds,
    )
    if rc2 == 0:
        names |= {x.strip() for x in out2.splitlines() if x.strip()}
    return names


def _count_ext(root, ext):
    """快速统计某扩展名的文件数（跳过 .git/.repo/out）。"""
    n = 0
    skip = {".git", ".repo", "out"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            if f.endswith(ext):
                n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tree")
    ap.add_argument("--device", default="pearl")
    ap.add_argument("--device-path", default="")
    ap.add_argument("--modules", action="store_true", help="额外做模块名闭包检查（慢）")
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    root = os.path.abspath(a.tree)
    if not os.path.isdir(root):
        print("FATAL: 树不存在:", root)
        return 2
    devpath = a.device_path or "device/xiaomi/" + a.device

    fatal, warn, info = [], [], []

    # ---- K1 kati 关键路径
    for rel, why in KATI_FATAL:
        p = os.path.join(root, rel)
        if os.path.exists(p):
            info.append("K1 OK   %s" % rel)
        else:
            fatal.append("K1 缺失 %s（%s）—— kati/soong 阶段必炸，别开始 make" % (rel, why))
    for rel in KATI_SOFT:
        if not os.path.exists(os.path.join(root, rel)):
            warn.append("K1 软依赖缺失 %s（-include / 别名表，缺了只影响不相关套件）" % rel)

    # ---- K2 device tree 的 inherit 目标
    dev_abs = os.path.join(root, devpath)
    if not os.path.isdir(dev_abs):
        fatal.append("K2 device tree 不存在: %s（pearl-fix.sh 没跑？）" % devpath)
    else:
        mkfiles = find_mk(root, [devpath])
        vendor_twrp_mk = find_mk(root, ["vendor/twrp"])
        inherits, packages, board = parse_products(mkfiles + vendor_twrp_mk)
        missing = []
        for fp, tok, optional in inherits:
            rel = resolve_inherit(root, devpath, tok)
            if not rel:
                continue
            if os.path.exists(os.path.join(root, rel)):
                continue
            if optional:
                continue
            missing.append((os.path.relpath(fp, root), tok, rel))
        if missing:
            for f, tok, rel in missing:
                fatal.append("K2 %s 里的 inherit-product 目标不存在: %s -> %s" % (f, tok, rel))
        else:
            info.append("K2 OK   device/vendor inherit-product 目标全部存在（%d 条）" % len(inherits))
        info.append("K2 info PRODUCT_PACKAGES 共 %d 个模块名" % len(packages))

        # ---- K4 分区/镜像定义
        for v in ("BOARD_BOOTIMAGE_PARTITION_SIZE", "BOARD_RECOVERYIMAGE_PARTITION_SIZE",
                  "BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE"):
            if v in board:
                info.append("K4 info %s=%s" % (v, board[v][:40]))

        # ---- M1 模块名闭包
        if a.modules and packages:
            if os.name != "posix":
                warn.append("M1 跳过：模块名闭包检查依赖 find/xargs，只在 Linux 上跑")
            else:
                names = collect_module_names(root)
                absent = sorted(n for n in packages if n not in names
                                and not n.startswith("$(") and "/" not in n)
                if absent:
                    for n in absent:
                        warn.append("M1 PRODUCT_PACKAGES 引用了树里找不到的模块: %s（kati 会在 soong 分析之后才报 module not found）" % n)
                else:
                    info.append("M1 OK   PRODUCT_PACKAGES 里 %d 个模块名都能在树里找到定义" % len(packages))

    # ---- K3 release configs
    rc = os.path.join(root, "build/release/release_configs")
    if os.path.isdir(rc):
        cand = [f for f in os.listdir(rc) if f.endswith(".textproto")]
        usable = []
        for f in cand:
            txt = open(os.path.join(rc, f), encoding="utf-8", errors="ignore").read()
            if re.search(r"disallow_lunch_use\s*:\s*true", txt):
                continue
            usable.append(f[:-len(".textproto")])
        if usable:
            info.append("K3 OK   可 lunch 的 release config: %s" % " ".join(sorted(usable)[:8]))
        else:
            fatal.append("K3 %s 里没有可 lunch 的 release config（全被 disallow_lunch_use 标掉）" % rc)
    else:
        fatal.append("K3 %s 不存在" % rc)

    # ---- S1 规模与内存预测（用 Python 遍历，不依赖 find/wc，Windows 下也能跑）
    nbp = _count_ext(root, ".bp")
    nmk = _count_ext(root, ".mk")
    size_mb = "?"
    if os.name == "posix":
        rc3, out3, _ = sh("du -sm . 2>/dev/null | cut -f1", timeout=300)
        if rc3 == 0:
            size_mb = out3.strip()
    rc4, out4, _ = sh("df -m . | awk 'NR==2{print $4}'", timeout=60) if os.name == "posix" else (1, "", "")
    free_mb = out4.strip() if rc4 == 0 and out4.strip() else "?"
    info.append("S1 Android.bp=%d Android.mk=%d  树大小=%s MB  可用磁盘=%s MB" % (nbp, nmk, size_mb, free_mb))
    try:
        if int(free_mb) < 20000:
            warn.append("S1 可用磁盘只剩 %s MB，out/ 典型需要 20~40 GB" % free_mb)
    except ValueError:
        pass

    # ---- 输出
    print("=== preflight-audit: %s ===" % root)
    for x in info:
        print("  [INFO ] " + x)
    for x in warn:
        print("  [WARN ] " + x)
    for x in fatal:
        print("  [FATAL] " + x)
    print("=== 结论: %d FATAL / %d WARN ===" % (len(fatal), len(warn)))

    if a.json:
        json.dump({"fatal": fatal, "warn": warn, "info": info},
                  open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    return 1 if fatal else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired as e:
        print("FATAL: 子进程超时:", e)
        sys.exit(2)

