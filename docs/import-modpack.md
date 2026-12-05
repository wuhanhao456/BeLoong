# BeLoong 导入包（CurseForge 格式）构建与校验

`tools/modpack/import_build.py` 从仓库当前 commit 生成 PCL2-CE 可直接双击导入的
**CurseForge 格式整合包**（参照作者发布的 `『化龍』导入包-1.4.zip`），并对产物做
结构 / 内容 / 哈希三级对拍。

```text
tools/modpack/
├── import_build.py                  # 唯一入口，纯标准库（Python ≥ 3.10），自包含
├── import_rules.json                # 全部规则参数化（版本 / 白名单 / 排除 / CF 接口）
└── assets/
    ├── beloong_logo.png             # 包图标，从参照包逐字节抽出（113,068B）
    └── modlist_fallback.html        # 参照包 modlist.html 快照（离线回退用）
```

工具**不依赖仓库其它脚本**（无 `import pack`、无共享模块），把三个文件拷走即可单独运行；
对仓库只做只读操作（`git ls-tree` / `git archive` / `git show`），不写工作树、不动 git 状态。

---

## 1. 为什么是「导入包」

PCL2-CE 判定导入包类型的源码在 `PCL.Launcher.Core/Modpack/Core.cs::_DetectModpackType`：

1. zip **根目录**直接有 `manifest.json`（没有顶层文件夹 → "rootless zip"），且内容含
   `addons` 字段/`manifestType=minecraftModpack` → **CurseForge 格式（type 0）**；
2. 解包后把 `overrides/` 的内容**原样拷进实例目录**（等价于游戏目录 `.minecraft/` 下一层）；
3. `manifest.json` 的 `files` 数组交给 CurseForge 下载器，按 `projectID` + `fileID`
   精确下载对应 jar 到 `mods/`。

因此「进 `files`」和「进 `overrides/mods/`」是两条互斥的模组投递路径：前者由 CF CDN
保证原版文件、后者携带只能在仓库里分发的私有 jar。作者原包正是这个口径：
225 个公开模组走 `files`，12 个私有 / DLC 文件走 `overrides/mods/`。

---

## 2. 包结构（与参照 1.4 对照）

| 包内路径 | 来源 | 参照 1.4 规模 | 说明 |
| --- | --- | --- | --- |
| `manifest.json` | 生成 | 25,865B | 见 §4 |
| `modlist.html` | 生成 / 回退 | 27,544B | CF API 元数据渲染；API 不可用时用 `assets/modlist_fallback.html` 并打 WARN |
| `profileImage/beloong_logo.png` | `assets/beloong_logo.png` | 113,068B | 逐字节固定，sha256 校验 |
| `overrides/config/` | 仓库 `config/` | 96.9MB / 833 文件 | 剔除 junk（§7） |
| `overrides/kubejs/` | 仓库 `kubejs/` | 38.4MB / 1,826 | 剔除 `probe` / `exported` |
| `overrides/template/` | 仓库 `template/` | 21.0MB / 20 | 剔除 `playerdata` / `stats` |
| `overrides/mods/` | 未命中 CF 的 jar + 全部 `*.disabled` | 107.6MB / 12 | 见 §5 |
| `overrides/options.txt` | 仓库 `options.txt` | 21,861B | |
| `overrides/ldlib2/` | 仓库 `ldlib2/` | 19,743B / 3 | |
| `overrides/hotai/` | 仓库 `hotai/` | 18,944B / 2 | |
| `overrides/CustomSkinLoader/CustomSkinLoader.json` | 仓库同名文件 | 1,976B | 仓库里被 gitignore，缺文件时 WARN 跳过 |

参照包**没有** `shaderpacks/`、`docs/`、仓库根 `BeLoong.jar`——它们是懒人包 / 开发侧内容，
不属于导入包口径；白名单外的 tracked 文件一律不进包，构建时以 WARN 列出（1.4 实测 10 个：
`BeLoong.jar`、`BeLoong.json` 与 8 个 shaderpack）。

---

## 3. 用法

```bash
# 1) 结构自测（murmur2 回归向量，秒级，CI 必跑）
python3 tools/modpack/import_build.py selftest

# 2) 构建（有 CURSEFORGE_API_KEY 时解析 CF 指纹）
python3 tools/modpack/import_build.py build-import \
    --repo . --version 1.4 --out "『化龍』导入包-1.4.zip"

# 3) 无密钥 / 纯结构模式：files=[]，全部 jar 落 overrides/mods/
python3 tools/modpack/import_build.py build-import --repo . --version 1.4 \
    --no-cf --out out.zip

# 4) 对拍参照包
python3 tools/modpack/import_build.py verify-import \
    --output out.zip --reference "『化龍』导入包-1.4.zip" --repo . \
    --report verify.json

# 5) CI 无参照包时的自检
python3 tools/modpack/import_build.py verify-import --output out.zip --repo . \
    --self-check --report verify-self.json
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--version <ver>` | 省略时从 `CHANGELOG.md` 取最新已发布版本（正则 `^## \[([^\]]+)\]`，跳过 `[Unreleased]`） |
| `--ref <ref>` | 取仓库内容的 git ref，默认 `HEAD` |
| `--no-cf` | 不算指纹、不调 API，`files=[]` |
| `--api-base <url>` | 覆盖 CF API 基址（代理 / 离线 mock 自测用；默认 `https://api.curseforge.com`） |
| `--report <json>` | verify 的机器可读报告 |
| `--sha-sample <n>` | verify 抽样哈希条数，默认取 `import_rules.json` 的 `sha256_sample`（200） |
| `--rules <path>` | 规则文件，默认同目录 `import_rules.json` |

退出码：`0` = PASS，`2` = FAIL（结构 / 垃圾 / 哈希任一项不合格）。

---

## 4. manifest.json 生成规则

字段与参照包完全对齐（键序也一致），取值全部来自 `import_rules.json` 的 `import_pack` 段：

| 字段 | 值 | 当前来源 |
| --- | --- | --- |
| `manifestType` | `minecraftModpack` | 常量（CF 规范） |
| `manifestVersion` | `1` | 常量 |
| `name` | `BeLoong <ver>` | `name_prefix` + 版本号 |
| `version` | `<ver>` | `--version` / CHANGELOG |
| `author` | `""` | 参照包即空串 |
| `overrides` | `overrides` | 固定目录名 |
| `image` | `profileImage/beloong_logo.png` | 固定资产 |
| `minecraft.version` | `1.21.1` | **取自参照 1.4**，升级 MC 时改配置 |
| `minecraft.modLoaders` | `[{id: "neoforge-21.1.248", primary: true}]` | **取自参照 1.4** |
| `files` | `[{projectID, fileID, required: true, isLocked: false}]` | §5 指纹解析，按 (projectID, fileID) 去重 |

`minecraft.*` 是唯一硬编码在配置里的游戏侧事实：参照包是 1.21.1 + NeoForge 21.1.248，
版本演进（1.21.2 / 新 loader）时改 `import_rules.json`，代码无需改动。

---

## 5. CurseForge 指纹 → files 列表

**指纹算法**（CF 官方客户端 / `modrinth` 之外的 packwiz 等实现同款）：

1. 读 jar 字节，**删除**所有 `0x09 / 0x0A / 0x0D / 0x20`（tab、LF、CR、空格）字节；
2. 对剩余字节做 MurmurHash2，`seed = 1`，结果按**无符号 32 位**取。

```text
fingerprint = murmur2(jar_bytes.replace(b"\t\n\r ", b""), seed=1) & 0xFFFFFFFF
```

回归向量（`selftest` 固化，防止实现漂移）：

| 输入 | 期望值 |
| --- | --- |
| `""` | `0x5BD15E36` |
| `"hello"` | `0xA631918E` |
| `"abc"` | `0x60A4FCC1` |
| `b"a b\tc\nd\re"` 去空白后等同 `b"abcde"` | 与上一条一致 |

端到端校验过一次真值：`lithostitched-1.7.13-neoforge-21.1.jar`
（projectID 936015 / fileID 8378498）本工具算得 `1246622412`，CF 文件 API 返回的
`fileFingerprint` 同为 `1246622412`。

**批量查询**：`POST https://api.curseforge.com/v1/fingerprints`，
body `{"fingerprints": [...]}`，单批 ≤ **128** 个（配置 `fingerprint_batch`），
`x-api-key: $CURSEFORGE_API_KEY`。响应
`data.exactMatches[{id, file:{modId, id, fileName, ...}}]` 即精确命中。

**归属规则**：

| jar 形态 | 去向 |
| --- | --- |
| 指纹精确命中 CF | `manifest.files` 增加 `{projectID: file.modId, fileID: file.id, required: true, isLocked: false}`，jar **不**写进 zip |
| 未命中（私有 mod） | 原样 `overrides/mods/<原名>` |
| `*.disabled`（PCL DLC 开关） | 一律 `overrides/mods/<原名>`，**不**参与指纹 |

命中后校验：构建时抽 3 个命中项，用 `GET /v1/mods/{projectID}` + 文件信息比对 CF 显示名
与仓库 jar 文件名，不一致即 WARN（防止 projectID 误命中）。

`files` 与 `overrides/mods/` 共同覆盖 `mods/` 的全部 232 个文件，无遗漏、无重复。

---

## 6. CURSEFORGE_API_KEY

1. 访问 <https://console.curseforge.com/>（CurseForge for Studios 控制台）用 CurseForge
   账号登录；
2. 左侧 **API Keys** → 生成/复制 **CurseForge Core API Key**（免费，个人用途即可；无需
   等待审核的只有 Core 这一把）；
3. 本地写入环境变量，**不要**提交到仓库：

   ```bash
   export CURSEFORGE_API_KEY='$2a$10$...'
   ```

4. CI 里配成仓库 secret（fork 仓库设置）：

   ```bash
   gh secret set CURSEFORGE_API_KEY --repo wuhanhao456/BeLoong
   # 或 GitHub → Settings → Secrets and variables → Actions → New repository secret
   ```

   workflow 内以 `env: CURSEFORGE_API_KEY: ${{ secrets.CURSEFORGE_API_KEY }}` 注入，
   不 echo、不写文件。

**`--no-cf` 语义**：完全不联网、不算指纹，`files=[]`，所有 jar 进 `overrides/mods/`。
产物仍是**合法可导入**的 CF 包（PCL 照常解包），只是失去了「走 CF CDN 下载」的能力，
summary 与 `verify` 报告会明确标注 `files 列表未解析`。CI 无密钥时用它跑结构回归。

> 未设密钥但忘了 `--no-cf`：工具会打 WARN 并自动降级为 `--no-cf`，不会静默产出一个
> 「看起来初始化过了」的坏包。

---

## 7. overrides 白名单与排除

`import_rules.json → import_pack.override_whitelist` 定义哪些 tracked 内容进 `overrides/`：

| 仓库路径 | 类型 |
| --- | --- |
| `config/` `kubejs/` `template/` `hotai/` `ldlib2/` | 目录 |
| `options.txt` | 文件 |
| `CustomSkinLoader/CustomSkinLoader.json` | 文件（仓库 gitignored，缺则 WARN） |

`mods/` 由 §5 的指纹规则单独处理，不受白名单支配。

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

`mods/*.disabled` **不是**垃圾：PCL2 用 `.disabled` 后缀实现 DLC 可选模组开关，
参照包的 3 个 DLC 与仓库的 5 个 `.disabled` 都要随包分发。

---

## 8. verify 口径

`verify-import` 四项检查：

| # | 检查 | 判定 |
| --- | --- | --- |
| ① | manifest 结构对拍 | 字段集合 / 类型 / `manifestType` / `manifestVersion` / `overrides` / `image` / `name` / `minecraft.version` / `modLoaders` 必须与参照（或规则）一致；`files` 差异**只统计不判 fail**：命中 / 仅产物（新增） / 仅参照（减少），并按「版本演进」归类 |
| ② | overrides 对拍 | 垃圾出现在产物 = **FAIL**（必须 0）；`overrides/` 下出现参照没有的顶层结构 = **FAIL**（必须 0）；其余内容层差异按 相同 / 改大小 / 仅参照 / 仅仓库 归类（main 演进导致，不判 fail） |
| ③ | 抽样哈希 | 产物与参照中**同名同大小**的 overrides 文件随机抽 200 个比 sha256，任一不一致 = **FAIL** |
| ④ | mods 归属 | `overrides/mods/` 里既不在 CF 命中集合、也不在仓库 `mods/` 的文件 = **FAIL**（结构差异） |

`--self-check`（CI 无参照包）：不做 ①③ 的参照侧比对，改为——垃圾 = 0、
`overrides/` 与仓库白名单逐条对拍（多/少/改大小）、`files` + `overrides/mods` 覆盖仓库
`mods/` 全部文件且无交集、抽样 200 哈希与仓库一致。

报告：stdout 人类可读摘要 + `--report` 指定的 JSON（`verdict`、各项计数、WARN 清单）。

---

## 9. 本地验收（1.4，对照 durable 参照包）

参照：`『化龍』导入包-1.4.zip`（231,832,023B，3,704 条目，解压 264,106,149B）。

| 场景 | 结果 |
| --- | --- |
| `selftest` | PASS（4 组 murmur2 向量） |
| `--no-cf` 构建 | 931.43MB / 4,014 条目 / 3,023 文件，46.9s；overrides 内容层 2,788 + `overrides/mods` 232；`files` 0 |
| `--no-cf` → `verify-import --reference` | **PASS** exit 0：垃圾 0 / 结构缺失 0 / 无法归属 0；sha256 抽样 200 不一致 0；内容层 相同 1,419 · 改大小 1,250 · 仅参照 29 · 仅仓库 351；`files` 相同 0 · 减少 225（`--no-cf` 单独标注）；modlist 225 项 slug 相同 214 |
| 真模式（离线 mock CF API，DB 来自 CF 官方指纹） | 227 jar 指纹 128.5s；**命中 202/227**，`files` 202，未命中 25 + 5 `.disabled` = `overrides/mods` 30；293.39MB / 3,812 条目；命中校验 3/3 名字一致 |
| 真模式产物 → `verify-import --reference` | **PASS** exit 0：`files` 相同 202 · 减少 23；垃圾 0 / 结构缺失 0 / 无法归属 0；sha256 0 不一致 |
| `--self-check` | **PASS**：内容层 3,020 相同、0 改大小、0 仅参照、0 仅仓库；mods 覆盖 232/232；抽样 0 不一致 |

参照包 225 项 `files` 与产出的差异全部可由「main 演进」解释（仓库 mods 已更新到
beloong 0.10.1、部分模组换成 CF 可识别的构建），工具按口径只统计不判 fail。

---

## 10. 与 CI 的衔接

后续工作流（`.github/workflows/`，另一张卡负责）按此约定调用：

```bash
python3 tools/modpack/import_build.py selftest
python3 tools/modpack/import_build.py build-import --repo . --out "$ZIP"   # 有 secret 用真模式
python3 tools/modpack/import_build.py verify-import --output "$ZIP" --repo . --self-check --report r.json
```

`tools/modpack/assets/beloong_logo.png` 是本工具链唯一允许进 git 的二进制（113,068B，
sha256 `1a2e0111fb57ec0517d819084dd153d34739708a1cc41e3767aec76204d52749`），
CI 与构建时会校验其哈希。
