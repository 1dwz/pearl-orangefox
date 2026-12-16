#!/bin/bash
# pearl-fix.sh —— 在 cloud build 的 device tree 上打"备份/还原正确性"补丁#
# 修什么（每条都是实机踩过或用 crypt-diag 取证过的）：
#   1. TW_BACKUP_EXCLUSIONS 排除"密钥组"：/data/misc/vold/user_keys、/data/misc/keystore、
#      /data/system_de/0/spblob。原因：这组文件跨快照混用 = CE 解不开 = 还原后看不到 user 0。
#      排除后，TWRP 还原 /data 时用"当前"凭据重新加密写入，自洽可解。
#   2. 内置 arec（静态引擎）+ pair-backup/pair-restore/crypt-diag 到 recovery ramdisk，
#      让成对快照与取证在设备上一条命令可跑。
#   3. 断言 crypto 相关 flag 与 metadata backup=1 都在（缺了就失败，不产出坏包）。
#
# 用法: pearl-fix.sh <device_path> [repo_root] [makefile_name] [release_config]
#   release_config: AOSP16 的 release config 名（bp2a/aosp_current/…），由 workflow 探测后传入
set -euo pipefail
export LC_ALL=C   # 字节级处理，避免 python/awk 按 GBK 解码 UTF-8 的 BoardConfig

TREE="${1:?需要 device tree 路径，例如 device/xiaomi/pearl}"
ROOT="${2:-$(pwd)}"
MKNAME="${3:-}"
RELEASE="${4:-}"
FIXES="$ROOT/fixes"

echo "=== pearl-fix: tree=$TREE fixes=$FIXES"

# ---------- 1) BoardConfig：排除密钥组 ----------
BC="$TREE/BoardConfig.mk"
[ -f "$BC" ] || { echo "FATAL: 找不到 $BC"; exit 1; }

EXCL='/data/fonts /data/misc/vold/user_keys /data/misc/keystore /data/system_de/0/spblob'
if grep -q '^TW_BACKUP_EXCLUSIONS' "$BC"; then
  echo "--- 现有 TW_BACKUP_EXCLUSIONS:"
  grep '^TW_BACKUP_EXCLUSIONS' "$BC"
  # 只补缺失项，避免重复
  CUR=$(grep '^TW_BACKUP_EXCLUSIONS' "$BC" | head -1 | sed 's/^TW_BACKUP_EXCLUSIONS[[:space:]]*:*=[[:space:]]*//')
  NEW="$CUR"
  for p in /data/misc/vold/user_keys /data/misc/keystore /data/system_de/0/spblob; do
    case " $NEW " in *" $p "*) ;; *) NEW="$NEW $p";; esac
  done
  if [ "$NEW" != "$CUR" ]; then
    awk -v new="$NEW" '/^TW_BACKUP_EXCLUSIONS/ && !done { print "TW_BACKUP_EXCLUSIONS := " new; done=1; next } { print }' "$BC" > "$BC.pearlfix" && mv "$BC.pearlfix" "$BC"
    echo "+++ 已扩展为: $(grep '^TW_BACKUP_EXCLUSIONS' "$BC")"
  else
    echo "=== 已包含全部密钥组，无需修改"
  fi
else
  printf '\n# 备份时排除密钥组：跨快照混用会导致 CE 解不开（pearl-fix）\nTW_BACKUP_EXCLUSIONS := %s\n' "$EXCL" >> "$BC"
  echo "+++ 新增: $(grep '^TW_BACKUP_EXCLUSIONS' "$BC" | tail -1)"
fi

# ---------- 2) 断言 crypto flag 存在 ----------
echo "--- crypto flag 断言"
need_crypto=0
for f in TW_INCLUDE_CRYPTO TW_INCLUDE_CRYPTO_FBE TW_INCLUDE_FBE_METADATA_DECRYPT BOARD_USES_METADATA_PARTITION; do
  if grep -qE "^${f}[[:space:]]*:*=" "$BC"; then
    echo "  OK  $f"
  else
    echo "  MISSING $f -> 追加"
    printf '%s := true\n' "$f" >> "$BC"
    need_crypto=1
  fi
done
echo "  (crypto patch applied=$need_crypto)"

# ---------- 3) 断言 twrp.flags ----------
TF="$TREE/recovery/root/system/etc/twrp.flags"
if [ -f "$TF" ]; then
  if grep -E '^/metadata' "$TF" | grep -q 'backup=1'; then
    echo "  OK  twrp.flags: /metadata 带 backup=1"
  else
    echo "  FATAL: twrp.flags 的 /metadata 缺 backup=1（metadata 与 data 不成对 → 还原后解不开）"
    exit 1
  fi
  if grep -E '^/data' "$TF" | grep -q 'keydirectory='; then
    echo "  OK  twrp.flags: /data 带 keydirectory"
  else
    echo "  WARN: twrp.flags 的 /data 没有 keydirectory，FBE 解密可能失败"
  fi
else
  echo "  WARN: 没有 $TF"
fi

# ---------- 4) 内置 arec + 脚本 ----------
BIN="$TREE/recovery/root/system/bin"
mkdir -p "$BIN"
for f in arec pair-backup.sh pair-restore.sh crypt-diag.sh; do
  [ -f "$FIXES/$f" ] || { echo "FATAL: 缺 fixes/$f"; exit 1; }
  cp -f "$FIXES/$f" "$BIN/$f"
  chmod 755 "$BIN/$f"
  echo "  + $BIN/$f  ($(stat -c %s "$BIN/$f") bytes, sha256=$(sha256sum "$BIN/$f" | cut -c1-16))"
done

# TWRP 的 /system/bin 在 ramdisk 里，PATH 已包含，因此直接 arec 可调用

# ---------- OrangeFox 线专用说明 ----------
if grep -q 'FOX_VENDOR_BOOT_RECOVERY' "$TREE/vendorsetup.sh" 2>/dev/null; then
  echo "--- 检测到 OrangeFox 版 vendorsetup.sh：本线**不替换**它（TWRP 线才替换）"
  echo "    FOX_* 导出（tar/lz4/xz/zstd/busybox 等）必须保留，否则 FOx 功能缺失"
fi
# ---------- 6) vendorsetup.sh 在 `bash -e` 下不能 exit 1 ----------
# envsetup.sh 会 source device/*/*/vendorsetup.sh；OrangeFox 版在参数不足时 exit 1，
# 而 CI 的 step shell 是 bash -e，一个 exit 1 就把整个构建步干掉（实测：[error] exit code 1）。
VS="$TREE/vendorsetup.sh"
if [ -f "$VS" ] && grep -q 'exit 1' "$VS"; then
  sed -i 's/^\([[:space:]]*\)exit 1/\1return 0/' "$VS"
  echo "--- sanitized $VS: exit 1 -> return 0"
  grep -n 'return 0' "$VS" | head -3
fi

# 参考机型的 vendorsetup.sh 一律禁用（不是我们的设备，且实测会失败）
for ref in device/xiaomi/mondrian device/xiaomi/sm84xx-common; do
  if [ -f "$ref/vendorsetup.sh" ]; then
    mv "$ref/vendorsetup.sh" "$ref/vendorsetup.sh.disabled"
    echo "--- disabled $ref/vendorsetup.sh (参考机型，构建不需要)"
  fi
done

# ---------- 7) AOSP 16 / OrangeFox 16.0: lunch 必须是 <product>-<release>-<variant> ----------
# 实测错误: "Invalid lunch combo: twrp_pearl-eng / Valid combos must be of the form
#            <product>-<release>-<variant>" -> lunch 失败 -> make 没有 TARGET_PRODUCT
#           -> panic: Missing config trunk_staging（这只是后果，不是原因）
#
# release 段必须是**真实存在**的 release config。android-16.0.0_r1 上没有 trunk_staging
# （那只是 AOSP main 的配置），硬写它只会得到 "panic: Missing config trunk_staging"。
# 所以这里用 workflow 探测出的 $RELEASE；拿不到就只注册两段式（lunch 会回落到 envsetup 默认 bp2a）。
AP="$TREE/AndroidProducts.mk"
if [ -f "$AP" ]; then
  if [ -z "${RELEASE}" ]; then
    echo "  WARN: 没有传入 release config，跳过 COMMON_LUNCH_CHOICES 三段式注册"
  elif grep -q 'COMMON_LUNCH_CHOICES' "$AP" && grep -q -- "-${RELEASE}-" "$AP"; then
    echo "  OK  AndroidProducts.mk 已有 ${MKNAME}-${RELEASE}-* 的 lunch 条目"
  elif grep -q 'COMMON_LUNCH_CHOICES' "$AP"; then
    printf '\n# pearl-fix: AOSP16 release-config 三段式 lunch（release=%s）\nCOMMON_LUNCH_CHOICES += \\\n    %s-%s-userdebug \\\n    %s-%s-eng \\\n    %s-%s-user\n' \
      "$RELEASE" "$MKNAME" "$RELEASE" "$MKNAME" "$RELEASE" "$MKNAME" "$RELEASE" >> "$AP"
    echo "+++ AndroidProducts.mk 追加 COMMON_LUNCH_CHOICES（$MKNAME-$RELEASE-*）"
  fi
fi
# ---------- 8) AOSP 16: bootctrl HAL 缺 libbase（run #20 实测链接失败，96% 处炸）----------
# ninja 到 29961/30890 时链接 //device/xiaomi/pearl/bootctrl:android.hardware.boot@1.2-mtkimpl 报：
#   ld.lld: error: undefined symbol: _ZN7android4base14GetIntPropertyIiEE...  (以及 StringPrintf/
#   Join/Basename/WriteFully/ReadFully/HexString)
# 原因：该模块 static_libs 只有 ["libboot_control","libfstab"]，而这两个静态库引用的 libbase
#       在 Android 16 下不再传递到最终链接。设备树里另两个模块（libinit_pearl、
#       mtk_plpath_utils）都已显式写了 libbase，只有 bootctrl 漏了。
# 为何静态链：该模块 recovery_available，被 recovery 的 bootctl 用；静态链让 .so 自包含，
#             不依赖 libbase.so 出现在 recovery ramdisk 上。
# 幂等 + 回读校验（不看退出码，看文件内容）在 python 里；失败就 exit，不产出坏的中间树。
python3 "$FIXES/fix-bootctrl-libbase.py" "$TREE" || { echo "FATAL: bootctrl libbase 补丁未落盘"; exit 1; }

echo "=== pearl-fix 完成"
