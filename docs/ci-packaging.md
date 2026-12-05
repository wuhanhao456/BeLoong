# BeLoong 整合包自动打包（tools/modpack）

本目录是化龍整合包的「可复现打包」工具链。目标：**CI 里一条命令**就能从
`base.zip` + 仓库当前 commit 产出与作者手工发布的 `『化龍』懒人包-<ver>.zip`
结构一致的整合包，并把差异可审计地报告出来。

```
tools/modpack/
├── pack.py        # 唯一入口，纯标准库（Python ≥ 3.10），三个子命令
├── rules.json     # 全部规则参数化：白名单 / 排除 / 命名 / 策略开关
└── (README)       # 本文件：docs/ci-packaging.md
```

三个子命令：

| 子命令 | 作用 | 产物 |
| --- | --- | --- |
| `build-base` | 从作者发布的参照懒人包抽出**静态层** | `base.zip` + `base_manifest.json` |
| `build` | base + 仓库 tracked 内容 → 完整懒人包 | `『化龍』懒人包-<ver>.zip` |
| `verify` | 产出 zip 与参照 zip / 仓库对拍 | 人类可读摘要 + JSON 报告 |

---

## 1. 三方映射：原包 ↔ 仓库 ↔ base

参照包（1.4）顶层目录 `BeLoong-1.4/`，实例目录
`BeLoong-1.4/.minecraft/versions/BeLoong 1.4/`。

| 原包路径 | 仓库来源 | 归入 | 说明 |
| --- | --- | --- | --- |
| `PCL2启动器.exe`、`[JAVA21安装程序] jdk-21_windows-x64_bin.msi`、`PCL/` | 无（第三方发行物） | base · launcher | 启动器层 |
| `.minecraft/launcher_profiles.json`、`.minecraft/PCL.ini` | 无 | base · launcher | **隐私重置**，见 §4 |
| `.minecraft/assets/`（4148 条目 / 825MB） | 无 | base · assets | 原版资源 + indexes |
| `.minecraft/libraries/`（409 条目 / 158MB） | 无 | base · libraries | 依赖库 |
| `versions/<token>/mods/` | `mods/` | 内容层 | 以仓库为准覆盖 |
| `versions/<token>/config/` | `config/` | 内容层 | 但 `config/GeneralFeedback/example.json` 白名单外 |
| `versions/<token>/kubejs/` | `kubejs/` | 内容层 | |
| `versions/<token>/hotai/`、`ldlib2/`、`shaderpacks/`、`template/` | 同名目录 | 内容层 | |
| `versions/<token>/options.txt` | `options.txt` | 内容层 | |
| `versions/<token>/<token>.jar` | `BeLoong.jar`（26.8MB） | 内容层 | 重命名 |
| `versions/<token>/<token>.json` | `BeLoong.json` | 内容层 | 重命名 + `id` 补丁 + assetIndex 现算，见 §3 |
| `versions/<token>/versions/…/PCL/`（`config.json`、`Setup.ini`） | 无 | base · instance-static | 版本隔离配置 |
| `versions/<token>/resourcepacks/`（3 zip） | 无（gitignore） | base · gitignored-content | 随包分发的资源包 |
| `versions/<token>/CustomSkinLoader/CustomSkinLoader.json` | 无（gitignore） | base · gitignored-content | |
| `versions/<token>/<token>-natives/` | 无 | **排除** | PCL 启动时解压生成 |
| `versions/<token>/tlm_custom_pack/`（1320 条目） | 无 | **排除** | TLM mod 运行时自释放 |
| `versions/<token>/data/serilum/translations/` | 无 | **排除** | collective 运行时在线拉取 |
| `versions/<token>/CustomSkinLoader/Core/` | 无 | **排除** | mod 自释放 Core jar |
| `versions/<token>/defaultconfigs/ftbessentials-server.snbt` | 无 | **排除** | 首次启动生成的空模板 |
| `versions/<token>/{logs,.mixin.out,local,downloads,…}` | 无 | **排除（junk）** | 见 §5 |
| 仓库根 `docs/`、`tools/`、`CHANGELOG.md`、`README.md`、`.gitignore`、`.github/` | 仓库 | **不进包** | 项目自身文件，`expected_unpackaged` |

「内容层」指**以 git 仓库为该层的唯一真相**：打包时整体覆盖，不进 base。
白名单之外的 tracked 文件不进包，但 `build` 会打印 WARN 清单（防止作者新加目录
被静默丢弃；确认要入包就往 `rules.json → instance.content_whitelist` 里加）。

### 版本字面量重映射

base 里保留作者的原字面量（`BeLoong-1.4/`、`BeLoong 1.4`、`BeLoong 1.4.jar`、
`BeLoong 1.4.json`、`BeLoong 1.4-natives`）。`build` 时按目标版本重写：

* 顶层目录 `BeLoong-1.4` → `BeLoong-<ver>`
* 路径段等于 `BeLoong 1.4` → `BeLoong <ver>`
* 以 `BeLoong 1.4` 开头且后接 `- . _ 空格` 的段（`BeLoong 1.4.jar`、`BeLoong 1.4-natives`）只换前缀

所以 base 与版本号解耦：**同一份 base 可以打任意版本**，换版本不需要重建 base
（除非上游换了启动器/资源/依赖库）。

---

## 2. 版本号怎么定

1. 命令行 `--version <ver>` 优先；
2. 否则读仓库 `CHANGELOG.md`，按正则 `^## \[([^\]]+)\]` 从上往下取第一个**非
   `[Unreleased]`** 的标题作为版本号。

版本号会同时决定：顶层目录 `BeLoong-<ver>`、实例目录 `BeLoong <ver>`、
jar/json 文件名、版本 json 的 `id`、输出 zip 名 `『化龍』懒人包-<ver>.zip`。

**发版流程**：先把 CHANGELOG 里的 `[Unreleased]` 改成 `[1.5]` 并提交，CI 就会
自动打出 1.5 的包；临时验证用 `--version 1.4` 覆盖。

---

## 3. 版本 json（`BeLoong <ver>.json`）与 assetIndex

以仓库 `BeLoong.json` 为基底，`build` 只做两件事：

1. `id` 补丁为 `BeLoong <ver>`；
2. 按 `rules.json → asset_index_sha_policy` 覆写 `assetIndex`：
   * `"base"`（默认）——**随包索引现算**：读 base 内 `assets/indexes/<id>.json`，
     实算 `sha1`/`size`/`sum(objects.size)`，`url` 写
     `https://piston-meta.mojang.com/v1/packages/<sha1>/<id>.json`。
     这样版本 json 声明的 index 与 zip 里实际带的那份**永远一致**，
     既不沿用仓库里更早的历史 sha（`1f22f8f4…`），也不硬编码原包的 `9b16298…`。
   * `"repo"`——保留仓库 json 的 assetIndex 原值（仅调试用）。

---

## 4. 隐私：`launcher_profiles.json` 必须重置

作者手工打包的 1.4 zip 里 `launcher_profiles.json` 带着他的登录态
（`selectedUser`、`clientToken`、`authenticationDatabase` 等）。二次分发前必须清空：

```json
{"profiles": {}, "settings": {}, "version": 3}
```

`build-base` 抽这个文件时按 `rules.json → privacy_resets` 覆写，manifest 里该成员
标注 `"rewritten": "privacy-reset"`；`build` 再兜一次底；`verify` 会解析产出里的这份
json，内容与 `privacy_resets` 不一致即 **fail**。

---

## 5. 运行垃圾（不进包）

按 PCL2-CE 惯例，下列内容即使在参照包里出现也必须剔除（`verify` ② 要求产出里为 0）：

| 类别 | 规则 |
| --- | --- |
| 目录 | `logs/`、`.mixin.out/`、`local/`、`downloads/`、`dynamic-resource-pack-cache/`、`xaero/`、`fancymenu_data/`、`saves/`、`patchouli_books/`、`moonlight-global-datapacks/`、`crash-reports/`、`screenshots/`、`.connector/`、`kubejs/probe`、`kubejs/exported`、`config/jei/world`、`config/accountsx` |
| 文件 | `servers.dat`、`patchouli_data.json`、`defaultoptions.journal.json`、`usercache.json`、`usernamecache.json` |
| 通配 | `mods/*.old`、`mods/*.jar.old`、`mods/*.bak`、`template*/playerdata`、`template*/stats` |

**注意 `mods/*.disabled` 不算垃圾**：PCL2 用 `.disabled` 后缀做 DLC 可选模组的开关，
仓库 tracked 的 5 个（`[DLC] c2me`、`[DLC] DistantHorizons`、`[DLC] ysm`、
`记得删 emi`、`记得删 mobbattle`）都是随包有意分发的内容，当垃圾丢弃会与
「内容层 = 仓库 tracked」的契约直接冲突（`verify` ①/③ 会报缺文件）。

---

## 6. base 怎么重建

base 只在**上游静态层变化**时重建（换启动器版本、换 Java 安装包、原版资源/依赖库变动、
资源包变动）。触发条件通常是作者发布了新整包。

```bash
python3 tools/modpack/pack.py build-base \
  --reference "/path/『化龍』懒人包-1.4.zip" \
  --out base/beloong-base-runtime-1.4.zip \
  --manifest base/base_manifest.json
```

* 输出 ≈ 1.2GB 未压缩 / 4587 条目（4047 文件），来源标记：
  `launcher` / `assets` / `libraries` / `instance-static` / `gitignored-content` / `root`。
* manifest 逐成员记 `path / kind / size / sha256 / source / category`，
  并记录参照包总条目数、被排除清单及原因（`content-layer` / `junk` /
  `runtime-artifact` / `mod-regenerated` / `downloaded-at-runtime` / …）。
* **base 体积大，绝不进 git**：CI 里走 Release 资产（下一张卡接），本地放工作目录。

---

## 7. 本地命令示例

```bash
# 1) 静态层（只需偶尔重建）
python3 tools/modpack/pack.py build-base \
  --reference "/mnt/.../『化龍』懒人包-1.4.zip" \
  --out out/beloong-base-runtime-1.4.zip --manifest out/base_manifest.json

# 2) 完整包（版本号来自 CHANGELOG，或 --version 覆盖）
python3 tools/modpack/pack.py build \
  --base out/beloong-base-runtime-1.4.zip \
  --repo . --version 1.4 \
  --out out/『化龍』懒人包-1.4.zip

# 3) 对拍参照包 + 仓库
python3 tools/modpack/pack.py verify \
  --output "out/『化龍』懒人包-1.4.zip" \
  --reference "/mnt/.../『化龍』懒人包-1.4.zip" \
  --repo . --report out/verify-1.4.json
```

`--compresslevel`（默认 6）与 `--rules` 是公共参数，写在子命令前后都行。
`build` 另支持 `--ref <git-ref>`（默认 HEAD）与 `--keep-staging`（保留解压目录排查）。

---

## 8. `verify` 判据

`verify` 退出码：`0` = 通过，`2` = 有 fail。报告同时写 stdout 与 `--report <file>`（JSON）。
对拍时先对参照包条目应用 §1 的重命名映射，再分类比较：

| 类别 | 内容 | 判据 |
| --- | --- | --- |
| ① 结构/目录映射 | base 层（launcher/assets/libraries/instance-static/gitignored-content）逐条目存在性与大小；产出里多出的 base 条目；无法归类的条目 | **必须全 0**，否则 fail |
| ① 附带 | 产出内容层 vs 仓库 tracked：多出/缺失/大小不符 | 必须全 0 |
| ② 运行垃圾 | 产出里命中 §5 规则的条目 | **必须 0** |
| ② 附带 | 隐私文件是否等于 `privacy_resets` | 必须一致 |
| ③ 内容层差异 | 参照包内容层 vs 当前仓库 tracked：新增 / 删除 / 同名不同大小 / 同名同大小，按 `mods/config/kubejs/…` 归类 | **不判 fail**（反映 1.4 → main 的后续提交），但必须归类汇总进 PR |
| ④ sha256 抽样 | 200 个「两边同名同大小」的内容层文件 + 200 个静态层文件实算 sha256 | 不一致即 fail |

设计意图：**静态层必须字节级复现；内容层以仓库为准，差异只做审计不做判定**。
这样 mod 版本升级、联机模组替换（`mcwifipnp` → `lanserverproperties`）之类的正常
演进不会被误判成打包失败，同时在报告里留下完整证据。

「预期排除」（`rules.json → instance.excluded_from_base` 里的运行时产物）在参照包里
存在、在产出里不存在属**预期**，单独统计在报告的 `expected_excluded` 段，不计入 ①。
`privacy_resets` 造成的文件大小变化记在 `structure.expected_rewrites`，同样不计入 ①。

### 1.4 本地实测（2026-12-05，main=49420f61）

| 指标 | 参照包 1.4 | 本次产出 |
| --- | --- | --- |
| 条目 / 文件 | 9913 / 8259 | 8608 / 7077 |
| 解压后 | 2.29GB | 2.27GB |
| 压缩后 | 2.057GB | 2.05GB |
| ① 结构 | — | 缺失 0 / 大小不符 0 / 多余 0 / 未归类 0（预期改写 1） |
| ② 垃圾 | — | 0（预期排除 1345 条目） |
| ④ sha256 | — | 内容层 200 / 静态层 200，不一致 0 |

条目数差 1305 ≈ 预期排除 1345（natives 10、tlm_custom_pack 1321、translations 9、
Core 3、ftbessentials 空模板 2…）+ 垃圾 47，再叠加 1.4 → main 的内容层增删
（新增 145 / 删除 39），属正常。

---

## 9. `rules.json` 键位

| 键 | 含义 |
| --- | --- |
| `reference.*` | 参照包顶层目录名、版本字面量、token 前缀、输出命名模板 |
| `version.*` | CHANGELOG 路径、版本标题正则、跳过的标签（`Unreleased`） |
| `asset_index_sha_policy` | `base`（默认，现算）/ `repo`（沿用仓库 json） |
| `privacy_resets` | 需要重置的文件 → 目标 JSON 内容 |
| `structural_dirs` / `runtime_static_files` / `launcher` | 静态层分类 |
| `instance.content_whitelist` | 内容层白名单（`repo` → `target`，`version_json` 标记特殊处理） |
| `instance.static_dirs` | 版本目录内的静态子目录（`PCL/`） |
| `instance.excluded_from_base` | 运行产物/运行时自释放内容：不进 base，且 verify 视为预期排除 |
| `instance.excluded_siblings` | `versions/` 下的同级运行时目录（`<token>-natives`） |
| `instance.junk_dirs` / `junk_files` / `junk_globs` | 运行垃圾 |
| `instance.gitignored_content` | gitignore 但随包分发的实例内容 |
| `expected_unpackaged` | 仓库里存在但不进包的路径（docs/tools/CHANGELOG…） |

改规则只改 JSON；`pack.py` 不含硬编码路径。

### 加新内容目录的流程

1. 仓库新增目录（如 `resourcepacks/` 之外的 `x/`）→ `build` 会 WARN；
2. 决定入包：加进 `content_whitelist`（`{"repo": "x", "type": "dir", "target": "x"}`）；
3. 决定不进包：加进 `expected_unpackaged`。

---

## 10. CI 行为（下一张卡实现）

计划（GitHub Actions，`ubuntu-latest`）：

1. `actions/checkout`（`fetch-depth: 0`）→ 解析 CHANGELOG 拿版本号；
2. 从 Release 资产下载 `beloong-base-runtime-<ver>.zip`（或 `actions/cache` 命中）；
3. `pack.py build --base ... --repo . --out dist/...zip`；
4. `pack.py verify`（需要参照包：从 Release 资产拉 1.4 原包）；
5. 上传产物 + `verify` JSON 报告为 workflow artifact；
6. tag/手动触发时 `softprops/action-gh-release` 发布 zip。

注意：完整包 ≈ 2GB、base ≈ 1.2GB，均超出 git 仓库容忍度，只能走 Release 资产 / 对象存储。
GitHub-hosted runner 的磁盘（14GB）足够跑一次 build+verify。
