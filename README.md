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

## 参考

- OrangeFox 清单：<https://gitlab.com/OrangeFox/Manifest>（`fox_16.0`，`fox_12.1`/`fox_14.1` 已 404）
- 设备树：`mytiantian001/android_device_xiaomi_pearl_twrp@a16-OS3`