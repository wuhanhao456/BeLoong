# BeLoong 导入包（CurseForge 格式）构建与校验

`tools/modpack/import_build.py` 从仓库当前 commit 生成 PCL2-CE 可直接双击导入的
**CurseForge 格式整合包**（参照作者发布的 `『化龍』导入包-1.4.zip`），并对产物做
结构 / 内容 / 哈希三级对拍。

```text
tools/modpack/
├── import_build.py                  # 唯一入口，纯标准库（Python ≥ 3.10），自包含
├── import_rules.json                # 全部规则参数化（版本 / 白名单 / 排除 / cf_map / packwiz）
├── cf_map.json                      # 种子映射库：文件 sha1 → CF projectID/fileID（225 条）
├── bin/packwiz                      # Linux x64 二进制，指纹识别用（免 key）
└── assets/beloong_logo.png          # 包图标，从参照包逐字节抽出（113,068B）
```

工具**不依赖仓库其它脚本**（无 `import pack`、无共享模块），把目录拷走即可单独运行；
对仓库只做只读操作（`git ls-tree` / `git archive` / `git show`），不写工作树、不动 git 状态。

**本版（TOOL_VERSION=2）解析层是 packwiz 免 key 方案**：不读任何
`CURSEFORGE_API_KEY`、不需要任何用户 secret；指纹识别由随仓库提交的 `packwiz`
二进制用内置 key 完成。

---

## 1. 为什么是「导入包」

PCL2-CE 判定导入包类型的源码在 `PCL.Launcher.Core/Modpack/Core.cs::_DetectModpackType`：

1. zip **根目录**直接有 `manifest.json`（没有顶层文件夹 → "rootless zip"），且内容含
   `addons` 字段/`manifestType=minecraftModpack` → **CurseForge 格式（type 0）**；
2. 解包后把 `overrides/` 的内容**原样拷进实例目录**（等价于游戏目录 `.minecraft/` 下一层）；
3. `manifest.json` 的 `files` 数组交给 CurseForge 下载器，按 `projectID` + `fileID`
   精确下载对应 jar 到 `mods/`。

因此「进 `files`」和「进 `overrides/mods/`」是两条互斥的模组投递路径：前者由 CF CDN
保证原版文件、后者携带只能在仓库里分发的私有 jar。作者原包正是这个口径，
本工具按当前仓库内容重新解析（1.4 产出：228 走 `files`，11 个私有 / DLC 文件走
`overrides/mods/`）。

| 方案 | 体积 | 缺点 |
| --- | --- | --- |
| 整包（含 mods/ 的 jar） | ~2 GB | 每次发版都要重传全部 jar |
| 导入包（manifest + overrides） | ~230 MB | 依赖 CurseForge 文件仍可下载 |

---

## 2. 包结构（与参照 1.4 对照）

```text
『化龍』导入包-<ver>.zip
├── manifest.json          # 下载清单（files[] 顺序 = cf_map 顺序 + 新解析条目）
├── modlist.html           # 可读清单（与 files[] 同序、同条数）
├── profileImage/beloong_logo.png
└── overrides/
    ├── config/ kubejs/ template/ hotai/ ldlib2/ options.txt
    ├── mods/              # 私有 mod、*.disabled、packwiz 未命中 jar
    └── shaderpacks/       # 仅在未命中 cf_map 时出现（当前 0 个）

『化龍』导入包-<ver>.zip.buildinfo.json   # 构建 sidecar（zip 旁，不进 zip；见 §9.1）
```

1.4 实测（本版工具，`--version 1.4`）：

| 项 | 数量 |
| --- | --- |
| zip 条目 / 文件 | 3,793 / 2,802 |
| 体积 / 耗时 | 232.26 MB / 23.7 s |
| `files[]` | **228** = 213（cf_map）+ 15（packwiz detect） |
| `overrides/` 总文件 | 2,799 = 2,788（内容层）+ 11（`overrides/mods`） |
| `modlist.html` li | 228 |

`overrides/mods/` 的 11 个 = 8 个私有 mod + 3 个 `*.disabled`。

参照包**没有** `shaderpacks/`、`docs/`、仓库根 `BeLoong.jar`——它们是懒人包 / 开发侧
内容，不属于导入包口径；白名单外的 tracked 文件一律不进包，构建时以 WARN 列出
（1.4 实测 10 个：`BeLoong.jar`、`BeLoong.json` 与 8 个 shaderpack）。

---

## 3. 用法

```bash
# 1) 结构自测：cf_map 唯一性 / 文件名规范化 / packwiz 二进制 sha256（秒级，CI 必跑）
python3 tools/modpack/import_build.py selftest

# 2) 构建导入包（需要联网：packwiz detect 会查 CurseForge 指纹）
python3 tools/modpack/import_build.py build-import \
    --repo . --ref HEAD --version 1.4 --out dist/

# 3) 对拍参照包（结构 / 垃圾 / 归属 / sha256 抽样 200）
python3 tools/modpack/import_build.py verify-import \
    --output "dist/『化龍』导入包-1.4.zip" \
    --reference /path/to/import14.zip \
    --repo . --ref HEAD --report verify.json

# 4) 无参照包时自检（CI 用）：overrides 全量 sha256 对拍仓库 + sidecar 三验
python3 tools/modpack/import_build.py verify-import \
    --output "dist/『化龍』导入包-1.4.zip" --repo . --ref HEAD --self-check
```

常用参数（`--rules` 是全局参数，写在子命令之前）：

| 参数 | 说明 |
| --- | --- |
| `--version <ver>` | 省略时从 `CHANGELOG.md` 取最新已发布版本（正则 `^## \[([^\]]+)\]`，跳过 `[Unreleased]`） |
| `--ref <ref>` | 取仓库内容的 git ref，默认 `HEAD` |
| `--out <path>` | 输出 zip 路径，或目录（给目录则用默认文件名 `『化龍』导入包-<ver>.zip`） |
| `--cf-map <path>` | 覆盖 cf_map 路径（默认取自规则） |
| `--packwiz <path>` | 覆盖 packwiz 二进制路径（默认 `tools/modpack/bin/packwiz`） |
| `--no-detect` | 跳过 packwiz detect（离线 / 纯 cf_map 匹配），未命中 jar 全进 `overrides/mods/` 并打 WARN |
| `--report <json>` | 构建 summary / verify 结果的机器可读报告 |
| `--buildinfo <path>` | verify 读取的 sidecar 路径（默认 `<zip>.buildinfo.json`，与 zip 同目录） |
| `--sha-sample <n>` | **仅 `--reference` 模式**的抽样哈希条数，默认取 `import_rules.json` 的 `sha256_sample`（200）；`--self-check` 永远全量比对 |

退出码：`0` = PASS，`2` = FAIL（结构 / 垃圾 / 哈希 / 归属任一项不合格）。

---

## 4. manifest.json 生成规则

字段与参照包完全对齐（键序也一致），取值全部来自 `import_rules.json` 的
`import_pack` 段：

| 字段 | 值 | 当前来源 |
| --- | --- | --- |
| `manifestType` | `minecraftModpack` | 常量（CF 规范） |
| `manifestVersion` | `1` | 常量 |
| `name` | `BeLoong <ver>` | `name_prefix` + 版本号 |
| `version` | `<ver>` | `--version` / CHANGELOG |
| `author` | `""` | 参照包即空串 |
| `overrides` | `overrides` | 固定目录名 |
| `image` | `profileImage/beloong_logo.png` | 固定资产（构建时校验 sha256） |
| `minecraft.version` | `1.21.1` | **取自参照 1.4**，升级 MC 时改配置 |
| `minecraft.modLoaders` | `[{id: "neoforge-21.1.248", primary: true}]` | **取自参照 1.4** |
| `files` | `[{projectID, fileID, required: true, isLocked: false}]` | §5 解析，按 (projectID, fileID) 去重 |

**`files[]` 顺序 = cf_map 顺序（= 参照包顺序）**，packwiz 新解析出的条目追加在尾部。
参照包 `manifest.files` 与 cf_map 条目顺序逐条一致，因此不再按 ID 排序——排序会打乱
与参照包的对拍。

`minecraft.*` 是唯一硬编码在配置里的游戏侧事实：参照包是 1.21.1 + NeoForge 21.1.248，
版本演进（1.21.2 / 新 loader）时改 `import_rules.json`，代码无需改动。

---

## 5. 解析链（零 key）

对 `mods/` 的每个文件：

1. **规范化文件名**：剥装饰前缀 `^\[[^\]]*\]\s*`、`^【[^】]*】\s*`，再剥尾部
   `.disabled`；`记得删*` 开头的 jar 由 `mods.exclude_jar_prefixes` 声明，**整条排除**
   （维护者标注的待删文件，参照包不含）。
2. **`*.disabled`**（PCL DLC 开关）→ 不参与任何解析，原样进
   `overrides/mods/<原文件名含 .disabled>`。
3. **cf_map 命中**：canonical 名与 cf_map（`target=mods`）条目同名**且**仓库 jar 的
   sha1 等于条目 sha1 → 进 `files[]`，直接用条目的 project_id / file_id。
   名字对不上时退回**纯 sha1** 匹配（cf_map mods 的 sha1 全唯一；实测 202 命中里
   201 走 name+sha1、1 条靠 sha1 兜底——该 cf_map 条目的 `cf_filename` 自身带方括号
   前缀，规范化后对不上）。
4. **packwiz detect**（只对剩下的候选）：把未命中 jar 硬链进临时 packwiz 包，
   `packwiz curseforge detect` 用**内置 key** 算 murmur2 指纹并查 CurseForge，命中
   即写 `.pw.toml`（filename / project-id / file-id / sha1）并删除已匹配 jar（只在临时
   副本里跑）。命中项追加进 `files[]`。候选为空时 detect 会报
   `invalid response status: 400`，代码提前判空跳过。
5. **未命中**（私有 mod）→ 原样进 `overrides/mods/<原文件名含前缀>`。

**容错**：packwiz 失败 / 限流 → WARN 并继续，未解析 jar 全走 `overrides`，不算构建
失败。全程零用户 key、零 secret。

1.4 实测链路计数：`mods/` 232 文件 = 227 `.jar` + 5 `.disabled`；排除 4 个「记得删」
（2 个 `.jar` + 2 个 `.jar.disabled`）→ 候选 jar 225；cf_map 命中 202；packwiz detect
23 个候选命中 15；剩下 8 个私有 jar 落 `overrides/mods/`（另有 3 个 DLC `.disabled`
同处）。

### shaderpacks / resourcepacks

* `shaderpacks/*.zip`：文件名 + sha1 命中 cf_map（`target=shaderpacks`）→ `files[]`；
  未命中 → `overrides/shaderpacks/`。当前 8 个全部命中。
* `resourcepacks/`：仓库当前无该目录；cf_map（`target=resourcepacks`）3 条作为
  **静态下载条目**直接进 `files[]`。若仓库日后出现 `resourcepacks/`，工具打 WARN 说明
  当前按 cf_map 静态条目处理。

### modlist.html

`<ul><li><a href="{href}">{display} (by {author})</a></li>…</ul>`（UTF-8 BOM + CRLF），
与 `files[]` 同序同条数。元数据来源优先级：

1. cf_map 条目自带的 `display` / `author` / `href`；
2. 新解析条目先在同名 cf_map 里找（版本漂移场景：同 mod 换了 file id）；
3. 都没有则查公开的 `https://api.cfwidget.com/{project_id}`（无 key，需带 UA）；
   超时 / 失败不致命，`href` 留空并汇总 WARN。

---

## 6. cf_map.json（种子映射库）

`tools/modpack/cf_map.json`（≈86 KB，225 条：214 mods + 8 shaderpacks +
3 resourcepacks）是「mod 文件 → CurseForge 项目/文件」的种子表，头部带
`mc=1.21.1`、`loader_id=neoforge-21.1.248`。条目字段：
`target / cf_filename / sha1 / project_id / file_id / slug / href / display /
author / repo_check`。

**来源与再生方法**：

1. 用 packwiz 直接吃参照包，得到全部可解析条目的 pw.toml 元数据：

   ```bash
   packwiz init -y --name tmp --author "" --version 1 \
       --mc-version 1.21.1 --modloader neoforge --neoforge-version 21.1.248
   packwiz curseforge import /path/to/import14.zip
   ```

2. 把 pw.toml 里的 `filename` / `download.hash` / `update.curseforge.project-id` /
   `file-id` 连同 slug 整理成条目；
3. 与仓库 `mods/`、`shaderpacks/` 的 sha1 交叉核验，写入 `repo_check`
   （`matched` / `absent` / `mismatch`）。本次核验：210 matched / 15 absent /
   0 mismatch（absent = 仓库已升级到新版本的 12 个 mod + 参照包含有而仓库没有的条目）。

**维护策略**：仓库演进后**不需要手工更新 cf_map**。sha1 对不上的条目自然落空，这些
jar 自动交给 packwiz detect 重新解析（新 file id 追加进 `files[]`），detect 也未命中就
进 `overrides/mods/`。cf_map 只影响「顺序」和「少一次网络请求」。

---

## 7. packwiz 二进制

| 项 | 值 |
| --- | --- |
| 路径 | `tools/modpack/bin/packwiz`（随仓库提交，git index 模式 **100755**，全新 checkout 直接可执行） |
| 平台 | Linux x86-64，12,288,184 B |
| sha256 | `9e87d4d1594ce6fe5a22af6c404113e6b1487caaeba15e6a8499db30b68bd6f0` |
| 来源 | GitHub Actions artifact 11862823634（run 38494029406） |

构建时校验 sha256，不一致只 WARN（防止二进制被无声替换）；缺失或不可执行则直接报错
退出。CI **不外链下载**该二进制，也**不需要额外的 chmod 步骤**——可执行位随 git 提交
（`git ls-files -s tools/modpack/bin/packwiz` 显示 `100755`）。`selftest` 会打印其实际
sha256，便于人工比对。

---

## 8. overrides 白名单与排除

`import_rules.json → import_pack.override_whitelist` 定义哪些 tracked 内容进 `overrides/`：

| 仓库路径 | 类型 |
| --- | --- |
| `config/` `kubejs/` `template/` `hotai/` `ldlib2/` | 目录 |
| `options.txt` | 文件 |
| `CustomSkinLoader/CustomSkinLoader.json` | 文件（仓库 gitignored，缺则 WARN） |

参照包 1.4 的 overrides 树正是这 7 项。`mods/` 由 §5 单独处理，不受白名单支配。

排除规则（`import_rules.json → instance`，与参照包勘察结论一致）：

* **junk_dirs**：`logs` `.mixin.out` `local` `downloads` `dynamic-resource-pack-cache`
  `xaero` `fancymenu_data` `saves` `patchouli_books` `moonlight-global-datapacks`
  `crash-reports` `screenshots` `.connector` `kubejs/probe` `kubejs/exported`
  `config/jei/world` `config/accountsx`
* **junk_files**：`servers.dat` `patchouli_data.json` `defaultoptions.journal.json`
  `usercache.json` `usernamecache.json`
* **junk_globs**：`mods/*.old` `mods/*.jar.old` `mods/*.bak` `template*/playerdata` `template*/stats`
* **excluded_from_base**（运行时产物 / 自释放）：`tlm_custom_pack`、
  `data/serilum/translations`、`CustomSkinLoader/Core`、
  `defaultconfigs/ftbessentials-server.snbt`

`mods/*.disabled` **不是**垃圾：PCL2 用 `.disabled` 后缀实现 DLC 可选模组开关，仓库的
3 个非「记得删」`.disabled` 随包分发（原样进 `overrides/mods/`），「记得删」前缀的
`.disabled` 按 §5 排除。

---

## 9. verify 口径

`verify-import` 的校验点：

| # | 检查 | 判定 |
| --- | --- | --- |
| ① | manifest 结构对拍 | 字段集合 / 类型 / `manifestType` / `manifestVersion` / `overrides` / `image` / `name` / `minecraft.version` / `modLoaders` 必须与参照（或规则）一致；`files` 差异**只统计不判 fail**：相同 / 仅产物（新增） / 仅参照（减少），按「版本演进」归类 |
| ② | `files` 唯一性 | `files` 出现重复 `(projectID, fileID)` = **FAIL** |
| ③ | files 与 modlist 一致 | **`files[]` 条数 != `modlist.html` li 条数** = **FAIL** |
| ④ | overrides 对拍 | 垃圾出现在产物 = **FAIL**（必须 0）；`overrides/` 下出现参照没有的顶层结构 = **FAIL**（必须 0）；其余内容层差异按 相同 / 改大小 / 仅参照 / 仅仓库 归类（main 演进导致，不判 fail） |
| ⑤ | 哈希 | `--reference`：产物与参照中**同名同大小**的 overrides 文件随机抽 200 个比 sha256，任一不一致 = **FAIL**；`--self-check`：`overrides/` 与仓库 tracked 文件**全量**逐文件比 sha256（不按大小过滤、不抽样），任一不一致 = **FAIL** |
| ⑥ | mods 归属 | `overrides/mods/` 里既不在 `files[]` 命中集合、也不在仓库 `mods/` 的文件 = **FAIL**（结构差异）；归属白名单另含「仓库 tracked 且 `shaderpacks/` 开头」的路径（builder 把未命中 cf_map 的光影回退进 `overrides/shaderpacks/`，属合法产物） |
| ⑦ | sidecar 三验 | 见 §9.1。`--self-check` 下 sidecar 缺失或任一验不过 = **FAIL**；`--reference` 下 sidecar 缺失跳过（不改变旧行为） |

`--self-check`（CI 无参照包）保证清单：

1. 垃圾 = 0；
2. `overrides/` 与仓库白名单逐条对拍（多 / 少 / 改大小），`size_changed` 仅作指标不判 fail；
3. `overrides/` 与仓库 tracked 文件**全量** sha256 比对（`sha256 self-check-full`）——
   一个字节被改的文件必然被抓出，不再依赖「同名同大小」抽样；
4. `files[]` + `overrides/mods/` 覆盖仓库 `mods/` 全部文件且无交集；
5. sidecar 三验（§9.1）通过。

### 9.1 构建 sidecar（`<zip名>.buildinfo.json`）

`build-import` 在 zip **旁边**写一份 sidecar（**不进 zip**，导入器不可见），供
`--self-check` 强制「缺失 mod」类问题：

```json
{
  "tool_version": 3,
  "mc_version": "1.21.1",
  "loader_id": "neoforge-21.1.248",
  "version": "1.4",
  "files": [{"jar": "mods/xxx.jar", "canonical": "xxx.jar",
             "project_id": 123, "file_id": 456, "how": "name+sha1"}],
  "overrides_mods": ["mods/foo.jar", "mods/[DLC] bar.jar.disabled"],
  "excluded": ["mods/记得删 baz.jar"]
}
```

verify 的三验：

| # | 检查 | 失败即 |
| --- | --- | --- |
| ① | 仓库 tracked `mods/`（含 `.disabled`）规范化名必须 ∈ `files[].jar` ∪ `overrides_mods` ∪ `excluded` | **FAIL**（缺 mod 静默漏过） |
| ② | `sidecar.files` 的 `(project_id, file_id)` 集合 == `manifest.files` 集合 | **FAIL** |
| ③ | `sidecar.overrides_mods` == 包内 `overrides/mods/` 文件名集合 | **FAIL** |

sidecar 与 zip 必须成对保存（CI artifact 两个都传）；改名/搬动 zip 时把 sidecar 一起带
走即可，`--buildinfo` 可显式指定路径。

报告：stdout 人类可读摘要 + `--report` 指定的 JSON（`verdict`、各项计数、WARN 清单）。

---

## 10. 本地验收（1.4，对照 durable 参照包）

参照：`『化龍』导入包-1.4.zip`（231,832,023B，3,704 条目）。

| 场景 | 结果 |
| --- | --- |
| `selftest` | PASS（cf_map 225 条、唯一 (projectID,fileID) 225；文件名规范化 6 例；packwiz sha256 匹配；端到端场景 3 例：光影回退 PASS / 缺 mod FAIL / 截断 config FAIL） |
| `build-import --version 1.4` | 232.26 MB / 3,793 条目 / 2,802 文件，23.7 s；`files` 228（cf_map 213 + packwiz 15）；`overrides/mods` 11；modlist 228 项；sidecar `files` 228 / `overrides_mods` 11 / `excluded` 4 |
| `verify-import --reference import14.zip` | **PASS** exit 0：垃圾 0 / 结构缺失 0 / 无法归属 0；sha256 抽样 200 不一致 0；`files` 相同 213 · 新增 15 · 减少 12；modlist 228 项 `files` 一致 ✓；sidecar 三验 232/232 覆盖、228==228、11==11 |
| `verify-import --self-check` | **PASS** exit 0：全量 sha256 比对 2,799 文件不一致 0；sidecar 三验通过 |

`files` 与参照的差集全部可由「main 演进」解释：减少的 12 个是仓库已升级版本的 mod
（旧 file id 不再适用），新增的 15 个是 packwiz 重新解析出的新 file id，工具按口径只
统计不判 fail。

本机 `CustomSkinLoader/CustomSkinLoader.json` 被 gitignore、未 tracked，因此不入包并
WARN（参照包含该文件，属内容层预期偏差）。

---

## 11. 与 CI 的衔接

后续工作流（`.github/workflows/`，另一张卡负责）按此约定调用：

```bash
python3 tools/modpack/import_build.py selftest
python3 tools/modpack/import_build.py build-import --repo . --ref HEAD --out dist/
python3 tools/modpack/import_build.py verify-import \
    --output "dist/『化龍』导入包-<ver>.zip" --repo . --ref HEAD \
    --self-check --report r.json
```

依赖：Python 3.11+、`git`、随仓库提交的 `packwiz`、可选的出网能力（packwiz 指纹查询 /
cfwidget 元数据）。离线环境用 `--no-detect`：构建完全可复现，只是未命中 cf_map 的 jar
全进 `overrides/mods/`（包更大，但仍可导入）。

`tools/modpack/assets/beloong_logo.png`（113,068B，sha256
`1a2e0111fb57ec0517d819084dd153d34739708a1cc41e3767aec76204d52749`）与
`tools/modpack/bin/packwiz`（12,288,184B，sha256
`9e87d4d1594ce6fe5a22af6c404113e6b1487caaeba15e6a8499db30b68bd6f0`）是本工具链
仅有的两个进 git 的二进制，构建 / 自测时都会校验哈希。
