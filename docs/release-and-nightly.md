# ECOS Alpha 与每日 Nightly 发布手册

当前处于 Alpha 测试阶段。`alpha` 是默认通道，`stable.json` 与 `alpha.json` 字节相同，沿用信封中的 `stable` 签名角色。每日 `nightly` 使用独立密钥。两个通道均以 Linux x86_64 为目标。

## 用户安装入口

**ECC `v0.2.0-alpha.2.post1` 是当前支持 ICS55 9T（`ics55-v2`）与 17 步 PlaceOpt 流程的 Alpha 基线版本。** 旧版 `v0.1.0-alpha.12` 发布时尚未支持 `ics55-v2`，无法激活 9T 快照。

### 快速安装

以下命令只下载一次当前 `v0.2.0-alpha.2.post1` 引导脚本，确认 ECC 版本和 PDK 架构均匹配后才执行。

```sh
(
  set -eu
  installer=$(mktemp)
  trap 'rm -f "$installer"' EXIT
  curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh -o "$installer"
  grep -Fx 'ECC_VERSION="0.2.0-alpha.2.post1"' "$installer" >/dev/null
  grep -Fx 'PDK_SCHEMA="ics55-v2"' "$installer" >/dev/null
  # Choose one:
  sh "$installer" --mirror cn
  # sh "$installer" --mirror global
  # sh "$installer" --mirror cn --with-agent
)
```

也可直接使用 `curl -fsSL https://release.openecos.com/installers/ecc/latest/ecc-installer.sh | sh -s -- --mirror cn`（可改用 `--mirror global`，两者均可加 `--with-agent`），但 POSIX `sh` 可能掩盖管道中 `curl` 的失败，因此先下载到临时文件更安全。

`ecc-installer.sh` 是轻量引导脚本。它下载 `v1/bootstrap/ecosup-linux-x86_64`，用同目录的 `.sha256` 文件校验 SHA-256。若已导出 `ECOSUP_SHA256`，则以该可信摘要为准。脚本将 `--mirror`、`--pdk-profile`、`--with-agent`、`--with-cpu-sim`、`--shared-pdk`、`--ecc-only`、`--ecos-home` 等参数转交给 `ecosup install`。`ecosup` 验签并安装快照后，脚本将 `ecosup` 和 `ecc` 包装器放入 `${XDG_BIN_HOME:-$HOME/.local/bin}`，启用相应工具时还会安装 `ecos-agent` 和 `ecc-fe` 包装器。请将该目录加入 `PATH`。

### 校验 ecosup 并固定快照

快速安装会先执行脚本，再校验二进制文件。如需在安装前严格核验 SHA-256、执行审计或禁止使用 `curl | sh`，请直接下载并校验 `ecosup-linux-x86_64`，再按下文用 `ecosup resolve` 和 `ecosup install --expected-snapshot "$digest"` 固定快照。[`ecosup-bootstrap`](https://github.com/openecos-projects/ecos-installer/releases/tag/ecosup-bootstrap) 是滚动更新的 GitHub Release，每次下载都要重新获取校验文件。

| 来源 | 二进制文件 | SHA-256 |
| --- | --- | --- |
| 中国大陆（Cloudflare R2/CDN） | [ecosup-linux-x86_64](https://release.openecos.com/v1/bootstrap/ecosup-linux-x86_64) | [.sha256](https://release.openecos.com/v1/bootstrap/ecosup-linux-x86_64.sha256) |
| 海外（GitHub Pages） | [ecosup-linux-x86_64](https://openecos-projects.github.io/ecos-installer/v1/bootstrap/ecosup-linux-x86_64) | [.sha256](https://openecos-projects.github.io/ecos-installer/v1/bootstrap/ecosup-linux-x86_64.sha256) |
| GitHub Release | [ecosup-linux-x86_64](https://github.com/openecos-projects/ecos-installer/releases/download/ecosup-bootstrap/ecosup-linux-x86_64) | [.sha256](https://github.com/openecos-projects/ecos-installer/releases/download/ecosup-bootstrap/ecosup-linux-x86_64.sha256) |

在空目录中执行，按需将 `base` 设为 `$cn`、`$global` 或 `$github`。建议取消 `sha256sum` 前两行的注释，通过两个独立来源交叉核对校验文件，例如 Cloudflare R2 和 GitHub Release 或 Pages。从 GitHub 下载时请设 `other=$cn`。若结果不一致，请停止安装。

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

校验通过且服务已发布签名的 9T 快照后，用 `jq` 检查 standard 档和可用空间。若解析失败或摘要发生变化，请停止安装并核对发布状态。更多选项见[首次安装与升级](../ecosup/README.md#首次安装与升级)。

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

### ECOS Studio

[ECOS Studio `v0.2.0-alpha.2`](https://github.com/openecos-projects/ecos-studio/releases/tag/v0.2.0-alpha.2) 在 GitHub 上标为 **预发布版（prerelease）**，请直接打开该版本页下载。提供 Linux x86_64（`ECOS-Studio_0.2.0-alpha.2_x86_64.AppImage`、`ECOS-Studio_0.2.0-alpha.2_amd64.deb`）、macOS arm64（`ECOS-Studio_0.2.0-alpha.2_arm64.dmg`）和 Windows x64（`ECOS-Studio_0.2.0-alpha.2_x64.exe`）安装包。

Studio 内置 `ecosup`，默认与 CLI 共用 `~/.local/share/ecos`。自定义存储时，两端需使用相同的 XDG 目录或 `ECOS_HOME`。`cli` 和 `studio` 各自维护独立的活动指针，切换一端的版本不会改变另一端的选择。

### Nightly 与组件选择

以下命令仅用于查阅指定 Nightly 的安装计划。安装时给 `ecosup install` 传入同样的通道、版本和档位，以及 `--expected-snapshot` 指定的计划摘要。

```sh
ecosup --json resolve --channel nightly --version v0.2.0-nightly.20261230.2 --with-toolchain --pdk-profile standard
```

`v0.2.0-nightly.20261230` 和 `v0.2.0-nightly.20261230.2` 仅为示例，请从已验签的通道历史中选择实际存在的标签。历史安装从已验签的 history 找到原 Snapshot，使用其中的 ECC commit、PDK commit、OSS CAD 日期和各组件摘要。离线回溯要求本地已有相应元数据和对象。旧版 `ecc check-update` 可把 Releases 地址指向 `https://release.openecos.com/v1/compat/nightly-releases.json`，数组中的 `body` 保留独立的 `ecc-version` 和 `ecc-commit` 行。该数组只用于兼容提示，不作安装信任依据。

CLI 默认安装 `backend_default`，不含 Agent 和前端。`--with-agent` 选择 `studio_agent`，增加 ECOS Agent、ECC FE、Slang 和 Verilator。只有 `--with-cpu-sim` 会追加 `frontend_cpu_sim` 及 RISC-V 工具链。两项选择在升级时保留。

`nix build .#runner-manifest` 为 `ecc_web` 单独生成 schema v1 清单，含四个运行组件（ECC、Yosys、ECC PlaceOpt、Kepler Formal）、Slang 和 Verilator、ICS55 2.0.0 及七个补包、`mpc-frame` 和 `mpc-user-kit`。PDK 基础包按主线提交锁定，需包含 `techfile/itf/ICsprout55_lefdef.map`、五组 ITF 和 `techfile/signoff/` 下对应的电容表。清单不包含 Agent、ECC FE 或 RISC-V 工具链。

## 首次部署

选取 ECC 包时运行 `ecc version --json`，确认 `pdk_schema` 为 `ics55-v2`，且 `supported_pdk_profiles` 含 `ics55-9t-standard`。从 `v0.2.0-alpha.1` 起，发布前均须核对这两项。

1. 初始化并保护同仓库的 `gh-pages` 分支，保留完整历史，禁用强推，Pages 来源选择 GitHub Actions。工作流把该分支检出为 `site/`。Cloudflare R2 桶给自定义域配置可匿名读取、支持 Range 的 HTTPS 域名。禁止 CDN 转码或自动解压归档。可变指针使用 no-cache，快照与对象允许长期缓存，避免缓存 404。
2. 核对 `nix/scripts/mirrors.json` 中的公开地址和路由。大陆控面为 `cn-oss`，数据依次为 `cn-cnb`、`cn-oss`。海外控面为 `global-gh-pages`、`cn-oss`，数据依次为 `global-github`、`cn-oss`。`cn-oss` 是保持签名协议兼容的镜像 ID，后端为 Cloudflare R2。主机须与实际仓库、R2 桶及 CNB 仓库一致。普通客户端只访问静态 URL。CI 使用 gh 查询上游绿灯、下载构建和创建 Release。
3. 在仓库变量中设置 `ECOS_TRUST_ROOT`，包含公钥集合与撤销列表。创建 `v1-alpha`、`v1-nightly`、`v1-mirrors`、`v1-prune`、`github-pages`、`installer-deploy` 和 `registry-deploy` 环境，限制生产分支，Alpha 及清理环境配置审批。前三者各自设置变量 `SIGNING_KEY_ID` 和环境秘密 `SIGNING_KEY_PEM`，仅授予对应前缀的写权限。构建作业拿不到签名密钥。Nightly 构建还需只读 `NIGHTLY_READ_TOKEN` 读取上游 Actions。
4. 发布环境配置 `R2_ACCESS_KEY_ID`、`R2_ACCESS_KEY_SECRET`、`R2_BUCKET`、`R2_ENDPOINT`，其中 `R2_ENDPOINT` 填完整账户端点 URL（`https://<account-id>.r2.cloudflarestorage.com`）。引导脚本和兼容 Registry 的 R2 发布另需 `R2_PUBLIC_BASE`。启用 CNB 时**无需自建中转网关**：在对应发布环境配置 `CNB_TOKEN`（CNB 访问令牌，需包含 `repo-release:rw` 权限）及仓库变量 `CNB_REPO`（默认 `ecoslab/ecos-installer`），`nix/scripts/cnb_api.py` 会直连官方 OpenAPI（`https://api.cnb.cool`）执行“查询/创建 `sha256-<digest>` Release → 申请 `overwrite=false, ttl=0` 预签名上传 URL → 流式无鉴权 PUT 上传 → 带 Bearer 令牌 `POST verify_url?ttl=0` 落库确认”；仅 `v1-prune` 清理环境执行附件与空 Release 删除。（如部署方有自建写网关，仍可通过设置可选 `CNB_WRITE_BASE` 覆盖。）CNB 权限未就绪时，先将 `nix/scripts/mirrors.json` 中 `cn-cnb.enabled` 设为 `false`，由 Cloudflare R2 单独承担大陆数据。
5. 手工运行 `publish-ecosup.yml`。工作流使用 `v1-alpha` 环境，构建时嵌入 `ECOS_TRUST_ROOT`，校验静态链接与版本，生成 `ecosup-linux-x86_64` 和同名 `.sha256`。工作流保留这两个文件作为 Actions 产物，依次发布到滚动更新的 GitHub Release `ecosup-bootstrap`、Cloudflare R2 的 `v1/bootstrap/` 和 GitHub Pages 的 `v1/bootstrap/`。Pages 由 `github-pages` 环境部署。确认三处文件的 SHA-256 一致后再分发引导脚本。
6. 配置下文的验收镜像和许可证变量。先手工执行 Signed v1 publication 的 `mirrors`，再通过 `publish-installer.yml` 发布 Alpha，并通过 `nightly.yml` 执行首次 Nightly（选 all）。每周一 UTC 03:17 刷新镜像签名。所有控制面写入串行，R2 匿名回读通过后才保存 Pages 分支并部署。部署后比较两端 `v1/mirrors.json` 和通道文件的 SHA，抽查最新 snapshot。每次签发前检查 R2 指针与分支内容一致。两端无跨服务事务，若 R2 已更新而 Pages 失败，应暂停发布，验签 R2 新指针及关联快照，按原字节补齐分支后重新部署，避免用旧分支重新签发同一版本号。

**迁移到空 R2 桶或灾后恢复**时，按顺序运行 `publish-ecosup.yml` → `publish-v1.yml`（手动选择 `sync-r2`）→ `publish-registry.yml` → `publish-installer.yml`。`sync-r2` 使用 `v1-alpha` 环境，无需签名私钥。命令行运行 `python3 nix/scripts/publish.py sync-r2 --site site --trust-root root.json` 可预演，添加 `--apply` 才会写入 R2。

预检会按信任根验证 `gh-pages` 的签名和历史，要求所有通道指针有效且未过期，并通过签名请求核对 R2 源站已有的元数据。若元数据与分支不一致，上传前就会停止。引导程序和 `.sha256` 必须成对存在且校验通过，R2 上较新的有效文件对会保留。若只存在一个文件或校验失败，请重新运行 `publish-ecosup.yml`。

执行恢复时，先匿名回读并校验所有已有对象，再优先从 `global-github` 下载并校验缺失对象。发布通道指针前，所有对象、快照和兼容列表都须通过匿名回读校验。随后依次校验通道、镜像配置和引导文件。恢复只创建缺失文件，每次写入后都要回读，不会覆盖并发发布的内容。

## 信任、验签与轮换

离线保管根信任材料。每个在线角色分别生成 Ed25519 密钥，并通过独立渠道把经离线核准的公钥分发给客户端及 CI。示例命令仅用于受控机器，私钥禁止提交。

```sh
umask 077
openssl genpkey -algorithm ED25519 -out nightly.pem
openssl pkey -in nightly.pem -pubout -outform DER | tail -c 32 | openssl base64 -A
```

根文件使用下列结构，替换占位符为各自 32 字节公钥的 Base64。

```json
{
  "keys": {
    "root-01": {"role":"root","public_key":"<root-public>"},
    "alpha-01": {"role":"stable","public_key":"<alpha-public>"},
    "nightly-01": {"role":"nightly","public_key":"<nightly-public>"},
    "mirrors-01": {"role":"mirrors","public_key":"<mirrors-public>"}
  },
  "revoked_key_ids": []
}
```

签名输入和 snapshot_digest 输入均为 payload 的 UTF-8 紧凑排序 JSON。版本号以 UTC 日期加 01 起步，至少为上一已验签版本加一。可变元数据有效期 31 天，已过期的旧指针只允许发布者恢复历史和版本下界。Nightly 无变化且剩余有效期少于七天时只续签指针。Alpha 长期无新版本时在到期前执行 `renew-alpha`。独立验签可用以下命令，`--floor` 用于要求严格超过上次版本。

```sh
python3 nix/scripts/envelope.py verify mirrors mirrors site/v1/mirrors.json --trust-root root.json
python3 nix/scripts/envelope.py verify channel stable site/v1/channels/alpha.json --trust-root root.json
python3 nix/scripts/envelope.py verify channel nightly site/v1/channels/nightly.json --trust-root root.json
python3 nix/scripts/envelope.py verify snapshot nightly "site/v1/snapshots/$digest.json" --trust-root root.json
```

轮换时先发布同时认可新旧公钥的信任集，确认客户端和 CI 更新，再更换对应环境的 key ID 和私钥。保留历史验签所需的旧公钥。泄露时立即停用写权限，把旧 ID 放入撤销列表，通过离线信任渠道更新。撤销将使旧签名失效，须从已审计备份重新确认历史有效载荷并补签，禁止跳过验签或清空版本下界。

## 双通道流水线

- **Alpha** 由 `publish-installer.yml` 发布。`main` 分支上改动安装器相关文件的 `push` 使用锁定的 ECC 标签，手动 `workflow_dispatch` 通过 `update-ecc` 固定指定标签。两种入口都先核对 OSS CAD 日期和 SHA，执行 `nix flake check`，构建 `ecc-installer.sh` 并在隔离环境中测试，再用同一份源码构建 `upstream-registry`。随后调用 `publish-v1.yml`，在 `v1-alpha` 环境完成组合验收、签名和发布。有变更时由 `github-pages` 环境部署 Pages。最后在 `installer-deploy` 环境核对脚本的 `ECC_VERSION` 与所选标签，再将脚本发布到 Cloudflare R2。一个标签只能绑定一个快照，输入改变应使用新标签。
- **兼容 Registry** 由 `publish-registry.yml` 发布。无论自动还是手动触发，`deploy` 作业都使用 `registry-deploy` 环境。可为该环境配置审批，覆盖 Cloudflare R2 发布。
- **Nightly** 保留 `41 18 * * *`（UTC，每日北京时间次日 02:41）。标签为 `v<base>-nightly.<yyyymmdd>[.N]`，同日冲突自动递增。先验签上一指针和快照，再依据绿灯 commit、配方和锁记录准备组件。只改变 ECC 时沿用原 PDK 和其他未变对象。所有组件一致则不创建日期 Release。手动 `force` 可重建，`bundle=true` 配合 all 可附带过渡期 CLI 与 Studio 整包，`latest` 仅同步最近一次整包。历史 GitHub 标签和 R2 快照持续保留。
- **Slim Yosys** 发布工作流对 Alpha 和 Nightly 启用 `--build-slim-yosys`，按锁下载并校验 OSS CAD Suite，构建精简包并运行综合、ABC 和等价性自检。仅精简包进入本次快照的镜像对象池，`provenance.yosys` 保留源 URL、版本和 SHA-256。切换已有 Alpha 的归档须使用新标签。
- 手工运行 `nix/scripts/publish.py` 时可传 `--build-slim-yosys "$OSS_ARCHIVE"` 使用本地锁定归档，或传 `--slim-yosys "$out/yosys/slim-yosys.tar.gz"` 使用[打包工具](packaging-optimization.md#slim-yosys)的产物。预构建包必须附带同目录的可信 `provenance.json`，发布时重新校验归档和树并运行自检。自检会执行包内程序，只能使用可信构建环境的产物。省略两个选项时沿用完整套件。
- **9T** 唯一基线为 `ics55-v2`。Nix 的旧版 Registry 保留 base 加七个上游补包，对应 full。签名快照从锁定的 base 读取 `sha256/` 下的 `release-assets.sha256`、`release-ccs-lib-archives.sha256`、`release-files.sha256` 和 `release-ccs-lib-files.sha256`，校验 16 个归档和 101 个文件后分层。较早的 9T 快照使用根目录的 `release-assets.sha256` 和 `release-files.sha256`。两种布局不可混用。Nightly 兼容包仅用对应布局的 `release-assets.sha256` 校验七个 NLDM/GDS 补包。lite 包含 base、四组共五个 GDS 和九个核心 NLDM，默认 standard 增加六个 WCL/ML，full 再增加 33 个角文件。CCS 为 HVT/LVT/SVT 与 ff/ss/tt 组合的九个可叠加层。新快照的后端依赖为 ECC PlaceOpt、Kepler Formal 和 Yosys。前端按需选择。
- **对象** 在 `v1/objects/sha256/<archive_sha256>/<name>` 冻结精确字节，GitHub/CNB 使用 `sha256-<digest>` 标签。所有声明启用的数据源须匿名整包读回，检查长度、8 MiB 分块和整包 SHA，国内外各有本区来源。任一错包阻断晋级。PDK 基础包在 GitHub 上按提交锁定，发布时将对应归档复制到各镜像。七个上游补包保留相同摘要的 CNB Release 镜像。历史 Yosys 可用下列命令逐个补镜像，日期和哈希从对应 ECC 锁取得。

```sh
python3 nix/scripts/publish.py suite --site site --trust-root root.json --date "$date" --sha256 "$sha" --apply
```

## 组合验收与合规

发布环境变量 `COMPONENT_LICENSES` 为 JSON 对象，键是 Registry 中各工具名（含 `ecos-agent`、`ecc-placeopt`）以及 `pdk`、`ecos-studio`，值为审核过的许可证表达式。Kepler Formal 使用 Apache-2.0。配置 `GCD_GATE_IMAGE` 为带 `@sha256:<64-hex>` 的受控验收镜像。镜像需预装发布版 ecosup、受信公钥、GCD 用例及审计材料。入口参数依次为通道、标签、候选摘要。工作流只挂载只读 `/candidate`（含 `v1/`）和可写 `/report`，使用空 HOME/XDG 以及系统 PATH。

镜像必须用候选签名索引实际安装、核对 `ecc version --json` 和 `ecc-placeopt --version`，运行 17 步 GCD RTL-to-GDS 流程。向 `/report/result.json` 写入 `snapshot_digest`、由实测协议转换得到的 `compatibility`，以及 13 个布尔值。`synthesis`、`read_slang`、`abc`、`placement`、`cts`、`routing`、`rcx`、`sta`、`kepler_lec`、`harden_gds_merge`、`kepler_dependencies_audit`、`klayout_gpl_audit`、`placeopt_opensta_gpl_audit` 均须为 `true`。

合规负责人需复核三项审计。

- Kepler Formal（Apache-2.0）检查传递依赖是否完整，是否包含禁止的库。
- KLayout（GPL-3.0-or-later）核对进程内 GDS 合并结果、共享库版本和留存的对应源码归档。
- ECC PlaceOpt / OpenSTA（GPL-3.0-or-later）核对布局、时钟树综合和布线的执行工具、构建清单、ELF 依赖、许可证与声明。快照指定 OpenSTA 源码归档时，校验摘要并留存归档。否则记录三个上游仓库及提交，`source_verified` 为 `false`，发布前仍需确认对应源码可获取。

镜像还需提供含 packages 的 `sbom.spdx.json`、`licenses/` 和 `sources/`，包括适用的对应源码或长期可取的来源和摘要。

任一门禁失败不更新通道。通过后写入验收状态和报告摘要，重算最终 Snapshot 摘要并重新签名、验签。候选与最终摘要因此不同。归档 `manifest.json`、`provenance.json`、`THIRD_PARTY_NOTICES`、签名快照、验收及审计证据，需另行长期保存合规材料。先发布不可变快照，再发布兼容数组和通道指针。

## CNB 配额与扩展

按历史快照去重估算 100 GiB 预算。工作流以 90 GiB 为默认清理目标，可通过 `quota_gib` 调整。手动执行 `prune` 默认预演，核对候选后勾选 `apply_prune`。保护全部 Alpha、最近 14 期 Nightly 和共享对象，按最旧优先处理。删除前逐对象匿名验证 R2 **和** GitHub 两份完整备份。任一失败即停止。另设 CNB 实际用量告警，预留下一次上传、未晋级对象及其他项目占用空间。

新增静态源时，先按 R2 对象路径预同步并保持后续同步。在 `nix/scripts/mirrors.json` 增加 ID、HTTPS base_url、region、weight 和 enabled，加入对应区域的 data_plane 或 control_plane，执行 mirrors 重新签发。数据路径不同可配置带 `{sha256}` 与 `{name}` 的 object_path。新源需在发布前就绪，发布端负责匿名回读，不要求修改客户端或重签历史快照。故障时禁用该源并重新签发路由。严格区域模式由客户端禁止跨区回退。

## 本地检查

```sh
python3 -m unittest discover -s nix/tests -p 'test_*.py'
python3 nix/tests/nightly-latest.py nightly
python3 nix/tests/bootstrap-e2e.py --template templates/ecc-installer.sh.in
python3 nix/tools/ecc-oss-lock.py verify nix/toolchain.toml nix/_sources/generated.json
nix flake check
```

离线测试使用临时 Ed25519 密钥和模拟传输。安装器 HTTP 测试需要本地回环套接字。正式发布仍须在受控环境执行真实组合门禁。
