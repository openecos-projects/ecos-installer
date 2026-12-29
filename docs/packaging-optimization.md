# ECOS v1 组件打包与验收

以下命令在仓库根目录执行。使用 Linux x86-64、带 `tarfile.data_filter` 的 Python 3.11.4+、GNU binutils 的 `readelf` 和 Bash。基准另需 `bzip2`、`zstd`、`xz`，真实 ELF 单测需要 GCC。脚本仅使用 Python 标准库。输出目录须为输入树外的新路径。先在目标同一文件系统内构建，成功后整体改名，失败清理临时文件。大包试验要预留解包、压缩和校验副本的空间。

这些工具离线生成候选发布物。客户端安装、签名校验、写入受管树的完成标记和 Profile 激活均由 `ecosup` 负责。勿将构建目录直接当作受管对象池。Alpha 和每日 Nightly 应分别组装、验证和签名 Snapshot，历史版本按原摘要复用对象。各镜像应复制同一归档的精确字节。

## 统一摘要

三套构建脚本和门禁共用 `tools/pdk-tiering/ecos_archive.py`。归档直接从组件根开始，`strip_prefix` 为空。按相对路径 UTF-8 字典序写 tar，包含父目录，uid、gid、mtime 均为零。gzip 不记录文件名和时间。重建比对请固定 Python 和压缩库版本。

- `archive_sha256` 覆盖完整压缩字节。每 8,388,608 字节单独计算 `chunk_sha256s`，尾块按实际长度。
- `tree_sha256` 排除根本身、`.ecos-complete.json` 和 `.ecos-view.json`。每项输入为 `type\0relpath\0mode_octal\0size_or_target\0content_sha256_or_empty\n`。普通文件 F 使用十进制长度和内容摘要。目录 D 使用长度 0，链接 L 使用原始相对目标，两者内容摘要留空。运行时普通文件按可执行位归约为 0755 或 0644，目录 0755，链接 0777。只读 PDK 文件 0444、目录 0555。
- `view_sha256` 只对 `schema_version`、`kind`、`pdk_profile` 和有序 `layers` 组成的对象做 sorted-keys、compact UTF-8 JSON 摘要。运行时使用 `kind="runtime"`、`pdk_profile=null`，各层 `dest="."`。不要把归档字段混进视图摘要。

## Slim Yosys

`OSS_ARCHIVE` 指向锁定的 OSS CAD Suite tar 包，`OSS_SHA256` 来自可信锁文件。也可传解压目录并省略 `--sha256`。仅对已核验来源运行自检，因为自检会执行归档内程序。

```bash
out=$(mktemp -d)
python3 tools/slim-yosys/build_slim_yosys.py "$OSS_ARCHIVE" "$out/yosys" --sha256 "$OSS_SHA256"
python3 tools/slim-yosys/verify_slim_yosys.py "$out/yosys/slim-yosys.tar.gz"
python3 tools/slim-yosys/verify_slim_yosys.py "$out/yosys/slim-yosys.tar.gz" --rtl "$GCD_V" --top gcd
```

构建时解析 `bin/yosys` 与 `bin/yosys-abc` 的 launcher，保留真实 ELF、指定加载器和 `lib/yosys-abc` 相对链接。使用随包加载器时 Yosys 会在加载器旁寻找 ABC。已知上游 wrapper 的路径计算改用 `/bin/bash` 内建命令，保留原加载器调用。保留 `share/yosys/`（含 slang 插件、工艺映射和 Verilog 数据）、`lib/tcl8.6/`、版本与上游许可文件。

从上述程序、插件和 Tcl 扩展递归读取 `PT_INTERP`、`DT_NEEDED`、`RUNPATH/RPATH` 和链接链。按套件的 lib、lib64 和包内展开的 `$ORIGIN` 路径查找，缺库时失败，禁止从宿主机补库。`provenance.json` 记录版本、输入归档及 launcher 摘要、ELF 依赖图和输出身份。`sizes.json` 比较压缩字节和普通文件逻辑字节。

自检使用临时 HOME，清空外部 PATH 和 LD_LIBRARY_PATH，依次跑版本、ABC、Tcl、Verilog 综合、`read_slang`、ABC 映射、`check -assert` 和小电路的 `equiv_status -assert`。另加的 `--rtl` 接受独立单文件。多文件回归使用同版完整和精简 launcher，保持输入路径、顺序和参数一致，比较 `stat` 与 `write_verilog -noattr` 输出。

### 2026-12-16 本机实测

| OSS CAD Suite 输入 | 原归档 B | 精简归档 B | 原逻辑 B | 精简逻辑 B |
|---|---:|---:|---:|---:|
| 20260827 缓存归档 | 740,836,017 | 39,281,671 | 2,533,271,613 | 112,447,396 |
| 20261014 锁定目录 | 无原归档 | 40,713,220 | 2,564,082,571 | 115,257,059 |

缓存输入 SHA-256 为 `c3ffafe1549d5bf321b85e6ac30b3bc6af0af72093d5f45117380bcc0645a8e2`，压缩体积减少 94.70%。两版分别重复构建，`cmp` 均一致。两版 GCD 网表分别与同版完整套件逐字节一致。

20261014 另跑 `read_slang`、`hierarchy -check`、`synth -noabc`、`abc -g AND`、`check -assert`。AES 使用 `--ignore-timing`，PicoSoC 使用 `--single-unit`，ysyxSoC 使用 `--allow-use-before-declare --ignore-timing`。完整与精简包的网表均通过 `cmp`。

| 顶层 | 映射后单元数 | 网表 SHA-256 前 16 位 |
|---|---:|---|
| aes_cipher_top | 33,158 | 55992c915ecd844a |
| picosoc | 95,295 | 5ec355f7ebd567be |
| ysyxSoC_direct_clock | 231,677 | 2fdd2e95a1287b1c |

## ICS55 9T 派生包

`PDK` 指向解压后含 `IP/` 的根。可信检出目录 `PDK_SOURCE` 指向 `pdk/icsprout55-pdk`。两者相同时可省略 `--manifests`。示例固定上游 `185a5ed` 的两份文件清单，`OSS_BASE` 为对象源站根 URL。可重复指定 `--mirror ID BASE_URL`。许可证和通知引用应来自本次发布的审计材料。

```bash
python3 tools/pdk-tiering/build_9t_tiers.py "$PDK" "$out/tiers" \
  --manifests "$PDK_SOURCE" --release v2-2026.10.28 --jobs 4 \
  --release-files-sha256 77c49f7178ad3ec91a6be653c98147d8fc76a0885e4bcfbf29ebed8df02ddab3 \
  --release-ccs-lib-files-sha256 59403754a0ba63dbd516e59360d7310a4e22ac75bf3e2ab5ef0c3c3e30b58359 \
  --license Apache-2.0 --third-party-notices THIRD_PARTY_NOTICES \
  --mirror cn-oss "$OSS_BASE"
```

上游 `185a5ed` 保留 `ics55-v2` 和 `v2-2026.10.28`，16 个归档及 101 个文件的摘要不变。分拆后的四份清单缺一不可，清单自身的 SHA-256 均写入 `provenance.json`。

| 清单 | 条目数 | SHA-256 |
|---|---:|---|
| `sha256/release-assets.sha256` | 7 | `a313beefbd562cdc637da6d4bd0d6a0b62ad8907df86a58366e400e534494556` |
| `sha256/release-ccs-lib-archives.sha256` | 9 | `69b80db4c9cdfc4fa8427c680cf775cc4f73d0851e1762d177bab131fc5ffea2` |
| `sha256/release-files.sha256` | 53 | `77c49f7178ad3ec91a6be653c98147d8fc76a0885e4bcfbf29ebed8df02ddab3` |
| `sha256/release-ccs-lib-files.sha256` | 48 | `59403754a0ba63dbd516e59360d7310a4e22ac75bf3e2ab5ef0c3c3e30b58359` |

旧版根目录的 `release-assets.sha256` 和 `release-files.sha256` 各自包含全部条目。例如 `a90410c7` 仅指定 `--release-files-sha256 87b28880df6afaa92489dd8b75b62de6f91a3b97c2365f7e51aacccff31ec796`，省略 CCS 清单参数。工具拒绝混用两种布局、重复归档名或重复文件路径。

工具严格匹配 101 个文件路径、目录与 Vt，拒绝错角、缺项和越界路径。仅打包 53 个 NLDM/GDS 文件，边写 tar 边核对实际字节。上游 9 个 CCS 包按 HVT/LVT/SVT × ff/ss/tt 映射，48 个 CCS 文件的路径及预期摘要记录在 `provenance.json`，无须下载或重打 CCS。

| 组件 | 内容 | 本机 tar.bz2 字节 |
|---|---|---:|
| ics55-9t-gds | 三种 Vt 各 1 个，IO 组 2 个，共 5 个 GDS | 6,270,331 |
| ics55-9t-nldm-core | ss_v1p08_125c、tt_v1p2_25c、ff_v1p32_-40c × 3 | 103,643,699 |
| ics55-9t-nldm-sta | ss_v1p08_-40c、ff_v1p32_125c × 3 | 69,557,909 |
| ics55-9t-nldm-extra | 其余 11 组低电压与 85°C 角 × 3 | 382,048,901 |

实测四包解压后用上游清单复验，53/53 通过。Lite 在 `icsprout55-base` 上叠加 GDS 和 core，默认 Standard 再加 sta，Full 再加 extra。CCS 可叠加在任一档上。四包合计 561,520,840 字节，不含 base 和 CCS。

将 `snapshot-fragment.json` 的 `components` 和 `compatibility` 按键合入契约 3.3 的 payload，采用片段的 `pdk_profiles`。发布方还需提供 base 和 `provenance.json` 中 `ccs` 所引用的 9 个上游组件，补齐实物元数据及镜像后签名。未传镜像时片段的 `mirrors` 为空。旧 Snapshot 的七包回退仍由客户端映射为 Full。

### 同一 tar 的压缩基准

```bash
for src in "$out"/tiers/*.tar.bz2; do
  python3 tools/pdk-tiering/benchmark_compression.py "$src" "$out/bench-$(basename "$src")" --mbps 100
done
```

也可输入单文件或目录。每组使用同一份 tar，解码写盘后核对 tar SHA-256。输出 `benchmark.md` 和 `benchmark.json`，记录字节、墙钟时间和进程 CPU 时间。下载秒数按带宽估算。要测 NFS 写入，可将输出目录选在 NFS。下表为本机临时盘单次压缩与解码写盘秒数，不含网络、解 tar 和强制刷盘。

| 格式 | HVT 字节 | HVT 压缩 / 解码 s | GDS 字节 | GDS 压缩 / 解码 s |
|---|---:|---:|---:|---:|
| bz2 -9 | 11,489,180 | 11.973 / 2.726 | 6,270,331 | 4.843 / 1.354 |
| zstd -3 | 15,926,690 | 0.409 / 0.199 | 5,226,435 | 0.202 / 0.100 |
| zstd -10 | 13,201,537 | 2.038 / 0.198 | 3,584,275 | 0.567 / 0.102 |
| zstd -19 | 9,767,144 | 38.219 / 0.229 | 1,769,526 | 10.277 / 0.114 |
| xz -6 | 10,038,028 | 24.366 / 0.749 | 1,360,524 | 9.897 / 0.202 |

HVT 为 `ss_v1p08_125c` 单个 NLDM 文件，GDS 为完整派生组。两个样本的最小格式不同，当前保留 bz2。全档切换前还需在目标存储和网络复测。

## PyInstaller onedir 分层

```bash
python3 tools/pyinstaller-layers/split_onedir.py "$OLD_ECC_DIR" "$out/old"
python3 tools/pyinstaller-layers/split_onedir.py "$ECC_DIR" "$out/layers" --previous "$out/old/view.json"
python3 tools/pyinstaller-layers/reassemble_onedir.py "$out/layers" "$out/ecc"
diff -qr --no-dereference "$ECC_DIR/" "$out/ecc/"
"$out/ecc/ecc" --version
```

仅有一版时可省去第一行和 `--previous`。输入为含启动器 `ecc` 和 `_internal/` 的目录。按路径分层，保留相对链接、空目录、文件字节和可执行性，冻结的 `worker.py` 与 `--ecc-worker` 调用方式保持不变。以下为本机 `b7cd5d94` 构建的实测结果。

| 层 | 典型内容 | 压缩字节 |
|---|---|---:|
| ecc-bootstrap | ecc 启动器 | 63,588,121 |
| ecc-python-runtime | Python、基础库及未另行分类的依赖 | 24,660,622 |
| ecc-scientific-runtime | Torch、NumPy、SciPy、llvmlite、PyArrow 等 | 354,450,635 |
| ecc-native-tools | ECC-Tools、DreamPlace、KLayout、thirdparty | 64,701,896 |
| ecc-application | chipcompiler、agent、文档和应用资源 | 1,519,213 |

科学计算层超过 450,000,000 字节时，先按子包单独归档，仍超限则按排序后的文件列表递归对半切分。不可再分的单文件或其他层超限会报错。工具按实际压缩字节判断。多层可共享父目录，普通文件只属于一层。

`view.json` 包含视图、各层身份和完整 onedir 的树摘要。重组先核对视图与组件集合，再核对每个归档、分块、层树，最后验证合并树。越界链接、路径冲突和校验失败均阻止发布。原型输出可直接比较的 onedir，不修改客户端受管存储。

从本地 `569f24c1` 构建升级到 `b7cd5d94` 时，科学计算层摘要相同，可复用 354,450,635 字节。其余四层需 154,469,852 字节，较全部五层少 69.65%。两次拆分清单一致，重组校验 16,225 项，目录比较无差异，启动器输出 `ecc 0.1.0a12`。此处仅测本地构建的分层效果，版本字符串不能证明正式发行包满足 9T 协议。

## 接入发布 CI

在发布清单合成后、签名与上传前执行。参数支持契约 3.3 的 payload 或包含该 payload 的信封。归档平铺在 `ARTIFACTS` 下，文件名取自组件的 `archive_name`。

```bash
python3 tools/ci-size-gate.py "$out/tiers/snapshot-fragment.json" --artifacts "$out/tiers"
python3 tools/ci-size-gate.py "$SNAPSHOT" --artifacts "$ARTIFACTS"
```

- `size` 必须为正整数，常规在线归档和镜像覆写的大小均须 ≤ **450,000,000 Bytes**。仅组件自身显式标记 `kind="offline_bundle"` 可以超限，仍需合规字段。
- 每个组件填写小写 64 位十六进制的 `archive_sha256`、`tree_sha256` 和明确的 `license`。在 v1 组件上增加 `third_party_notices`（也接受 `THIRD_PARTY_NOTICES`）引用与 HTTPS `source_url`。GPL 系列表达式含 LGPL、AGPL 时也要求 HTTPS `source_archive_url` 和 `source_archive_sha256`。发布方须结合实际打包内容和传递依赖填写，尤其注意 KLayout。
- 省略 `--artifacts` 时只审清单。传入后另核对本地压缩包的实际大小、完整 SHA-256、8 MiB 分块大小与摘要列表。退出码 0 表示通过，1 表示组件违规，2 表示输入或读取错误。
- 此门禁检查字段及归档字节。正式发布还须核实通知正文、源码可获取性、许可和 SBOM，验签并核对解压树，完成干净发行环境的真实安装、GCD RTL-to-GDS、Kepler LEC 与 QoR 回归。本地打包试验未覆盖这些发布级验收。

## 本地验证

```bash
python3 -m unittest discover -s tools/tests
python3 -m py_compile tools/ci-size-gate.py tools/{slim-yosys,pdk-tiering,pyinstaller-layers,tests}/*.py
```
