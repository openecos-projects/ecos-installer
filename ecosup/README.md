# ecosup v1

Linux x86_64 的 ECC CLI 与 ECOS Studio 共用一个安装内核。当前处于 Alpha 测试期，默认通道为 `alpha`，`stable` 是兼容别名。每日 `nightly` 由独立密钥签发，所有组件无变化时跳过发版。ECC 运行仍需 glibc ≥ 2.34。

## 首次安装与升级

**ECC `v0.2.0-alpha.1` 是首个支持 ICS55 9T（`ics55-v2`）的 Alpha 版本，也是当前安装基线。** 旧版 `v0.1.0-alpha.12` 发布时尚未支持 `ics55-v2`，无法激活 9T 快照。源码默认构建仅含开发根公钥。

### 快速安装

签名 Alpha 快照和 `v0.2.0-alpha.1` 引导脚本发布后再使用快速安装。以下命令只下载一次脚本，确认 ECC 版本和 PDK 架构均匹配后才执行。

```sh
(
  set -eu
  installer=$(mktemp)
  trap 'rm -f "$installer"' EXIT
  curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh -o "$installer"
  grep -Fx 'ECC_VERSION="0.2.0-alpha.1"' "$installer" >/dev/null
  grep -Fx 'PDK_SCHEMA="ics55-v2"' "$installer" >/dev/null
  # Choose one:
  sh "$installer" --mirror cn
  # sh "$installer" --mirror global
  # sh "$installer" --mirror cn --with-agent
)
```

`latest/` 发布 `v0.2.0-alpha.1` 后，也可使用 `curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh -s -- --mirror cn`（可改用 `--mirror global`，两者均可加 `--with-agent`），但 POSIX `sh` 可能掩盖管道中 `curl` 的失败，因此先下载到临时文件更安全。

`ecc-installer.sh` 是轻量引导脚本。它下载 `v1/bootstrap/ecosup-linux-x86_64`，用同目录的 `.sha256` 文件校验 SHA-256。若已导出 `ECOSUP_SHA256`，则以该可信摘要为准。脚本将 `--mirror`、`--pdk-profile`、`--with-agent`、`--with-cpu-sim`、`--shared-pdk`、`--ecc-only`、`--ecos-home` 等参数转交给 `ecosup install`。`ecosup` 验签并安装快照后，脚本将 `ecosup` 和 `ecc` 包装器放入 `${XDG_BIN_HOME:-$HOME/.local/bin}`，启用相应工具时还会安装 `ecos-agent` 和 `ecc-fe` 包装器。请将该目录加入 `PATH`。

### 校验 ecosup 并固定快照

快速安装会先执行脚本，再校验二进制文件。如需在安装前严格核验 SHA-256、执行审计或禁止使用 `curl | sh`，请直接下载并校验 `ecosup-linux-x86_64`，再按下文用 `ecosup resolve` 和 `ecosup install --expected-snapshot "$digest"` 固定快照。[`ecosup-bootstrap`](https://github.com/openecos-projects/ecos-installer/releases/tag/ecosup-bootstrap) 是滚动更新的 GitHub Release，每次下载都要重新获取校验文件。

| 来源 | 二进制文件 | SHA-256 |
| --- | --- | --- |
| 中国大陆（Cloudflare R2/CDN） | [ecosup-linux-x86_64](https://release.openecos.com/v1/bootstrap/ecosup-linux-x86_64) | [.sha256](https://release.openecos.com/v1/bootstrap/ecosup-linux-x86_64.sha256) |
| 海外（GitHub Pages） | [ecosup-linux-x86_64](https://openecos-projects.github.io/ecos-installer/v1/bootstrap/ecosup-linux-x86_64) | [.sha256](https://openecos-projects.github.io/ecos-installer/v1/bootstrap/ecosup-linux-x86_64.sha256) |
| GitHub Release | [ecosup-linux-x86_64](https://github.com/openecos-projects/ecos-installer/releases/download/ecosup-bootstrap/ecosup-linux-x86_64) | [.sha256](https://github.com/openecos-projects/ecos-installer/releases/download/ecosup-bootstrap/ecosup-linux-x86_64.sha256) |

在空目录中执行，按需将 `base` 设为 `$cn`、`$global` 或 `$github`。建议取消 `sha256sum` 前两行的注释，通过两个独立来源交叉核对校验文件，例如 OSS 和 GitHub Release 或 Pages。从 GitHub 下载时请设 `other=$cn`。若结果不一致，请停止安装。

```sh
export PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$PATH"
(
  set -eu
  cn=https://release.openecos.com/v1/bootstrap
  global=https://openecos-projects.github.io/ecos-installer/v1/bootstrap
  github=https://github.com/openecos-projects/ecos-installer/releases/download/ecosup-bootstrap
  base=$cn
  other=$github
  curl -fsSLO "$base/ecosup-linux-x86_64"
  curl -fsSLO "$base/ecosup-linux-x86_64.sha256"
  grep -Eq '^[0-9a-f]{64}  ecosup-linux-x86_64$' ecosup-linux-x86_64.sha256
  # curl -fsSL "$other/ecosup-linux-x86_64.sha256" -o second.sha256
  # cmp ecosup-linux-x86_64.sha256 second.sha256
  sha256sum -c ecosup-linux-x86_64.sha256
  install -Dm755 ecosup-linux-x86_64 "${XDG_BIN_HOME:-$HOME/.local/bin}/ecosup"
)
```

校验通过后，用 `jq` 检查 standard 档和磁盘空间，并固定本次解析到的快照摘要。私有镜像或 Nightly 的 `--mirror`、`--channel` 等选项需同时传给 `resolve` 和 `install`。

```sh
(
  set -eu
  plan=$(ecosup --json resolve --profile cli --with-toolchain --pdk-profile standard)
  digest=$(printf '%s\n' "$plan" | jq -er '
    select(.event == "plan" and .pdk_profile == "ics55-9t-standard" and .disk_ok)
    | .snapshot_digest')
  ecosup install --expected-snapshot "$digest" --profile cli --with-toolchain --pdk-profile standard
  ecosup exec --profile cli -- ecc version --json
  ecosup exec --profile cli -- ecc pdk verify --profile standard --json
  ecosup doctor --verify-integrity
)
```

首装默认选择 ECC、Yosys、ECC PlaceOpt、Kepler Formal 和 ICS55 9T standard。计划列出目标目录、组件动作、下载与复用字节、数据盘峰值估计、缓存可用空间及 `disk_ok`。完整 full 冷装至少预留 15 GiB，standard 至少 6 GiB。缺少解压大小时按归档体积估算，强制复制另计视图开销。磁盘预检失败会阻止写入组件。

`--ecc-only` 可最小安装。升级延续原有选择，显式传入 `--with-toolchain` 可恢复完整后端。仅支持主线 ICS55 9T PDK（`ics55-v2`）。

CLI 默认的 `backend_default` 不含 Agent 和前端。以下选项适用于 `resolve`、`fetch` 和 `install`，可以组合使用，均与 `--ecc-only` 互斥。

- `ecosup install --with-agent` 选择 `studio_agent`，增装 ECOS Agent、ECC FE、Slang 和 Verilator，约 46 MiB。激活前会运行 `ecos-agent probe --json`，确认前后端均可用。失败时保留当前配置。
- `--with-cpu-sim` 另外安装 `frontend_cpu_sim`，含 RISC-V 工具链、CPU RTL、SoC、差分测试参考和示例，约 537 MiB。

`ecc_web` 部署使用 `nix build .#runner-manifest` 生成的独立 v1 清单，两个选项均不影响它。

直接运行 `ecosup install` 激活 CLI 环境。调用时使用 `ecosup exec --profile cli -- ecc <参数>`，避免命中 PATH 中残留的旧版 ECC。也可在当前 shell 定义简写。

```sh
ecc() { ecosup exec --profile cli -- ecc "$@"; }
```

如果使用自定义存储，请在后续终端也导出相同的 `ECOS_HOME`。引导脚本的发布流程参见[发布手册](../docs/release-and-nightly.md)。

## 分区下载与离线使用

- `--mirror auto` 根据语言环境选择首选区，按签名路由、最近成功记录和失败退避选源。无需 Cloudflare 账号。
- `--mirror cn` 通过 Cloudflare R2/CDN 获取索引，优先 CNB，备用 R2/CDN。逐跳检查重定向，禁止访问 GitHub。
- `--mirror global` 通过 GitHub Pages 静态索引、GitHub Releases 数据源与 R2/CDN 备源下载，禁用 CNB。所有模式均禁用 GitHub API。
- `--mirror https://mirror.example.org/ecos` 将控制面与数据面限定在指定站点，按 `v1/objects/sha256/<digest>/<name>` 获取对象。独立签名的 `v1/mirrors.json` 支持新增镜像、权重、启停和区域优先级。
- `--offline` 禁止联网。断开网络前用 `fetch` 预取相同选择。跨主机传输时保留签名元数据、Snapshot、对象和本机可信版本下限。新安装仍需未过期的签名通道，已安装环境的 `exec` 无需通道或远端服务。

```sh
ecosup fetch --channel nightly --pdk-profile standard --mirror global
ecosup install --nightly --pdk-profile standard --offline
ecosup exec --offline --profile cli -- ecc pdk verify --profile standard
```

下载保留 `.part` 与 `.part.json`。重试会复核已写入的 8 MiB 块，只在同摘要、总长度、identity 编码和精确 Content-Range 下续传。200 从头写入，416 校验完整本地文件或重下。429 根据 Retry-After 冷却，403、404 和暂时性错误切源，5xx 与断流先有界退避。错误 HTML 和摘要不符的响应会被隔离。每个归档最终均核对整包 SHA-256。旧镜像的差异字节单独按其签名覆盖字段处理。

## 9T PDK 与共享目录

| 选择 | 组件与场景 |
| --- | --- |
| `lite` | base、GDS、9 个 NLDM 文件，覆盖 MAX、TYP、MIN |
| `standard` | 默认含 WCL、ML，共 5 组 PVT 角、15 个 NLDM 文件，覆盖 13 个默认 STA 场景 |
| `full` | 增补 33 个文件，共 16 组角、48 个 NLDM 文件 |
| `ccs` | 叠加于任一 NLDM 档，按需补装 CCS，可用 `--corner ss` 等筛选 |

```sh
ecosup install --pdk-profile lite
ecosup pdk add standard
ecosup pdk add extra
ecosup pdk add ccs --corner hvt
ecosup pdk status --profile cli
ecosup pdk import /srv/pdk/ics55
ecosup install --shared-pdk /nfs/eda/ics55
```

### 已有本地 PDK 免重复下载

若本机或团队共享目录已有完整的 `ics55-v2` PDK（包括已解压对应档位 `.lib`/`.gds` 发布包的 `git clone` 检出目录），无需重复下载受管 PDK 归档，也不必预留 6–15 GiB 受管 PDK 冷装磁盘空间：

```sh
# 方式 1：安装时直接只读绑定外部目录
ecosup install --shared-pdk /nfs/eda/ics55

# 方式 2：先登记导入，再直接安装（PDK 下载量 0 B，且不触发 6 GiB / 15 GiB 冷装保底空间限制）
ecosup pdk import /srv/pdk/ics55
ecosup install

# 方式 3：首次安装自动复用宿主机 ECC_PDK_ROOT（或 CHIPCOMPILER_ICS55_PDK_ROOT）
ECC_PDK_ROOT=/srv/pdk/ics55 ecosup install

# 强制忽略外部 PDK 复用，改用受管 PDK 下载（或从外部绑定切换到受管 PDK）
ecosup install --managed-pdk
ecosup install --pdk-profile standard --managed-pdk
```

非 `--ecc-only` 场景下的 PDK 解析优先级如下：

1. **显式 `--shared-pdk <dir>`**：只读绑定外部目录（`pdk_source: "flag"`），校验失败直接报错退出，不静默回退下载。
2. **显式 `--managed-pdk`**：强制安装受管 PDK（`pdk_source: "managed"`，与 `--shared-pdk`、`--ecc-only` 互斥）。
3. **当前产品已有活动绑定**：升级时未传 `--pdk-profile` 会继续沿用既有外部 PDK（`pdk_source: "active"`）；若已绑定外部 PDK 时传入 `--pdk-profile` 但未加 `--managed-pdk`，会拦截提示以防误触发大体积下载。
4. **首次安装（未传 `--pdk-profile` / `--managed-pdk`）自动复用**：先按时间优先复用 `state/installations/registry.json` 中最近有效的 `pdk import` 记录或同一 `ECOS_HOME` 下另一产品（`cli`/`studio`）活动中的外部 PDK（`pdk_source: "registry"`），再依次检查环境变量 `ECC_PDK_ROOT` → `CHIPCOMPILER_ICS55_PDK_ROOT`（`pdk_source: "env"`；设置 `ECOSUP_IGNORE_ENV_PDK=1` 可跳过环境变量发现）。若环境变量路径无效或为旧版 PDK，会输出警告并安全回退到受管 `standard`。
5. **默认兜底**：安装受管 `ics55-9t-standard`（`pdk_source: "managed"`）。

`plan` 事件新增可选字段 `pdk_ownership`、`pdk_root`、`pdk_source`（`flag|active|registry|env|managed|none`），可在下载前直接确认是否命中外部复用；使用外部 PDK 时磁盘预检仅按实际需下载/解压的工具链组件计算，不再强求 6 GiB / 15 GiB。外部目录校验会自动跳过顶层 `.git` 目录（或 worktree 指针文件），同时完整保持 `VERSION` 及全部 SHA-256 清单与软链安全校验。

`pdk add lite|standard|extra|full|ccs` 针对当前产品的已安装 Snapshot 补层，保留已装高档位。`extra` 补齐到 full。仅有上游三包 NLDM 和四包 GDS 的旧快照映射到 full。

受管视图、共享和导入目录均须含 `VERSION`（`ics55-v2`）。`ecosup` 按 `sha256/release-files.sha256` 逐一校验标准单元 NLDM 和 GDS 补包文件，含 CCS 文件时还需 `sha256/release-ccs-lib-files.sha256`。IO 时序库和器件模型随基础包提供。较早的 9T 快照可使用根目录的单一 `release-files.sha256`。混用两种布局或重复列出同一路径会导致校验失败。

外部递归检出的 PDK 可以包含可选子模块 `IP/PLL/ics55_ecos_pll/`。发布清单中列出的文件仍须通过校验。其他目录下未列入发布清单的 `.lib` 和 `.gds` 文件必须匹配 [ICS55 基础包的 IO 时序库和器件模型校验和](ics55-v2-base-libs.sha256)。

`import` 默认登记 `imported`，加 `--shared-readonly` 或安装时指定 `--shared-pdk` 使用 `shared-readonly`。已有活动环境时导入会在自检成功后绑定该目录。外部目录只读引用，不向其中复制、改权、建硬链或删除文件。在外部 PDK 上执行增补会新建受管视图。团队 NFS 采用单发布者，工具链和可写状态放在用户本地可执行分区。

## Studio、终端与回退

[ECOS Studio `v0.2.0-alpha.1`](https://github.com/openecos-projects/ecos-studio/releases/tag/v0.2.0-alpha.1) 在 GitHub 上标为 **预发布版（prerelease）**。请直接打开该版本页，勿用 `/releases/latest`，后者仍指向旧版 `v0.1.0-alpha.9`。Linux x86_64 用户可下载 `ECOS-Studio_0.2.0-alpha.1_x86_64.AppImage` 或 `ECOS-Studio_0.2.0-alpha.1_amd64.deb`。

Studio 内置 `ecosup`，默认与 CLI 共用 `~/.local/share/ecos`。自定义存储时，两端需使用相同的 XDG 目录或 `ECOS_HOME`。`cli` 和 `studio` 各自维护独立的活动指针，切换一端的版本不会改变另一端的选择。

```sh
ecosup install --profile studio --seed ecc-placeopt=/path/to/resources/binaries/ecc-placeopt
ecosup exec --profile studio -- ecc version --json
ecosup pdk add extra --profile studio
ecosup list --all
ecosup install --channel nightly --version v0.2.0-nightly.20261230
ecosup install --channel alpha
```

`v0.2.0-nightly.20261230` 和 `v0.2.0-nightly.20261230.2` 仅为示例。请从已验签的通道历史中选择实际存在的 `v<base>-nightly.<yyyymmdd>[.N]` 标签。旧参数 `--nightly-tag <tag>` 等同于 `--channel nightly --version <tag>`。指定历史标签会解析该日完整工具链，不必回退通道版本。自检检查 `ecc version --json` 的版本、commit、CLI 协议、工作区及 PDK schema，并按所选套件运行 `ecc pdk verify` 与工具探测。任一步失败均保留旧 active。需要临时回退时用 `ecosup exec --snapshot <digest> -- ecc ...` 调用已安装环境。

CLI 和 Studio 共享不可变对象、文件树与视图。任一端先安装，另一端均可复用。Studio 内嵌种子可为目录或对应归档，通过树校验后复制到持久存储。终端 `ecc`、`ecos-ecc` 分别绑定 `cli`、`studio`。作业启动后记录 lease，固定 Snapshot 和环境变量，运行中升级不会改变子进程绑定。完整后端导出 `CHIPCOMPILER_ECC_PLACEOPT_ROOT`、`CHIPCOMPILER_OSS_CAD_DIR`、`CHIPCOMPILER_KEPLER_FORMAL_ROOT`、`ECC_PDK_ROOT`、`CHIPCOMPILER_ICS55_PDK_ROOT`、`ECOS_SNAPSHOT_DIGEST` 和 `ECOS_PROFILE`。旧快照仍可使用 ECC Sizer，并导出 `CHIPCOMPILER_ECC_SIZER_ROOT`。完整后端至少需要其中一个引擎，同时安装时会分别检查。启动前会清除宿主机的 `ECC_PLACEOPT_BINARY` 和工具根目录变量，再按当前快照设置环境。持久路径禁止使用 `.mount_*`。

## 存储与修复

`--ecos-home` 优先于 `ECOS_HOME`。设置后使用该目录下的 `data/`、`state/`、`cache/`，否则分别使用 XDG 对应目录下的 `ecos/`。

| 根目录 | 默认值与内容 |
| --- | --- |
| DATA | `~/.local/share/ecos`，含 `objects/sha256/`、`trees/`、`views/pdk/`、`snapshots/` 和同分区 `.staging/` |
| STATE | `~/.local/state/ecos`，含 `installations/registry.json`、`profiles/`、历史 `bindings/`、`active/`、`locks/`、`leases/`、`trust/`、`mirrors-health.json` |
| CACHE | `~/.cache/ecos`，含 `downloads/` 和已验签的 `metadata/` |

归档摘要计算压缩原始字节，树摘要按 UTF-8 相对路径排序并编码类型、规范权限、大小或链接目标、内容 SHA-256。视图摘要只含 schema、kind、档位和有序层的 id、tree_sha256、dest。发布前写入 `.ecos-complete.json` 或 `.ecos-view.json`，通过原子 rename 提交。只读数据文件权限为 0444，目录为 0555。优先 FICLONE，受管只读补充包可降级为文件硬链，跨盘或不支持时复制。需要隔离可用 `--materialize=copy`。

`doctor --verify-integrity` 检查所有历史绑定的树与视图，报告 noexec、空格与非 ASCII 路径。`doctor --repair` 用已验证归档或重新下载的对象重建，隔离损坏目录并重建关联视图。禁止对视图递归 chmod 或原地解压。默认不自动清理历史对象。先用 `ecosup gc --dry-run --json` 预览，执行 `ecosup gc` 可清理无引用的树、视图、归档和超过一小时的下载残片。活动绑定、运行中及最近一小时的租约、每个产品最近的两个绑定均受保护，可用 `--keep-recent N` 调整历史保留数量。清理后，旧版本及仅预取的归档可能需要重新下载。旧 `~/.config/ecc/ecc-receipt.json`、`~/.local/share/ecc`、`~/.local/share/ecos-studio` 只读发现，不自动迁移。

## 验签、构建与 Electron 协议

签名输入为规范紧凑 UTF-8 payload，v1 数值为整数。Snapshot 文件名为该 payload 的 SHA-256。根文件的 `keys` 按 key_id 索引，每项有 `role` 和 `public_key`（原始 32 字节 Ed25519 公钥的 Base64）。`revoked_key_ids` 列出撤销项。`stable` 签发 Alpha 与 stable 别名，`nightly`、`mirrors`、`root` 各用独立密钥。通道和路由表检查过期时间、单调版本及同版本内容一致性。根轮换用 `verify-manifest` 提交版本加一、由新旧根双签的 root 信封，已撤销项不得恢复。

生产构建必须从独立可信的发布渠道取得根公钥集，包含上述角色。仓库内 `bootstrap-root.json` 只有开发根公钥，不信任任何发行签名。编译时通过 `ECOSUP_TRUST_ROOT_JSON` 嵌入发布公钥集。禁止把私钥置于源代码或构建环境。Linux x86_64 发布版使用 musl 静态链接，避免 DNS 查询时加载宿主机的 glibc NSS 模块。以下命令在 crate 目录执行，需预装 `musl-gcc`（Ubuntu 上安装 `musl-tools`）。

```sh
cargo fmt -- --check
cargo test --offline
rustup target add x86_64-unknown-linux-musl
ECOSUP_TRUST_ROOT_JSON="$(cat /trusted/root.json)" RUSTFLAGS="-C target-feature=+crt-static" \
  CC_x86_64_unknown_linux_musl=musl-gcc \
  cargo build --offline --locked --release --target x86_64-unknown-linux-musl
ecosup verify-manifest /tmp/channel.json --trust-root /tmp/test-public-keys.json
```

`--trust-root` 仅用于显式测试覆写，使用隔离的 `ECOS_HOME`。Electron 加 `--json` 后按行解析 stdout，每个事件都含 `protocol_version: 1`。`resolve` 输出 `plan`，安装依次报告计划、`download_progress`、必要的 `mirror_switch`、`stage`，最终为 `complete` 或 `error`。错误包含 `code`、`message`、`recoverable`、`previous_active_preserved`。执行任意命令时默认透传输出，`exec --json` 将子进程输出送往 stderr，保留 stdout 用于协议。

测试在本机传输 HTTP/1.1，优先回环 TCP，禁止监听时使用 Unix 套接字对。签名夹具、归档和工具探针均为临时测试数据。生产门禁还需在干净 HOME/XDG 下用真实签名站点、二进制与 Studio 安装包完成 GCD RTL-to-GDS。
