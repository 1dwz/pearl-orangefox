# pearl-orangefox

与 `pearl-twrp` 并行的第二条线：用 **OrangeFox `fox_16.0`（Android 16 基座）** 构建 pearl 的 recovery，
原因是 TWRP 上游最后实质提交停在 2024-05-10，而 OrangeFox 仍在按月更新（Manifest/`sync` 到 2026-12）。

## 与原 TWRP 线的差异

| 项 | pearl-twrp | pearl-orangefox |
|---|---|---|
| manifest | `minimal-manifest-twrp/...@twrp-12.1` | `OrangeFox/Manifest@fox_16.0` |
| vendorsetup.sh | 被替换成 stub（OrangeFox 版在 bash -e 下会炸） | **保留**（`FOX_*` 导出：tar/lz4/xz/zstd/busybox…） |
| 产品名 | `twrp_pearl` | `twrp_pearl`（`device.mk` 里 inherit 的 `vendor/twrp/config/common.mk` 在 OrangeFox 清单下就是 OrangeFox 构建系统） |
| 目标 | `vendorbootimage` | 同（`vendorsetup.sh` 里 `FOX_VENDOR_BOOT_RECOVERY=1`） |

## 共同保留的修复

`fixes/pearl-fix.sh` 会在构建前打补丁：

- `TW_BACKUP_EXCLUSIONS` 增加 `/data/misc/vold/user_keys`、`/data/misc/keystore`、`/data/system_de/0/spblob`
  —— 密钥组跨快照混用会让 CE 解不开（还原后"看不到 user 0"），
- 把 `arec`（静态引擎）与 `pair-backup.sh` / `pair-restore.sh` / `crypt-diag.sh` 放进 recovery ramdisk，
- 断言 crypto flag 与 `twrp.flags` 的 `metadata backup=1` 都在。

## 云端构建（GitHub Actions）

触发：**Actions → `build-orangefox` → Run workflow**，默认参数即可
（`release_config` 留空 = 自动探测）。

### 各阶段实测耗时（`ubuntu-22.04` = 4C/16G）

| 阶段 | 耗时 | 说明 |
|---|---|---|
| 定向清盘 | 1.4–2.9 min | 直接 `rm` 掉镜像里的 android-sdk / dotnet / ghc / CodeQL，不用 slimhub（它要 4.2–6.4 min） |
| 装依赖 | 0.2–0.5 min | 只装 `dpkg -s` 查不到的包；`apt-get update` 有 90s timeout 兜底（实测会卡 12–27 min） |
| `repo init` + `sync` | 15–20 min | `--depth=1 -j8`；受网络限制，波动最大的一段 |
| `lunch` | 0.6 min | `lunch twrp_pearl <release> userdebug` |
| soong 自举 | ~1.3 min | 编译 Go 版 `soong_ui` / `soong_build`（130 个包） |
| soong_build 分析 | 20–35 min | AOSP16 全量树的模块图，**内存怪兽**，见下 |
| kati（产品配置/legacy Make） | ~8 min | 145 步 |
| ninja 编译 + 打包 | 视增量而定 | `-j$(nproc)` |

### 两个踩过的坑

**1）release config 不是 `trunk_staging`**

`fox_16.0` 清单钉在 AOSP `android-16.0.0_r1`，那一版的 `build/release/release_configs/`
里**没有** `trunk_staging`（它只在 AOSP main 上），只有 `ap2a/ap3a/ap4a/bp1a/bp2a`
和别名 `aosp_current`；`root/eng/user/userdebug` 只是 BUILD_VARIANT 容器
（`disallow_lunch_use: true`，不能用来 lunch）。硬写 `trunk_staging` 会得到：

```
panic: Missing config trunk_staging. Trace=[trunk_staging]
```

所以 workflow 里有一个 **Detect release configs** 步骤：扫 `release_configs/*.textproto`
+ alias，过滤掉 `disallow_lunch_use`，按 `bp2a > aosp_current > ap4a > …` 的优先级选，
写进 `$GITHUB_ENV`；`workflow_dispatch` 的 `release_config` 可以覆盖。

**2）`soong_build` 会把 16G 内存 + 12G swap 吃光**

实测（run #49608648755 的 partial log）：

```
17:42:43 mem 14.6G/16G swap 1.6G
17:45:13 mem 14.6G/16G swap 10.4G
17:46:43 mem 14.7G/16G swap 12.2G/12.3G   ← swap 打满
17:47:08 exit 143 + "The runner has received a shutdown signal"   ← runner 被 OOM 杀
```

对策：`swap-size-gb: 24`（16G RAM + 24G swap = 40G 上限）+ `trim.xml` 砍掉无用的测试
项目。`GOMEMLIMIT=10GiB` 实测无效（live heap 本身就 >10G，软上限只能徒增 GC）。

### `trim.xml`：能删什么、不能删什么

`.repo/local_manifests/trim.xml` 用 `remove-project` 砍掉 recovery 用不到的项目。
**每条都是 CI 实证过的**：

| 项目 | 结论 | 证据 |
|---|---|---|
| `cts` | 可删 | 不在 `build/make/core/main.mk` 的 suite 摊平列表里 |
| `tools/tradefederation/*`、`tools/loganalysis`、`tools/netsim`、`test/dittosuite` 等 | 可删 | 纯叶子，无 Android.bp 反向依赖 |
| `test/app_compat/csuite` | **不可删** | 它定义模块类型 `csuite_test`，`frameworks/base`、`art` 都在用 → `unrecognized module type "csuite_test"`（run #49615061147） |
| `test/vts` | **不可删** | 它定义 `COMPATIBILITY_TESTCASES_OUT_vts/_tvts`；删了以后 `main.mk:709` 摊平 host 共享库时 target 会退化成 `"/lib/libbase.so"` → `writing to readonly directory`（run #49624228833） |

## 产物校验（刷机前必做）

```bash
python scripts/verify-vendor-boot.py out/target/product/pearl/vendor_boot.img \
       --stock /path/to/stock_vendor_boot.img
```

它会检查：VNDRBOOT header v4 / page 4096 / dtb 大小与偏移 / cmdline，
体积是否 ≤ 64MiB，解压 vendor ramdisk（gzip / lz4 legacy / lz4 frame / xz / zstd）
并读 cpio，断言 ramdisk 里有 `init`、`init.recovery.mt6895.rc`、`system/etc/twrp.flags`、
`system/etc/recovery.fstab`、`system/bin/arec`、`first_stage_ramdisk/fstab.mt6895`。

CI 里也跑同一条命令（**Verify image structure (gate)**），没产物/结构不对直接 fail。

## 刷机与真机测试

前提：BL 已解锁（本机 `ADB` 走 USB；WiFi 调试是 `192.168.1.3:7788`）。

```bash
# 0) 备份当前 vendor_boot（有 root 就能直接 dd，别只信 fastboot）
adb shell "su -c 'dd if=/dev/block/by-name/vendor_boot_a of=/sdcard/vb_a_backup.img bs=1M'"
adb pull /sdcard/vb_a_backup.img

# 1) 刷入
adb reboot bootloader
fastboot flash vendor_boot out/target/product/pearl/vendor_boot.img
fastboot reboot recovery

# 2) 验证
adb devices                      # recovery 里的 adbd
adb shell getprop ro.twrp.vendor_boot
adb exec-out screencap -p > of.png
adb shell "ls /sdcard"           # /data 解密成功才有内容

# 3) 回滚
fastboot flash vendor_boot vb_a_backup.img
```


## 参考

- OrangeFox 清单：<https://gitlab.com/OrangeFox/Manifest>（`fox_16.0`，`fox_12.1`/`fox_14.1` 已 404）
- 设备树：`mytiantian001/android_device_xiaomi_pearl_twrp@a16-OS3`
