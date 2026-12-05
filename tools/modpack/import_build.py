#!/usr/bin/env python3
"""BeLoong（化龍）CurseForge『导入包』构建与校验工具。

子命令
------
build-import   仓库 tracked 内容 + packwiz 指纹解析 → 『化龍』导入包-<ver>.zip
verify-import  导入包与参照包 / 仓库对拍，出 JSON 报告（--self-check 无参照包模式）
selftest       cf_map / 文件名规范化 / packwiz 二进制自检

导入包结构（PCL2-CE `_DetectModpackType` 判定：zip 根有 manifest.json 且
manifestType=minecraftModpack → CurseForge type 0；PCL 解包后把 overrides/ 拷进
实例目录，files 按 projectID/fileID 下载）：

    manifest.json                      CF 清单（name/version/minecraft/files/…）
    <zip名>.buildinfo.json             构建 sidecar（zip 旁，不进 zip）：覆盖率自检用
    modlist.html                       人类可读模组清单（CF 项目链接）
    profileImage/beloong_logo.png      包图标（静态资产，逐字节固定）
    overrides/…                        白名单内容层（config/kubejs/template/hotai/ldlib2/options.txt）
    overrides/mods/…                   未命中 CF 的 jar + 全部 .disabled

解析链（零用户 key、零 secret）
------------------------------
1. `tools/modpack/cf_map.json`：与 1.4 参照导入包同序的 CF 项目清单（含
   project_id/file_id/sha1/display/author/href）。mods/ 每个 jar 先剥掉发布前缀
   （`[xxx] `、`【xxx】 `、规则里的排除前缀）得 canonical 名：
     * canonical 名命中且 sha1 相等 → 直接取该条目进 files[]；
     * canonical 名不中但 sha1 命中（cf_filename 自带方括号前缀等）→ 同样进 files[]；
     * 命中排除前缀（`记得删`）→ 直接丢弃；
     * 名字相近但 sha1 不等（版本漂移）→ 不进 files，交给第 2 步。
2. packwiz：未命中的 jar 硬链进临时 packwiz 包，`packwiz curseforge detect`
   （自带 key，无需任何配置/环境变量）按 murmur2 指纹查 CF → 命中项生成
   `<slug>.pw.toml`（project-id/file-id/hash），据此追加 files[]（排在 cf_map
   条目之后）；仍未命中 → overrides/mods/ 原样入包。
   指纹接口不可用/限流 → 只告警，未解析 jar 全部走 overrides，不算失败。
3. shaderpacks/：cf_filename 完全一致且 sha1 相等 → files[]；否则 overrides/shaderpacks/。
4. resourcepacks/：仓库无该目录（1.4 参照即如此）→ cf_map 里 3 条静态进 files[]。

modlist.html 的 display/author/href：先查 cf_map（同项目 / 同名），查不到再调
cfwidget.com 公开接口（无 key）补；超时/失败不致命，href 留空。

设计约束
--------
* 纯标准库，Python >= 3.10；**不依赖仓库其它脚本**（自包含：git/zip/版本号辅助函数就地实现）。
* 规则全部来自同目录 import_rules.json（`import_pack` 段 + 内容/垃圾清单），
  当前 mc/loader 取参照包 1.4 的值。
* 只读仓库（git ls-tree / git archive / git cat-file），不做 git 写操作。
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from fnmatch import fnmatch
from pathlib import Path

TOOL_VERSION = 3
CHUNK = 1 << 20
VER_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]*")

# 发布者加在 jar 名前的装饰前缀（`[对话框] `、`【优化】 `），解析前先剥掉
DECOR_PREFIX_RES = (re.compile(r"^\[[^\]]*\]\s*"), re.compile(r"^【[^】]*】\s*"))

# 固定时间戳 / 权限位：让产出的 zip 可复现（同样输入 → 同样字节）
ZIP_TIMESTAMP = (2024, 8, 8, 0, 0, 0)
ZIP_FILE_ATTR = 0o644 << 16
ZIP_DIR_ATTR = (0o40755 << 16) | 0x10
DEFAULT_RULES = Path(__file__).resolve().with_name("import_rules.json")


# ---------------------------------------------------------------------------
# 通用辅助（自包含，不依赖其它脚本）
# ---------------------------------------------------------------------------

def log(msg: str = "") -> None:
    print(msg, flush=True)


def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def sha1_file(path: str | os.PathLike) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.2f}{unit}"
        n /= 1000.0
    return f"{n:.2f}TB"


class Rules:
    """import_rules.json 的薄封装（顶层段按 key 取）。"""

    def __init__(self, data: dict, path: Path):
        self.data = data
        self.path = path

    @classmethod
    def load(cls, path: str | os.PathLike | None) -> "Rules":
        p = Path(path) if path else DEFAULT_RULES
        with open(p, "r", encoding="utf-8") as fh:
            return cls(json.load(fh), p)

    def __getitem__(self, key):
        return self.data[key]


def git(repo: Path, *args: str, binary: bool = False):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败: {proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace")


def resolve_repo(repo_arg: str) -> Path:
    p = Path(repo_arg).resolve()
    try:
        top = git(p, "rev-parse", "--show-toplevel").strip()
    except SystemExit:
        raise SystemExit(f"{p} 不是 git 仓库")
    return Path(top)


def git_ls_tree(repo: Path, ref: str) -> dict[str, int]:
    """返回 {tracked 路径: 字节大小}（只看 blob）。"""
    out = git(repo, "ls-tree", "-r", "-l", "-z", ref, binary=True)
    assert isinstance(out, bytes)
    result = {}
    for item in out.split(b"\0"):
        if not item:
            continue
        meta, path = item.split(b"\t", 1)
        mode, typ, sha, size = meta.split()
        if typ != b"blob":
            continue
        result[path.decode("utf-8")] = int(size)
    return result


def export_repo(repo: Path, ref: str, dest: Path) -> None:
    """用 `git archive` 把 <ref> 的 tracked 内容解到 dest（只读，不碰工作树）。"""
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", ref],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|*") as tf:
            try:
                tf.extractall(dest, filter="data")
            except TypeError:  # Python 3.10/3.11 没有 filter 参数
                tf.extractall(dest)
    finally:
        stderr = proc.stderr.read() if proc.stderr else b""
        rc = proc.wait()
    if rc != 0:
        raise SystemExit(f"git archive {ref} 失败: {stderr.decode('utf-8', 'replace')}")


def detect_version(repo: Path, rules: Rules, ref: str) -> str:
    """从 CHANGELOG 取最新版本号（跳过 Unreleased）。"""
    vcfg = rules["version"]
    text = git(repo, "show", f"{ref}:{vcfg['changelog']}")
    pattern = re.compile(vcfg["changelog_regex"], re.MULTILINE)
    skip = {s.lower() for s in vcfg["skip_tags"]}
    for m in pattern.finditer(text):
        tag = m.group(1).strip()
        if tag.lower() in skip:
            continue
        return tag
    raise SystemExit(f"未能从 {vcfg['changelog']} 解析版本号")


def _glob_contains(rel: str, glob: str) -> bool:
    """rel 命中 glob，或 rel 位于命中 glob 的某个上级目录之下。"""
    if fnmatch(rel, glob):
        return True
    parts = rel.split("/")
    for i in range(1, len(parts)):
        if fnmatch("/".join(parts[:i]), glob):
            return True
    return False


def write_zip_from_tree(root: Path, out_zip: Path, compresslevel: int) -> tuple[int, int, int]:
    """把目录树写成可复现 zip（固定时间戳、目录项 STORED、条目排序）。"""
    entries: list[tuple[str, Path | None]] = []
    for base, dirs, files in os.walk(root):
        rel_base = Path(base).relative_to(root).as_posix()
        prefix = "" if rel_base == "." else rel_base + "/"
        dirs.sort()
        files.sort()
        for d in dirs:
            entries.append((prefix + d + "/", None))
        for f in files:
            entries.append((prefix + f, Path(base) / f))
    entries.sort(key=lambda e: e[0])
    part = out_zip.with_name(out_zip.name + ".part")
    total_bytes = 0
    nfiles = 0
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=compresslevel, allowZip64=True) as zo:
        for arcname, src in entries:
            zi = zipfile.ZipInfo(arcname, date_time=ZIP_TIMESTAMP)
            zi.create_system = 3
            if src is None:
                zi.external_attr = ZIP_DIR_ATTR
                zi.compress_type = zipfile.ZIP_STORED
                zo.writestr(zi, b"")
            else:
                zi.external_attr = ZIP_FILE_ATTR
                zi.compress_type = zipfile.ZIP_DEFLATED
                data = src.read_bytes()
                total_bytes += len(data)
                nfiles += 1
                zo.writestr(zi, data)
    os.replace(part, out_zip)
    return len(entries), nfiles, total_bytes


# ---------------------------------------------------------------------------
# 文件名规范化
# ---------------------------------------------------------------------------

def strip_decor_prefixes(name: str) -> str:
    """反复剥掉 `[xxx] ` / `【xxx】 ` 之类的发布者装饰前缀。"""
    out = name
    changed = True
    while changed:
        changed = False
        for rx in DECOR_PREFIX_RES:
            m = rx.match(out)
            if m and m.end() > 0:
                out = out[m.end():]
                changed = True
    return out


def canonical_jar_name(name: str, exclude_prefixes: tuple[str, ...] = ()) -> str:
    """仓库 jar 文件名 → canonical 名（剥装饰前缀、去掉 `记得删` 之类标记前缀）。"""
    out = strip_decor_prefixes(name)
    for pre in exclude_prefixes:
        if pre and out.startswith(pre):
            out = out[len(pre):].lstrip()
            out = strip_decor_prefixes(out)
    if out.endswith(DISABLED_SUFFIX):
        out = out[:-len(DISABLED_SUFFIX)]
    return out


def is_removed_jar(name: str, exclude_prefixes: tuple[str, ...] = ()) -> bool:
    """`记得删 xxx.jar`：玩家自留目录里的“记得删掉”标记，不进包。"""
    return any(pre and name.startswith(pre) for pre in exclude_prefixes)


DISABLED_SUFFIX = ".disabled"


def mod_entry_key(path: str) -> str:
    """mods/ 文件的覆盖率比较键：canonical 名 + disabled 标记。

    overrides 侧与仓库侧都用同一函数，保证「同名 .jar / .jar.disabled」不会被混为一谈。
    """
    base = Path(path).name
    disabled = base.endswith(DISABLED_SUFFIX)
    canon = canonical_jar_name(base)
    return canon + ("|disabled" if disabled else "|jar")


# ---------------------------------------------------------------------------
# cf_map.json
# ---------------------------------------------------------------------------

class CFMap:
    """参照导入包同序的 CF 项目清单（种子库）。"""

    def __init__(self, data: dict, path: Path):
        self.path = Path(path)
        self.mc_version = data.get("mc_version")
        self.loader_id = data.get("loader_id")
        self.source = data.get("source")
        self.entries: list[dict] = list(data.get("entries") or [])
        if not self.entries:
            raise SystemExit(f"cf_map 为空: {self.path}")
        self._index = {id(e): i for i, e in enumerate(self.entries)}
        self.by_target: dict[str, list[dict]] = {}
        self.by_name: dict[str, dict[str, dict]] = {}
        self.by_sha1: dict[str, dict[str, dict]] = {}
        self.by_project: dict[int, dict] = {}
        for e in self.entries:
            target = e.get("target") or "mods"
            self.by_target.setdefault(target, []).append(e)
            if e.get("cf_filename"):
                self.by_name.setdefault(target, {})[e["cf_filename"]] = e
            if e.get("sha1"):
                self.by_sha1.setdefault(target, {})[e["sha1"].lower()] = e
            pid = e.get("project_id")
            if pid is not None:
                self.by_project.setdefault(int(pid), e)

    @classmethod
    def load(cls, path: str | os.PathLike) -> "CFMap":
        p = Path(path)
        if not p.is_file():
            raise SystemExit(f"cf_map 不存在: {p}")
        with open(p, "r", encoding="utf-8") as fh:
            return cls(json.load(fh), p)

    def index_of(self, entry: dict) -> int:
        return self._index[id(entry)]

    def entries_for(self, target: str) -> list[dict]:
        return self.by_target.get(target, [])

    def lookup_name(self, target: str, name: str) -> dict | None:
        return self.by_name.get(target, {}).get(name)

    def lookup_sha1(self, target: str, sha1: str) -> dict | None:
        return self.by_sha1.get(target, {}).get((sha1 or "").lower())

    def lookup_project(self, project_id: int) -> dict | None:
        return self.by_project.get(int(project_id))

    def match_jar(self, target: str, canonical_name: str, sha1: str) -> tuple[dict | None, str | None]:
        """canonical 名 + sha1 → 条目；名字不中时退回 sha1 命中。"""
        entry = self.lookup_name(target, canonical_name)
        if entry is not None and (entry.get("sha1") or "").lower() == sha1.lower():
            return entry, "name+sha1"
        entry = self.lookup_sha1(target, sha1)
        if entry is not None:
            return entry, "sha1"
        return None, None


# ---------------------------------------------------------------------------
# packwiz 指纹解析
# ---------------------------------------------------------------------------

def parse_pw_toml(text: str) -> dict:
    """解析 packwiz 生成的 .pw.toml（只需 project-id/file-id/filename/hash/name）。"""

    def grab(pattern: str) -> str | None:
        m = re.search(pattern, text, re.MULTILINE)
        return m.group(1) if m else None

    project_id = grab(r'^project-id\s*=\s*"?(\d+)"?')
    file_id = grab(r'^file-id\s*=\s*"?(\d+)"?')
    return {
        "name": grab(r'^name\s*=\s*"([^"]*)"'),
        "filename": grab(r'^filename\s*=\s*"([^"]*)"'),
        "sha1": (grab(r'^hash\s*=\s*"?([0-9a-fA-F]{40})"?') or "").lower() or None,
        "project_id": int(project_id) if project_id else None,
        "file_id": int(file_id) if file_id else None,
    }


class Packwiz:
    """临时 packwiz 包 + `curseforge detect`（内嵌 key，零配置）。"""

    def __init__(self, bin_path: Path, workdir: Path, mc_version: str,
                 loader_id: str, timeout: int = 900):
        self.bin = Path(bin_path)
        self.workdir = Path(workdir)
        self.pack_dir = self.workdir / "pack"
        self.conf_dir = self.workdir / "conf"
        self.mod_dir = self.pack_dir / "mods"
        self.mc_version = mc_version
        self.loader_id = loader_id
        self.timeout = int(timeout)

    # -- 内部 ------------------------------------------------------------
    def _loader_args(self, loader_id: str) -> list[str]:
        loader, _, ver = loader_id.partition("-")
        if not loader or not ver:
            raise SystemExit(f"loader_id 格式应为 <loader>-<version>: {loader_id!r}")
        return ["--mc-version", self.mc_version, "--modloader", loader,
                f"--{loader}-version", ver]

    def _argv(self, *args: str) -> list[str]:
        return [str(self.bin),
                "--config", str(self.conf_dir / "packwiz.toml"),
                "--cache", str(self.conf_dir / "cache"), *args]

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(self._argv(*args), cwd=str(self.pack_dir),
                              capture_output=True, text=True, timeout=self.timeout)

    # -- 对外 ------------------------------------------------------------
    def detect(self, jars: dict[str, Path]) -> tuple[dict[str, dict], str]:
        """jars: {jar 文件名: 本机路径} → ({jar 文件名: 命中信息}, 日志尾巴)。

        命中信息含 projectID/fileID/cfFileName/display（packwiz 的 name 字段）。
        """
        if not jars:
            return {}, ""
        self.pack_dir.mkdir(parents=True, exist_ok=True)
        self.conf_dir.mkdir(parents=True, exist_ok=True)
        self.mod_dir.mkdir(parents=True, exist_ok=True)
        init = self._run("init", "-y", "--name", "beloong-detect", "--author", "",
                         "--version", "0", *self._loader_args(self.loader_id))
        if init.returncode != 0:
            raise RuntimeError("packwiz init 失败: "
                               + ((init.stderr or init.stdout).strip()[:400]))
        srcs: dict[str, Path] = {}
        for name, src in jars.items():
            dst = self.mod_dir / name
            try:
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)
            srcs[name] = Path(src)
        proc = self._run("curseforge", "detect")
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode != 0:
            raise RuntimeError(f"packwiz curseforge detect 失败(rc={proc.returncode}): "
                               + output[-400:])
        hits: dict[str, dict] = {}
        for toml_path in sorted(self.mod_dir.glob("*.pw.toml")):
            meta = parse_pw_toml(toml_path.read_text(encoding="utf-8", errors="replace"))
            if meta.get("project_id") is None or meta.get("file_id") is None:
                continue
            name = meta.get("filename") or ""
            if name not in srcs and meta.get("sha1"):
                for cand, src in srcs.items():
                    if sha1_file(src) == meta["sha1"]:
                        name = cand
                        break
            if name not in srcs:
                continue
            hits[name] = {
                "projectID": meta["project_id"],
                "fileID": meta["file_id"],
                "cfFileName": meta.get("filename"),
                "display": meta.get("name") or "",
            }
        return hits, output


# ---------------------------------------------------------------------------
# modlist 元数据（cf_map → cfwidget.com → 兜底）
# ---------------------------------------------------------------------------

class ModMeta:
    """files 条目的 display/author/href。零 key：cf_map 优先，cfwidget 公开接口兜底。"""

    def __init__(self, cfmap: CFMap, cfg: dict):
        self.cfmap = cfmap
        self.base = (cfg.get("cfwidget_base") or "https://api.cfwidget.com").rstrip("/")
        self.timeout = int(cfg.get("timeout", 20))
        self.user_agent = cfg.get("user_agent") or f"BeLoong-modpack-tools/{TOOL_VERSION}"
        self.cache: dict[int, dict] = {}
        self.stats = {"cf_map": 0, "cfwidget": 0, "fallback": 0, "failed": []}

    def info(self, project_id: int, name_hint: str | None = None) -> dict:
        pid = int(project_id)
        if pid in self.cache:
            return self.cache[pid]
        entry = self.cfmap.lookup_project(pid)
        if entry is not None:
            out = {"display": entry.get("display") or name_hint or f"Project {pid}",
                   "author": entry.get("author") or "",
                   "href": entry.get("href") or ""}
            self.stats["cf_map"] += 1
        else:
            fetched = self._cfwidget(pid)
            if fetched is not None:
                out = {"display": fetched["title"] or name_hint or f"Project {pid}",
                       "author": fetched["author"], "href": fetched["href"]}
                self.stats["cfwidget"] += 1
            else:
                out = {"display": name_hint or f"Project {pid}", "author": "", "href": ""}
                self.stats["fallback"] += 1
                self.stats["failed"].append(pid)
        self.cache[pid] = out
        return out

    def _cfwidget(self, project_id: int) -> dict | None:
        req = urllib.request.Request(f"{self.base}/{project_id}",
                                     headers={"User-Agent": self.user_agent,
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        authors = []
        for member in data.get("members") or []:
            who = member.get("username") or member.get("title") or ""
            if who and who not in authors:
                authors.append(who)
        urls = data.get("urls") or {}
        href = urls.get("curseforge") or urls.get("project") or ""
        return {"title": data.get("title") or "", "author": ", ".join(authors), "href": href}


# ---------------------------------------------------------------------------
# 规则读取
# ---------------------------------------------------------------------------

class ImportRules:
    def __init__(self, rules: Rules):
        if "import_pack" not in rules.data:
            raise SystemExit("rules.json 缺少 import_pack 段")
        self.rules = rules
        self.cfg = rules["import_pack"]
        self.instance = rules["instance"]

    @property
    def mc_version(self) -> str:
        return self.cfg["mc_version"]

    @property
    def loader_id(self) -> str:
        return self.cfg["loader_id"]

    @property
    def token_prefix(self) -> str:
        return self.cfg.get("name_prefix", "BeLoong ")

    def name(self, ver: str) -> str:
        return f"{self.token_prefix}{ver}"

    def out_zip_name(self, ver: str) -> str:
        return self.cfg.get("output_zip_template", "『化龍』导入包-{ver}.zip").format(ver=ver)

    def whitelist(self) -> list[dict]:
        return self.cfg["override_whitelist"]

    def mods_cfg(self) -> dict:
        return self.cfg["mods"]

    def assets(self) -> dict:
        return self.cfg["assets"]

    def packwiz_cfg(self) -> dict:
        return self.cfg["packwiz"]

    def metadata_cfg(self) -> dict:
        return self.cfg.get("metadata") or {}

    def exclude_jar_prefixes(self) -> tuple[str, ...]:
        return tuple(self.mods_cfg().get("exclude_jar_prefixes") or ())

    def is_junk(self, rel: str) -> str | None:
        """rel 是仓库相对路径（如 kubejs/probe/x.js）；命中垃圾/排除规则时返回原因。"""
        rel = rel.rstrip("/")
        head = rel.split("/")[0]
        if head in {d.strip("/") for d in self.instance["junk_dirs"]}:
            return "junk-dir:" + head
        for d in self.instance["junk_dirs"]:
            d = d.strip("/")
            if "/" in d and (rel == d or rel.startswith(d + "/")):
                return "junk-dir:" + d
        if rel in set(self.instance["junk_files"]):
            return "junk-file"
        for g in self.instance.get("junk_globs", []):
            if _glob_contains(rel, g):
                return "junk-glob:" + g
        for e in self.instance.get("excluded_from_base", []):
            p = e["path"].format(token=self.token_prefix + "x", ver="x").strip("/")
            p = e["path"].strip("/")
            if rel == p or rel.startswith(p + "/"):
                return "excluded:" + e.get("reason", "excluded")
        return None


def override_rel(imp: ImportRules, repo_rel: str) -> str | None:
    """仓库相对路径 → overrides/ 内相对路径；白名单外返回 None。"""
    for entry in imp.whitelist():
        repo_path = entry["repo"].strip("/")
        if entry["type"] == "dir":
            if repo_rel.startswith(repo_path + "/"):
                return repo_rel
        elif repo_rel == repo_path:
            return repo_rel
    return None


# ---------------------------------------------------------------------------
# build-import
# ---------------------------------------------------------------------------

def _stage_hardlink(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _render_modlist(items: list[dict]) -> bytes:
    """{"display","author","href"} 列表 → modlist.html（<ul><li><a> 结构）。"""
    lines = ["\ufeff<ul>"]
    for e in items:
        display = html.escape(e.get("display") or "", quote=False)
        author = html.escape(e.get("author") or "", quote=False)
        href = html.escape(e.get("href") or "", quote=True)
        lines.append(f'<li><a href="{href}">{display} (by {author})</a></li>')
    lines.append("</ul>")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _resolve_tool_path(repo: Path, rel: str) -> Path:
    p = Path(rel)
    return p if p.is_absolute() else repo / p


def cmd_build_import(args, imp: ImportRules) -> int:
    t0 = time.time()
    rules = imp.rules
    repo = resolve_repo(args.repo)
    ref = args.ref
    ver = args.version or detect_version(repo, rules, "HEAD" if ref == "WORKTREE" else ref)
    if not VER_RE.fullmatch(ver):
        raise SystemExit(f"版本号不合法: {ver!r}")
    out_zip = (Path(args.out) if args.out else
               Path.cwd() / imp.out_zip_name(ver)).resolve()
    if out_zip.is_dir() or not out_zip.suffix:
        out_zip = (out_zip / imp.out_zip_name(ver)).resolve()
    out_zip.parent.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []
    exclude_prefixes = imp.exclude_jar_prefixes()

    # ---- cf_map / packwiz 工具 ----
    cfmap_path = args.cf_map or _resolve_tool_path(repo, imp.packwiz_cfg()["cf_map"])
    cfmap = CFMap.load(cfmap_path)
    if cfmap.mc_version and cfmap.mc_version != imp.mc_version:
        warnings.append(f"cf_map mc_version={cfmap.mc_version} 与本包 {imp.mc_version} 不同")
    pw_cfg = imp.packwiz_cfg()
    pw_bin = Path(args.packwiz) if args.packwiz else _resolve_tool_path(repo, pw_cfg["bin"])
    if not pw_bin.is_file():
        raise SystemExit(f"packwiz 二进制不存在: {pw_bin}")
    if not os.access(pw_bin, os.X_OK):
        raise SystemExit(f"packwiz 二进制不可执行（chmod +x）: {pw_bin}")
    expect_sha = (pw_cfg.get("bin_sha256") or "").lower()
    if expect_sha:
        got = sha256_file(pw_bin)
        if got != expect_sha:
            warnings.append(f"packwiz 二进制 sha256 与 rules 不一致: {got}（rules 期望 {expect_sha}）")
    log(f"cf_map: {len(cfmap.entries)} 条（{cfmap_path}）；packwiz: {pw_bin}")

    tracked = git_ls_tree(repo, ref)          # {path: size}
    mods_cfg = imp.mods_cfg()
    mods_dir = mods_cfg["repo_dir"].strip("/") + "/"
    jar_suffix = mods_cfg.get("jar_suffix", ".jar")
    disabled_suffix = mods_cfg.get("disabled_suffix", DISABLED_SUFFIX)

    mods_tracked = {p: s for p, s in tracked.items() if p.startswith(mods_dir)}
    split = {p: s for p, s in tracked.items() if not p.startswith(mods_dir)}

    # ---- overrides 内容层（白名单 − 垃圾/运行时排除） ----
    override_files: dict[str, int] = {}
    skipped_junk: dict[str, str] = {}
    for rel, size in split.items():
        orel = override_rel(imp, rel)
        if orel is None:
            continue
        reason = imp.is_junk(rel)
        if reason:
            skipped_junk[rel] = reason
            continue
        override_files[rel] = size

    outside = sorted(p for p in split
                     if override_rel(imp, p) is None
                     and p not in set(rules["expected_unpackaged"])
                     and not any(p == e or p.startswith(e + "/")
                                 for e in rules["expected_unpackaged"]))
    if outside:
        warnings.append(f"白名单外 tracked 文件 {len(outside)} 个未进包（前 10: "
                        + ", ".join(outside[:10]) + "）")

    # 白名单里声明但仓库并未 tracked 的文件（如 gitignored 的 CustomSkinLoader.json）
    untracked_wl = []
    for entry in imp.whitelist():
        if entry["type"] == "file" and entry["repo"] not in tracked:
            untracked_wl.append(entry["repo"])
    if untracked_wl:
        warnings.append("白名单文件仓库未 tracked（不入包）: " + ", ".join(untracked_wl))

    # ---- mods：先按文件名/后缀分类 ----
    jar_names = sorted(p for p in mods_tracked if p.endswith(jar_suffix))
    disabled_all = sorted(p for p in mods_tracked if p.endswith(disabled_suffix))
    other_mods = sorted(p for p in mods_tracked
                        if p not in set(jar_names) | set(disabled_all))
    excluded_jar = [p for p in jar_names + disabled_all
                    if is_removed_jar(Path(p).name, exclude_prefixes)]
    candidates = [p for p in jar_names if p not in set(excluded_jar)]
    disabled_names = [p for p in disabled_all if p not in set(excluded_jar)]
    if other_mods:
        warnings.append(f"mods/ 下非 jar/.disabled 文件 {len(other_mods)} 个，原样入 overrides/mods/: "
                        + ", ".join(Path(p).name for p in other_mods[:5]))

    shader_dir = "shaderpacks/"
    shader_names = sorted(p for p in tracked if p.startswith(shader_dir)
                          and p.endswith(".zip"))
    log(f"仓库 tracked: {len(tracked)} 文件；overrides 内容层 {len(override_files)}；"
        f"mods jar {len(jar_names)}（排除 {len(excluded_jar)}）/ disabled {len(disabled_names)}；"
        f"shaderpacks {len(shader_names)}")

    tmpdir = None
    try:
        # 需要文件内容：overrides 与未命中 jar 都要原样入包 → 先 git archive 到临时树
        tmpdir = Path(tempfile.mkdtemp(prefix="beloong-import-"))
        export_dir = tmpdir / "export"
        log("git archive 导出 tracked 内容…")
        export_repo(repo, ref, export_dir)

        overrides_mods: dict[str, int] = {}
        map_hits: dict[int, dict] = {}       # cf_map 条目下标 → 命中记录
        jar_sha: dict[str, str] = {}

        # ---- ① mods：cf_map 命中（canonical 名 + sha1，退回 sha1） ----
        if candidates:
            log(f"计算 {len(candidates)} 个 jar 的 sha1…")
            for p in candidates:
                jar_sha[p] = sha1_file(export_dir / p)
        unresolved: list[str] = []
        for p in candidates:
            name = Path(p).name
            canonical = canonical_jar_name(name, exclude_prefixes)
            entry, how = cfmap.match_jar("mods", canonical, jar_sha[p])
            if entry is None:
                unresolved.append(p)
                continue
            idx = cfmap.index_of(entry)
            if idx in map_hits:
                warnings.append(f"cf_map 同一 fileID 被两个 jar 命中: "
                                f"{Path(map_hits[idx]['jar']).name} / {name}")
                overrides_mods[p] = mods_tracked[p]
                continue
            map_hits[idx] = {"jar": p, "how": how, "entry": entry, "target": "mods"}
        map_mods = [h for h in map_hits.values() if h["target"] == "mods"]
        log(f"  cf_map 命中 {len(map_mods)}/{len(candidates)} 个 jar"
            f"（name+sha1 {sum(1 for h in map_mods if h['how'] == 'name+sha1')} / "
            f"sha1 {sum(1 for h in map_mods if h['how'] == 'sha1')}），"
            f"待 packwiz detect {len(unresolved)}")

        # ---- ② mods：packwiz detect（只在临时副本跑，命中项会被 packwiz 删除） ----
        detect_hits: dict[str, dict] = {}
        detect_output = ""
        if unresolved and not args.no_detect:
            jars = {Path(p).name: export_dir / p for p in unresolved}
            log(f"packwiz curseforge detect：{len(jars)} 个 jar（{pw_bin.name}）…")
            pw = Packwiz(pw_bin, tmpdir / "packwiz", imp.mc_version, imp.loader_id,
                         int(pw_cfg.get("detect_timeout", 900)))
            try:
                detect_hits, detect_output = pw.detect(jars)
                log(f"  packwiz 命中 {len(detect_hits)}/{len(unresolved)}")
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
                warnings.append(f"packwiz detect 不可用（{exc}），未解析 jar 全部走 overrides/mods/")
                detect_hits = {}
        elif unresolved:
            log(f"--no-detect：{len(unresolved)} 个未命中 jar 直接进 overrides/mods/")

        unresolved_set = [p for p in unresolved if Path(p).name not in detect_hits]
        for p in unresolved_set:
            overrides_mods[p] = mods_tracked[p]

        # ---- ③ shaderpacks / resourcepacks ----
        overrides_shaders: dict[str, int] = {}
        shader_hits = 0
        for p in shader_names:
            name = Path(p).name
            entry = cfmap.lookup_name("shaderpacks", name)
            if entry is not None and (entry.get("sha1") or "").lower() == sha1_file(export_dir / p).lower():
                idx = cfmap.index_of(entry)
                map_hits[idx] = {"jar": p, "how": "name+sha1", "entry": entry,
                                 "target": "shaderpacks"}
                shader_hits += 1
            else:
                overrides_shaders[p] = tracked[p]
                warnings.append(f"shaderpack 未命中 cf_map，进 overrides/: {name}")
        rp_entries = cfmap.entries_for("resourcepacks")
        for e in rp_entries:
            map_hits[cfmap.index_of(e)] = {"jar": None, "how": "static", "entry": e,
                                           "target": "resourcepacks"}
        if any(p.startswith("resourcepacks/") for p in tracked):
            warnings.append("仓库出现了 resourcepacks/：当前按 cf_map 静态条目处理，仓库内文件不入包")

        # ---- ④ files[] 顺序：cf_map 顺序先，detect 命中追加 ----
        ordered: list[dict] = []
        seen_pairs: set[tuple[int, int]] = set()
        for idx in sorted(map_hits):
            h = map_hits[idx]
            e = h["entry"]
            pair = (int(e["project_id"]), int(e["file_id"]))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            ordered.append({"projectID": pair[0], "fileID": pair[1],
                            "target": h["target"], "source": "cf_map",
                            "how": h.get("how") or "cf_map",
                            "entry": e, "jar": h["jar"]})
        detect_appended = 0
        for p in unresolved:
            info = detect_hits.get(Path(p).name)
            if info is None:
                continue
            pair = (int(info["projectID"]), int(info["fileID"]))
            if pair in seen_pairs:
                warnings.append(f"detect 与 cf_map 命中同一 (projectID,fileID)，已去重: {Path(p).name}")
                continue
            seen_pairs.add(pair)
            ordered.append({"projectID": pair[0], "fileID": pair[1], "target": "mods",
                            "source": "packwiz", "jar": p, "detect": info})
            detect_appended += 1

        for p in disabled_names:
            overrides_mods[p] = mods_tracked[p]
        for p in other_mods:
            overrides_mods[p] = mods_tracked[p]

        # ---- ⑤ 组装 staging ----
        stage = tmpdir / "stage"
        stage.mkdir()
        for rel in override_files:
            _stage_hardlink(export_dir / rel, stage / "overrides" / rel)
        for rel in overrides_mods:
            _stage_hardlink(export_dir / rel, stage / "overrides" / rel)
        for rel in overrides_shaders:
            _stage_hardlink(export_dir / rel, stage / "overrides" / rel)

        assets = imp.assets()
        logo_src = repo / assets["logo"]
        logo_bytes: bytes | None = logo_src.read_bytes() if logo_src.is_file() else None
        if logo_bytes is None:
            blob = git(repo, "show", f"{ref}:{assets['logo']}", binary=True)
            if not isinstance(blob, bytes):
                raise SystemExit(f"logo 资产读取失败: {assets['logo']}")
            logo_bytes = blob
        if "logo_sha256" in assets:
            if hashlib.sha256(logo_bytes).hexdigest() != assets["logo_sha256"]:
                raise SystemExit(f"logo 资产校验失败: {assets['logo']}")
        (stage / Path(imp.cfg["image"])).parent.mkdir(parents=True, exist_ok=True)
        (stage / imp.cfg["image"]).write_bytes(logo_bytes)

        # ---- ⑥ modlist.html（与 files[] 同序、同条数） ----
        meta = ModMeta(cfmap, imp.metadata_cfg())
        modlist_items: list[dict] = []
        for rec in ordered:
            if rec["source"] == "cf_map":
                e = rec["entry"]
                item = {"display": e.get("display") or "",
                        "author": e.get("author") or "",
                        "href": e.get("href") or ""}
                if not item["href"]:
                    item["href"] = f"https://www.curseforge.com/projects/{rec['projectID']}"
            else:
                item = meta.info(rec["projectID"],
                                 name_hint=(rec["detect"].get("display") or "").strip() or None)
            modlist_items.append(item)
        modlist_bytes = _render_modlist(modlist_items)
        (stage / "modlist.html").write_bytes(modlist_bytes)

        # ---- ⑦ manifest.json ----
        files_entries = [{"projectID": r["projectID"], "fileID": r["fileID"],
                          "required": True, "isLocked": False} for r in ordered]
        manifest = {
            "minecraft": {
                "version": imp.mc_version,
                "modLoaders": [{"id": imp.loader_id, "primary": True}],
            },
            "manifestType": imp.cfg["manifest_type"],
            "manifestVersion": int(imp.cfg["manifest_version"]),
            "name": imp.name(ver),
            "version": ver,
            "author": imp.cfg.get("author", ""),
            "overrides": imp.cfg["overrides_dir"],
            "files": files_entries,
            "image": imp.cfg["image"],
        }
        (stage / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        log(f"写入 {out_zip.name} …")
        entries, nfiles, nbytes = write_zip_from_tree(
            stage, out_zip, int(imp.cfg.get("compresslevel", 6)))
        size = out_zip.stat().st_size
        elapsed = time.time() - t0

        # ---- ⑧ 构建 sidecar（zip 旁，不进 zip）：让 self-check 能强制「仓库 mods →
        #         包」的覆盖率（tracked mod 既不进 files[] 也不进 overrides/mods 时一旦
        #         静默漏掉，sidecar 三验会抓住） ----
        buildinfo = {
            "tool_version": TOOL_VERSION,
            "mc_version": imp.mc_version,
            "loader_id": imp.loader_id,
            "version": ver,
            "files": [
                {
                    "jar": rec["jar"],
                    "canonical": (canonical_jar_name(Path(rec["jar"]).name, exclude_prefixes)
                                  if rec["jar"] else None),
                    "project_id": rec["projectID"],
                    "file_id": rec["fileID"],
                    "how": "static" if rec["jar"] is None else (rec.get("how") or rec["source"]),
                }
                for rec in ordered
            ],
            "overrides_mods": sorted(overrides_mods),
            "excluded": sorted(excluded_jar),
        }
        buildinfo_path = out_zip.with_name(out_zip.name + ".buildinfo.json")
        buildinfo_path.write_text(
            json.dumps(buildinfo, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if meta.stats["fallback"]:
            warnings.append(f"modlist 元数据缺失 {meta.stats['fallback']} 个项目（href 留空）: "
                            + ", ".join(str(x) for x in meta.stats["failed"][:10]))
        summary = {
            "tool_version": TOOL_VERSION,
            "version": ver,
            "mode": "packwiz",
            "output": str(out_zip),
            "size_bytes": size,
            "entries": entries,
            "files": nfiles,
            "uncompressed_bytes": nbytes,
            "build_seconds": round(elapsed, 1),
            "manifest_sha256": sha256_file(stage / "manifest.json"),
            "buildinfo": str(buildinfo_path),
            "files_entries": len(files_entries),
            "modlist_items": len(modlist_items),
            "cf_map": {
                "path": str(cfmap_path),
                "entries": len(cfmap.entries),
                "mods_hits": len(map_mods),
                "mods_name_sha1": sum(1 for h in map_mods if h["how"] == "name+sha1"),
                "mods_sha1_only": sum(1 for h in map_mods if h["how"] == "sha1"),
                "shaderpacks_hits": shader_hits,
                "resourcepacks_static": len(rp_entries),
            },
            "packwiz": {
                "bin": str(pw_bin),
                "bin_sha256": sha256_file(pw_bin),
                "candidates": len(unresolved),
                "hits": len(detect_hits),
                "appended": detect_appended,
                "output_tail": detect_output[-800:],
            },
            "mods": {
                "jar_total": len(jar_names),
                "excluded": [Path(p).name for p in excluded_jar],
                "disabled": [Path(p).name for p in disabled_names],
                "detect_missing": [Path(p).name for p in unresolved_set],
                "overrides_mods": len(overrides_mods),
            },
            "metadata": meta.stats,
            "override_files": len(override_files),
            "skipped_junk": len(skipped_junk),
            "warnings": warnings,
        }
        log("")
        log(f"完成: {out_zip}  {human(size)}  {entries} 条目 / {nfiles} 文件  {elapsed:.1f}s")
        log(f"  files {len(files_entries)}（cf_map {len(map_hits)} 条 + "
            f"packwiz 追加 {detect_appended}）；overrides/mods {len(overrides_mods)}；"
            f"overrides 内容层 {len(override_files)}")
        log(f"  cf_map: mods {len(map_mods)} / shaderpacks {shader_hits} / "
            f"resourcepacks {len(rp_entries)}")
        log(f"  mods: 排除 {len(excluded_jar)} / disabled {len(disabled_names)} / "
            f"packwiz 未命中 {len(unresolved_set)}")
        log(f"  modlist: {len(modlist_items)} 项（元数据 cf_map {meta.stats['cf_map']} / "
            f"cfwidget {meta.stats['cfwidget']} / 兜底 {meta.stats['fallback']}）")
        log(f"  sidecar: {buildinfo_path.name}"
            f"（files {len(buildinfo['files'])} / overrides_mods {len(buildinfo['overrides_mods'])}"
            f" / excluded {len(buildinfo['excluded'])}）")
        for w in warnings:
            log("  WARN: " + w)
        if args.report:
            Path(args.report).write_text(
                json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# verify-import
# ---------------------------------------------------------------------------

def _zip_entries(path: Path) -> dict[str, int]:
    out = {}
    with zipfile.ZipFile(path) as zf:
        for i in zf.infolist():
            out[i.filename] = i.file_size
    return out


def _zip_read(path: Path, names: list[str]) -> dict[str, bytes]:
    out = {}
    with zipfile.ZipFile(path) as zf:
        for n in names:
            out[n] = zf.read(n)
    return out


MANIFEST_KEYS = {"minecraft", "manifestType", "manifestVersion", "name", "version",
                 "author", "overrides", "files", "image"}
FILE_KEYS = {"projectID", "fileID", "required", "isLocked"}


def _sha_compare(zip_path: Path, prefix: str, paths: list[str],
                 repo: Path, ref: str) -> list[str]:
    """逐文件比对 zip 内容与 git blob 的 sha256（流式：一次只持有一个文件）。

    paths 是 overrides/ 内的相对路径（= 仓库相对路径）。返回不一致的路径列表。
    """
    if not paths:
        return []
    mismatched: list[str] = []
    proc = subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None
    with zipfile.ZipFile(zip_path) as zf:
        for p in paths:
            proc.stdin.write(f"{ref}:{p}\n".encode("utf-8"))
            proc.stdin.flush()
            header = proc.stdout.readline().decode("utf-8", "replace").strip()
            parts = header.split()
            if len(parts) != 3 or parts[1] != "blob":
                continue  # 仓库没有这个 blob：跳过（内容层差异，另处统计）
            size = int(parts[2])
            base = proc.stdout.read(size)
            proc.stdout.read(1)  # 结尾换行
            data = zf.read(prefix + p)
            if hashlib.sha256(data).digest() != hashlib.sha256(base).digest():
                mismatched.append(p)
    proc.stdin.close()
    proc.wait()
    return mismatched


def _check_manifest(out_m: dict, ref_m: dict | None, imp: ImportRules,
                    default_ver: str | None) -> dict:
    problems: list[str] = []
    info: dict = {}
    if not isinstance(out_m, dict):
        return {"problems": ["manifest.json 不是 JSON 对象"], "info": {}}
    keys = set(out_m)
    if keys != MANIFEST_KEYS:
        problems.append(f"字段集合不一致: 缺 {sorted(MANIFEST_KEYS - keys)} 多 {sorted(keys - MANIFEST_KEYS)}")
    if out_m.get("manifestType") != imp.cfg["manifest_type"]:
        problems.append(f"manifestType={out_m.get('manifestType')!r}")
    if not isinstance(out_m.get("manifestVersion"), int):
        problems.append("manifestVersion 非整数")
    elif out_m["manifestVersion"] != int(imp.cfg["manifest_version"]):
        problems.append(f"manifestVersion={out_m['manifestVersion']}")
    if not isinstance(out_m.get("author"), str):
        problems.append("author 非字符串")
    if out_m.get("overrides") != imp.cfg["overrides_dir"]:
        problems.append(f"overrides={out_m.get('overrides')!r}")
    if out_m.get("image") != imp.cfg["image"]:
        problems.append(f"image={out_m.get('image')!r}")

    ver = out_m.get("version")
    if not isinstance(ver, str) or not VER_RE.fullmatch(ver):
        problems.append(f"version 格式不合法: {ver!r}")
    else:
        if out_m.get("name") != imp.name(ver):
            problems.append(f"name={out_m.get('name')!r} 应为 {imp.name(ver)!r}")
        info["version"] = ver

    mc = out_m.get("minecraft")
    loaders = (mc or {}).get("modLoaders") if isinstance(mc, dict) else None
    if not isinstance(mc, dict) or not isinstance(loaders, list) or not loaders:
        problems.append("minecraft.modLoaders 结构不合法")
    else:
        if mc.get("version") != imp.mc_version:
            problems.append(f"minecraft.version={mc.get('version')!r} 应为 {imp.mc_version!r}")
        ids = [l.get("id") for l in loaders if isinstance(l, dict)]
        prim = [bool(l.get("primary")) for l in loaders if isinstance(l, dict)]
        if ids != [imp.loader_id] or prim != [True]:
            problems.append(f"modLoaders={loaders!r} 应为 [{{id:{imp.loader_id},primary:true}}]")
        info["mc_version"] = mc.get("version")
        info["loader_id"] = ids[0] if ids else None

    files = out_m.get("files")
    info["files_count"] = len(files) if isinstance(files, list) else None
    pairs: list[tuple[int, int]] = []
    if not isinstance(files, list):
        problems.append("files 非列表")
    else:
        for i, f in enumerate(files):
            if not isinstance(f, dict) or set(f) != FILE_KEYS:
                problems.append(f"files[{i}] 字段不合法: {f!r}")
                continue
            if not isinstance(f["projectID"], int) or not isinstance(f["fileID"], int):
                problems.append(f"files[{i}] projectID/fileID 非整数")
            if f["required"] is not True or f["isLocked"] is not False:
                problems.append(f"files[{i}] required/isLocked 取值应为 true/false")
            pairs.append((f["projectID"], f["fileID"]))
        if len(pairs) != len(set(pairs)):
            problems.append("files 存在重复 (projectID,fileID)")
        if not pairs:
            info["files_empty"] = True

    if ref_m is not None:
        # 结构对拍：除 name/version/files/author 值以外的骨架必须一致
        for k in ("manifestType", "manifestVersion", "overrides", "image"):
            if k in ref_m and out_m.get(k) != ref_m.get(k):
                problems.append(f"与参照不一致: {k}")
        ref_mc = ref_m.get("minecraft") or {}
        if isinstance(mc, dict) and ref_mc.get("version") != mc.get("version"):
            problems.append(f"minecraft.version 与参照不同: {ref_mc.get('version')} vs {mc.get('version')}")
        ref_loaders = [dict(l) for l in ref_mc.get("modLoaders") or []]
        if isinstance(loaders, list) and ref_loaders != loaders:
            problems.append("modLoaders 与参照不同")
        ref_files = ref_m.get("files") or []
        ref_pairs = {(f["projectID"], f["fileID"]) for f in ref_files}
        out_pairs = set(pairs)
        info["files_reference"] = len(ref_pairs)
        info["files_identical"] = len(out_pairs & ref_pairs)
        info["files_added"] = len(out_pairs - ref_pairs)
        info["files_removed"] = len(ref_pairs - out_pairs)
        info["files_added_sample"] = sorted(out_pairs - ref_pairs)[:10]
        info["files_removed_sample"] = sorted(ref_pairs - out_pairs)[:10]
        ref_ver = ref_m.get("version")
        if default_ver and ref_ver and out_m.get("version") != ref_ver:
            info["version_differs_from_reference"] = True
    return {"problems": problems, "info": info}


def _check_buildinfo(outp: Path, args, out_manifest: dict, out_mods: dict,
                     mods_tracked: dict, require: bool) -> tuple[list[str], dict]:
    """校验 build-import 产出的 sidecar（<zip名>.buildinfo.json）。

    三验：
      ① 仓库 tracked mods（含 .disabled）必须全部被 sidecar 覆盖
        （files[].jar ∪ overrides_mods ∪ excluded）——抓「包里少一个 mod」；
      ② sidecar.files 的 (project_id, file_id) 集合 == manifest.files 集合；
      ③ sidecar.overrides_mods == 包内 overrides/mods 文件名集合。
    require=True（--self-check）：sidecar 缺失即 FAIL；require=False（--reference）：缺失跳过。
    """
    problems: list[str] = []
    info: dict = {}
    bi_path = (Path(args.buildinfo) if getattr(args, "buildinfo", None)
               else outp.with_name(outp.name + ".buildinfo.json"))
    info["path"] = str(bi_path)
    if not bi_path.is_file():
        info["present"] = False
        if require:
            problems.append(f"缺少构建 sidecar（{bi_path.name}）：self-check 需要它在 zip 旁")
        return problems, info
    info["present"] = True
    try:
        bi = json.loads(bi_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"sidecar 不是合法 JSON（{bi_path.name}）: {exc}")
        return problems, info
    if not isinstance(bi, dict):
        problems.append(f"sidecar 顶层不是 JSON 对象（{bi_path.name}）")
        return problems, info

    bi_files = [f for f in (bi.get("files") or []) if isinstance(f, dict)]
    bi_mods_raw = [str(p) for p in (bi.get("overrides_mods") or [])]
    bi_excluded_raw = [str(p) for p in (bi.get("excluded") or [])]

    # ① tracked mods → 包 的覆盖率
    covered = {mod_entry_key(f["jar"]) for f in bi_files if f.get("jar")}
    covered |= {mod_entry_key(p) for p in bi_mods_raw}
    covered |= {mod_entry_key(p) for p in bi_excluded_raw}
    tracked_keys = {mod_entry_key(p): p for p in mods_tracked}
    missing = sorted(tracked_keys[k] for k in set(tracked_keys) - covered)
    info["tracked_mods"] = len(tracked_keys)
    info["covered_mods"] = len(set(tracked_keys) & covered)
    info["missing_mods"] = missing[:10]
    if missing:
        problems.append(f"sidecar 覆盖率不足：仓库 tracked mods 有 {len(missing)} 个既不在 "
                        f"files[] 也不在 overrides/mods/ 也不在 excluded: "
                        + ", ".join(Path(m).name for m in missing[:10]))

    # ② sidecar.files (project_id,file_id) == manifest.files
    bi_pairs = {(int(f["project_id"]), int(f["file_id"])) for f in bi_files
                if f.get("project_id") is not None and f.get("file_id") is not None}
    man_pairs = {(int(f["projectID"]), int(f["fileID"]))
                 for f in (out_manifest.get("files") or []) if isinstance(f, dict)}
    info["files_pairs"] = len(bi_pairs)
    info["manifest_pairs"] = len(man_pairs)
    info["files_pairs_only_sidecar"] = sorted(bi_pairs - man_pairs)[:10]
    info["files_pairs_only_manifest"] = sorted(man_pairs - bi_pairs)[:10]
    if bi_pairs != man_pairs:
        problems.append(f"sidecar.files 与 manifest.files 的 (project_id,file_id) 集合不一致："
                        f"仅 sidecar {len(bi_pairs - man_pairs)} 条 / 仅 manifest "
                        f"{len(man_pairs - bi_pairs)} 条")

    # ③ sidecar.overrides_mods == 包内 overrides/mods 文件名集合
    bi_mods = {Path(p).name for p in bi_mods_raw}
    pkg_mods = set(out_mods)
    info["overrides_mods"] = len(bi_mods)
    info["package_mods"] = len(pkg_mods)
    info["mods_only_sidecar"] = sorted(bi_mods - pkg_mods)[:10]
    info["mods_only_package"] = sorted(pkg_mods - bi_mods)[:10]
    if bi_mods != pkg_mods:
        problems.append(f"sidecar.overrides_mods 与包内 overrides/mods 不一致："
                        f"仅 sidecar {len(bi_mods - pkg_mods)} 项 / 仅包内 "
                        f"{len(pkg_mods - bi_mods)} 项")

    # 版本口径（sidecar 与 manifest 必须来自同一次构建）
    bi_ver = bi.get("version")
    if bi_ver is not None and bi_ver != out_manifest.get("version"):
        problems.append(f"sidecar.version={bi_ver!r} 与 manifest.version="
                        f"{out_manifest.get('version')!r} 不一致（sidecar 过期？）")
    return problems, info


def cmd_verify_import(args, imp: ImportRules) -> int:
    t0 = time.time()
    outp = Path(args.output).resolve()
    if not outp.is_file():
        raise SystemExit(f"输出包不存在: {outp}")
    refp = Path(args.reference).resolve() if args.reference else None
    if refp is None and not args.self_check:
        raise SystemExit("需要 --reference <参照导入包.zip> 或 --self-check")
    repo = resolve_repo(args.repo)
    ref = args.ref
    rules = imp.rules

    problems: list[str] = []
    warnings: list[str] = []
    report: dict = {
        "tool_version": TOOL_VERSION,
        "output": {"path": str(outp), "size_bytes": outp.stat().st_size},
        "reference": {"path": str(refp)} if refp else None,
        "self_check": bool(args.self_check and refp is None),
        "checks": {},
    }
    if refp:
        report["reference"]["size_bytes"] = refp.stat().st_size

    out_entries = _zip_entries(outp)
    out_manifest = json.loads(_zip_read(outp, ["manifest.json"])["manifest.json"].decode("utf-8"))
    ref_manifest = None
    ref_entries: dict[str, int] = {}
    if refp:
        ref_entries = _zip_entries(refp)
        ref_manifest = json.loads(_zip_read(refp, ["manifest.json"])["manifest.json"].decode("utf-8"))

    # ---------- ① manifest ----------
    m = _check_manifest(out_manifest, ref_manifest, imp, None)
    problems.extend("manifest: " + p for p in m["problems"])
    report["checks"]["manifest"] = m
    out_ver = m["info"].get("version")
    blocks = {"manifest.json", "modlist.html"}
    if imp.cfg["image"] not in out_entries:
        problems.append(f"manifest: image 声明的 {imp.cfg['image']} 不在包里")
    for name in out_entries:
        if name.startswith("profileImage/") and name not in (
                imp.cfg["image"], "profileImage/"):
            warnings.append(f"包里多出图标文件: {name}")

    # ---------- ② overrides 结构 ----------
    def strip_overrides(entries: dict[str, int]) -> dict[str, int]:
        pre = imp.cfg["overrides_dir"].rstrip("/") + "/"
        return {k[len(pre):]: v for k, v in entries.items()
                if k.startswith(pre) and not k.endswith("/")}

    out_ov = strip_overrides(out_entries)
    ref_ov = strip_overrides(ref_entries) if refp else {}

    junk_hits = {p: imp.is_junk(p) for p in out_ov if imp.is_junk(p)}
    if junk_hits:
        problems.append(f"overrides 出现垃圾/运行时排除 {len(junk_hits)} 项: "
                        + ", ".join(sorted(junk_hits)[:10]))

    tracked = git_ls_tree(repo, ref)
    mods_prefix = imp.mods_cfg()["repo_dir"].strip("/") + "/"
    mods_tracked = {p[len(mods_prefix):]: s for p, s in tracked.items()
                    if p.startswith(mods_prefix)}

    # 白名单目录级结构：参照包里存在、产出包里必须存在
    missing_dirs = []
    whitelist_dirs = [e["repo"].strip("/") for e in imp.whitelist() if e["type"] == "dir"]
    for d in whitelist_dirs:
        out_has = any(p.startswith(d + "/") for p in out_ov)
        ref_has = any(p.startswith(d + "/") for p in ref_ov) if refp else out_has
        if ref_has and not out_has:
            missing_dirs.append(d)
    if missing_dirs:
        problems.append(f"结构缺失（白名单目录在参照包有、产出包无）: {missing_dirs}")

    # 产出里的每个 overrides 文件必须可归属：参照包 or 仓库 tracked 白名单
    # shaderpacks/ 也属可归属：builder 把未命中 cf_map 的光影回退进 overrides/shaderpacks/
    unattributed = []
    for p in out_ov:
        if p in ref_ov:
            continue
        repo_path = p  # overrides 内路径与仓库相对路径同构（白名单即仓库路径）
        if repo_path in tracked and override_rel(imp, repo_path):
            continue
        if repo_path in tracked and repo_path.startswith("shaderpacks/"):
            continue
        if repo_path.startswith(mods_prefix) and repo_path[len(mods_prefix):] in mods_tracked:
            continue
        unattributed.append(p)
    if unattributed:
        problems.append(f"产出包存在无法归属的文件 {len(unattributed)} 项: "
                        + ", ".join(sorted(unattributed)[:10]))

    # 内容层差异（相对仓库 tracked，预期 main 演进 → 不判 fail）
    content_diff = {"identical": 0, "size_changed": [], "ref_only": [], "repo_only": []}
    compare_pairs = ref_ov if refp else out_ov
    for p, size in compare_pairs.items():
        if p in tracked:
            if tracked[p] == size:
                content_diff["identical"] += 1
            else:
                content_diff["size_changed"].append(p)
        else:
            content_diff["ref_only"].append(p)
    if refp:
        for p in out_ov:
            if p not in ref_ov and p in tracked:
                content_diff["repo_only"].append(p)
    else:
        whitelist_out = {p: s for p, s in tracked.items()
                         if override_rel(imp, p) and imp.is_junk(p) is None}
        content_diff["repo_only"] = sorted(set(whitelist_out) - set(out_ov))
        if content_diff["repo_only"]:
            problems.append(f"仓库白名单文件未进包 {len(content_diff['repo_only'])} 项: "
                            + ", ".join(content_diff["repo_only"][:10]))

    # ---------- ③ sha256 内容比对（流式，内存只占单文件） ----------
    # self-check（无参照包）：对 overrides 全量 sha256 对拍仓库——不按大小过滤、不抽样，
    #   这样「大小被改」的文件（例如被截断一字节的 config）一定会被哈希抓出；
    #   大小差异仍以 content_vs_repo.size_changed 作为 info 指标展示。
    # --reference：维持原口径（同名同大小抽样 200，版本漂移导致的内容差异不判 fail）。
    sha_mode = "self-check-full"
    if refp:
        sha_mode = "reference-sample"
        sample_n = int(args.sha_sample or imp.cfg.get("sha256_sample", 200))
        candidates = [p for p, s in out_ov.items()
                      if p in ref_ov and ref_ov[p] == s and p in tracked]
        random.seed(20240808)
        sample = sorted(random.sample(candidates, min(sample_n, len(candidates))))
    else:
        sample = sorted(p for p in out_ov if p in tracked)
    sha_mismatch = _sha_compare(outp, imp.cfg["overrides_dir"].rstrip("/") + "/", sample,
                               repo, ref)
    if sha_mismatch:
        problems.append(f"sha256 {sha_mode} 不一致 {len(sha_mismatch)} 项: "
                        + ", ".join(sha_mismatch[:10]))

    # ---------- ④ overrides/mods 归属 ----------
    out_mods = {p[len("mods/"):]: s for p, s in out_ov.items() if p.startswith("mods/")}
    ref_mods = {p[len("mods/"):]: s for p, s in ref_ov.items() if p.startswith("mods/")}
    unowned = [n for n in out_mods if n not in mods_tracked]
    if unowned:
        problems.append(f"overrides/mods 里既不在 CF 命中也不在仓库 mods/ 的文件 "
                        f"{len(unowned)} 个: " + ", ".join(sorted(unowned)[:10]))
    ref_only_mods = sorted(set(ref_mods) - set(mods_tracked))
    if ref_only_mods:
        warnings.append(f"参照包 mods 里仓库已无（1.4→main 演进/CF 化）: "
                        + ", ".join(ref_only_mods[:10]))

    # ---------- ⑤ sidecar（构建 meta）三验：覆盖率 / files 对拍 / overrides_mods 对拍 ----------
    bi_problems, bi_info = _check_buildinfo(
        outp, args, out_manifest, out_mods, mods_tracked, require=(refp is None))
    problems.extend("buildinfo: " + p for p in bi_problems)
    report["checks"]["buildinfo"] = {"problems": bi_problems, "info": bi_info}

    # modlist.html 差异（内容层：模式相关，不判 fail）
    modlist_info = {}
    files_count = len(out_manifest.get("files") or [])
    if "modlist.html" in out_entries:
        out_ml = _zip_read(outp, ["modlist.html"])["modlist.html"].decode("utf-8", "replace")
        modlist_info["output_items"] = out_ml.count("<li>")
        modlist_info["has_bom"] = out_ml.startswith("\ufeff")
        modlist_info["files_count"] = files_count
        modlist_info["files_count_match"] = modlist_info["output_items"] == files_count
        if not modlist_info["files_count_match"]:
            problems.append(f"files 条数 {files_count} != modlist li 条数 "
                            f"{modlist_info['output_items']}")
        if refp and "modlist.html" in ref_entries:
            ref_ml = _zip_read(refp, ["modlist.html"])["modlist.html"].decode("utf-8", "replace")
            modlist_info["reference_items"] = ref_ml.count("<li>")
            modlist_info["structure_ok"] = (out_ml.lstrip("\ufeff").startswith("<ul>")
                                            and out_ml.rstrip().endswith("</ul>"))
            def slugs(text):
                return set(re.findall(r"mc-mods/([^\"']+)", text))
            modlist_info["slug_identical"] = len(slugs(out_ml) & slugs(ref_ml))
            modlist_info["slug_added"] = len(slugs(out_ml) - slugs(ref_ml))
            modlist_info["slug_removed"] = len(slugs(ref_ml) - slugs(out_ml))
    else:
        problems.append("缺少 modlist.html")
    if modlist_info.get("structure_ok") is False:
        problems.append("modlist.html 结构不是 <ul>/<li> 列表")

    # 顶层多余条目
    allowed_top = blocks | {"profileImage/", imp.cfg["overrides_dir"].rstrip("/") + "/"}
    for name in out_entries:
        top = name.split("/")[0] + ("/" if "/" in name else "")
        if top not in allowed_top:
            problems.append(f"包根出现意外条目: {name}")
            break

    elapsed = time.time() - t0
    verdict = "FAIL" if problems else "PASS"
    report.update({
        "mode": "packwiz" if files_count else "none",
        "verdict": verdict,
        "exit_code": 0 if verdict == "PASS" else 2,
        "problems": problems,
        "warnings": warnings,
        "checks": {**report["checks"], "overrides": {
            "output_files": len(out_ov),
            "reference_files": len(ref_ov),
            "reference_entries_total": len(ref_entries),
            "junk_found": len(junk_hits),
            "missing_dirs": missing_dirs,
            "unattributed": len(unattributed),
            "content_vs_repo": {
                "identical": content_diff["identical"],
                "size_changed": len(content_diff["size_changed"]),
                "ref_only": len(content_diff["ref_only"]),
                "repo_only": len(content_diff["repo_only"]),
                "size_changed_sample": content_diff["size_changed"][:10],
                "ref_only_sample": content_diff["ref_only"][:10],
            },
            "sha256_sample": len(sample),
            "sha256_mode": sha_mode,
            "sha256_mismatch": len(sha_mismatch),
            "mods": {
                "output_mods": len(out_mods),
                "reference_mods": len(ref_mods),
                "tracked_mods": len(mods_tracked),
                "files_entries": files_count,
                "unowned": unowned[:10],
            },
        }, "modlist": modlist_info},
        "verify_seconds": round(elapsed, 1),
    })

    log("== verify-import ==")
    log(f"输出: {outp.name}  {human(report['output']['size_bytes'])}  条目 {len(out_entries)}")
    if refp:
        log(f"参照: {refp.name}  {human(report['reference']['size_bytes'])}  条目 {len(ref_entries)}")
    mi = report["checks"]["manifest"]["info"]
    log(f"manifest: {out_manifest.get('name')} v{mi.get('version')} "
        f"mc={mi.get('mc_version')} loader={mi.get('loader_id')} files={mi.get('files_count')}")
    if mi.get("files_reference") is not None:
        log(f"  files vs 参照: 相同 {mi['files_identical']} / 新增 {mi['files_added']} / "
            f"减少 {mi['files_removed']}（版本演进，不判 fail）")
    ov = report["checks"]["overrides"]
    log(f"overrides: 产出 {ov['output_files']} 文件；参照 {ov['reference_files']}；"
        f"垃圾 {ov['junk_found']}；结构缺失 {len(ov['missing_dirs'])}；无法归属 {ov['unattributed']}")
    cv = ov["content_vs_repo"]
    log(f"  内容层 vs 仓库: 相同 {cv['identical']} / 改大小 {cv['size_changed']} / "
        f"仅参照 {cv['ref_only']} / 仅仓库 {cv['repo_only']}")
    log(f"  sha256 {ov['sha256_mode']}: 比对 {ov['sha256_sample']} 不一致 "
        f"{ov['sha256_mismatch']}")
    bi = report["checks"]["buildinfo"]["info"]
    if bi.get("present"):
        log(f"  sidecar: {Path(bi['path']).name}  tracked mods {bi.get('tracked_mods')} "
            f"覆盖 {bi.get('covered_mods')} / files {bi.get('files_pairs')} vs manifest "
            f"{bi.get('manifest_pairs')} / overrides_mods {bi.get('overrides_mods')} vs "
            f"包内 {bi.get('package_mods')}")
    else:
        log(f"  sidecar: 缺失（{Path(bi['path']).name}）")
    md = ov["mods"]
    log(f"  mods: 产出 {md['output_mods']} / 参照 {md['reference_mods']} / "
        f"仓库 tracked {md['tracked_mods']} / files {md['files_entries']} / "
        f"无法归属 {len(unowned)}")
    if modlist_info:
        log(f"modlist: {modlist_info.get('output_items')} 项（参照 "
            f"{modlist_info.get('reference_items', '-')}）；files 一致 "
            f"{modlist_info.get('files_count_match')}"
            + (f"，slug 相同 {modlist_info['slug_identical']} / 增 {modlist_info['slug_added']}"
               f" / 减 {modlist_info['slug_removed']}" if "slug_added" in modlist_info else ""))
    for w in warnings:
        log("WARN: " + w)
    for p in problems:
        log("FAIL: " + p)
    log(f"结果: {verdict}  ({elapsed:.1f}s)")

    if args.report:
        Path(args.report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log(f"报告: {args.report}")
    return 0 if verdict == "PASS" else 2


# ---------------------------------------------------------------------------
# selftest / CLI
# ---------------------------------------------------------------------------

SELFTEST_NAME_CASES = (
    # (仓库内文件名, 期望 canonical 名)
    ("【优化】rhenium-1.1.0+neo.jar", "rhenium-1.1.0+neo.jar"),
    ("[对话框] chatbox-neoforge-1.21.1-1.1.5.1.jar", "chatbox-neoforge-1.21.1-1.1.5.1.jar"),
    ("[龙之生存：星辰龙] star_dragon-2.1.2.jar", "star_dragon-2.1.2.jar"),
    ("[DLC] DistantHorizons-3.2.0-b-1.21.1-fabric-neoforge.jar.disabled",
     "DistantHorizons-3.2.0-b-1.21.1-fabric-neoforge.jar"),
    ("CrystcursedDragon-DragonSurvival-1.2.1.jar", "CrystcursedDragon-DragonSurvival-1.2.1.jar"),
    ("【前置】【通用】Some-Mod-1.0.jar", "Some-Mod-1.0.jar"),
)


SCENARIO_CFG = "config/probe.cfg"
SCENARIO_DISABLED_MOD = "mods/[DLC] selftest-optional-2.0.jar.disabled"
SCENARIO_SHADER = "shaderpacks/selftest-shader-v1.zip"
SCENARIO_SHADER_IN_ZIP = "overrides/shaderpacks/selftest-shader-v1.zip"


def _scenario_expect(cond, msg: str) -> None:
    if not cond:
        raise SystemExit("selftest 场景失败: " + msg)


def _scenario_commit(repo: Path, msg: str) -> None:
    ident = ("-c", "user.email=selftest@example.invalid", "-c", "user.name=selftest")
    git(repo, *ident, "add", "-A")
    git(repo, *ident, "commit", "-q", "-m", msg)


def _make_scenario_repo(root: Path, logo_src: Path) -> Path:
    """临时 git 仓库：3 个 mod（普通 / .disabled / 记得删）+ 1 光影 + config。"""
    repo = root / "repo"
    for d in ("config", "mods", "shaderpacks", "tools/modpack/assets"):
        (repo / d).mkdir(parents=True, exist_ok=True)
    shutil.copy2(logo_src, repo / "tools/modpack/assets/beloong_logo.png")
    (repo / SCENARIO_CFG).write_text("probe=1\nkey=value\n", encoding="utf-8")
    (repo / "config" / "probe.properties").write_text("a=b\n", encoding="utf-8")
    (repo / "options.txt").write_text("lang:zh_cn\n", encoding="utf-8")
    (repo / "mods" / "selftest-private-1.0.jar").write_bytes(b"PK\x03\x04selftest-jar")
    (repo / SCENARIO_DISABLED_MOD).write_bytes(b"PK\x03\x04selftest-disabled")
    (repo / "mods" / "记得删 selftest-removed-9.9.jar").write_bytes(b"PK\x03\x04selftest-removed")
    (repo / SCENARIO_SHADER).write_bytes(b"PK\x03\x04selftest-shader")
    (repo / "CHANGELOG.md").write_text("# 更新日志\n\n## [9.9]\n- 自测场景\n", encoding="utf-8")
    (repo / "README.md").write_text("# selftest\n", encoding="utf-8")
    git(repo, "init", "-q")
    _scenario_commit(repo, "selftest scenario")
    return repo


def _scenario_build(imp: ImportRules, repo: Path, out: Path, ver: str,
                    cfmap_path: Path, pw_bin: Path) -> Path:
    args = argparse.Namespace(repo=str(repo), ref="HEAD", out=str(out), version=ver,
                              cf_map=str(cfmap_path), packwiz=str(pw_bin),
                              no_detect=True, report=None)
    rc = cmd_build_import(args, imp)
    _scenario_expect(rc == 0, f"build-import 返回 {rc}")
    zips = sorted(out.glob("*.zip"))
    _scenario_expect(len(zips) == 1, f"{out} 下 zip 数 {len(zips)} != 1")
    return zips[0]


def _scenario_verify(imp: ImportRules, repo: Path, out_zip: Path,
                     report_path: Path) -> tuple[int, dict]:
    args = argparse.Namespace(repo=str(repo), ref="HEAD", output=str(out_zip),
                              reference=None, self_check=True, sha_sample=None,
                              buildinfo=None, report=str(report_path))
    rc = cmd_verify_import(args, imp)
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    return rc, rep


def _selftest_scenarios(real_repo: Path, imp: ImportRules,
                        cfmap_path: Path, pw_bin: Path) -> None:
    """端到端场景（临时仓库，不联网）：F6 正向 + F3/F4 两条负向。

    ① 截断 tracked config → --self-check 全量哈希必须 FAIL（F4）；
    ② 包里缺一个 mod → sidecar 覆盖/对拍必须 FAIL（F3）；
    ③ 未命中 cf_map 的光影回退 overrides/ → build + self-check PASS（F6 不误杀）。
    """
    root = Path(tempfile.mkdtemp(prefix="beloong-selftest-"))
    try:
        logo_src = real_repo / imp.assets()["logo"]
        srepo = _make_scenario_repo(root, logo_src)

        zp = _scenario_build(imp, srepo, root / "d1", "9.9", cfmap_path, pw_bin)
        side = zp.with_name(zp.name + ".buildinfo.json")
        _scenario_expect(side.is_file(), "build 未产出 sidecar（<zip>.buildinfo.json）")
        bi = json.loads(side.read_text(encoding="utf-8"))
        with zipfile.ZipFile(zp) as zf:
            names = set(zf.namelist())
        _scenario_expect(SCENARIO_SHADER_IN_ZIP in names,
                         f"未命中光影未回退到 {SCENARIO_SHADER_IN_ZIP}")
        _scenario_expect(len(bi.get("excluded") or []) == 1,
                         f"sidecar.excluded 应为 1 个（记得删），实际 {bi.get('excluded')}")
        _scenario_expect(len(bi.get("overrides_mods") or []) == 2,
                         f"sidecar.overrides_mods 应为 2 个，实际 {bi.get('overrides_mods')}")
        rc, rep = _scenario_verify(imp, srepo, zp, root / "r1.json")
        _scenario_expect(rc == 0, "光影回退场景 self-check 应 PASS，"
                                  f"实际 rc={rc} problems={rep['problems'][:3]}")

        # ② 包里缺一个 mod（删 overrides/mods 里的 disabled jar）→ FAIL
        z2 = root / "d2" / zp.name
        z2.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp) as zin, zipfile.ZipFile(z2, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == "overrides/" + SCENARIO_DISABLED_MOD:
                    continue
                zout.writestr(item, zin.read(item.filename))
        (z2.with_name(z2.name + ".buildinfo.json")).write_text(
            json.dumps(bi, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rc, rep = _scenario_verify(imp, srepo, z2, root / "r2.json")
        _scenario_expect(rc != 0, "缺 mod 场景应 FAIL，实际 PASS")
        _scenario_expect(any("覆盖率" in p or "overrides_mods" in p for p in rep["problems"]),
                         f"缺 mod 失败原因不含 sidecar 三验: {rep['problems'][:3]}")

        # ① 截断 tracked config（大小变、内容变）→ 全量 sha256 必须抓住
        (srepo / SCENARIO_CFG).write_text("probe=1\n", encoding="utf-8")
        _scenario_commit(srepo, "truncate config")
        rc, rep = _scenario_verify(imp, srepo, zp, root / "r3.json")
        _scenario_expect(rc != 0, "截断 config 场景应 FAIL，实际 PASS")
        _scenario_expect(any(p.startswith("sha256") for p in rep["problems"]),
                         f"截断 config 失败原因不含 sha256: {rep['problems'][:3]}")
        log("scenarios: 光影回退 PASS / 缺 mod FAIL / 截断 config FAIL —— 3 例符合预期")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def cmd_selftest(args, imp: ImportRules) -> int:
    """cf_map / 文件名规范化 / packwiz 二进制自检（不联网）。"""
    repo = resolve_repo(args.repo)
    pw_cfg = imp.packwiz_cfg()
    cfmap_path = args.cf_map or _resolve_tool_path(repo, pw_cfg["cf_map"])
    cfmap = CFMap.load(cfmap_path)
    log(f"cf_map: {cfmap_path}  {len(cfmap.entries)} 条"
        f"（mods {len(cfmap.entries_for('mods'))} / shaderpacks "
        f"{len(cfmap.entries_for('shaderpacks'))} / resourcepacks "
        f"{len(cfmap.entries_for('resourcepacks'))}）")
    if cfmap.mc_version != imp.mc_version or cfmap.loader_id != imp.loader_id:
        raise SystemExit(f"cf_map 的 mc/loader 与本包不一致: {cfmap.mc_version} / {cfmap.loader_id}")
    for target in ("mods", "shaderpacks", "resourcepacks"):
        entries = cfmap.entries_for(target)
        missing = [x for x in entries if not (x.get("project_id") and x.get("file_id"))]
        if missing:
            raise SystemExit(f"cf_map {target} 有 {len(missing)} 条缺 project_id/file_id")

    for name, expect in SELFTEST_NAME_CASES:
        got = canonical_jar_name(name, imp.exclude_jar_prefixes())
        if got != expect:
            raise SystemExit(f"canonical_jar_name 自检失败: {name!r} → {got!r} 期望 {expect!r}")
    for name in ("记得删 ProbeJS-8.0.3.jar", "记得删 worldedit-mod-7.3.8.jar"):
        if not is_removed_jar(name, imp.exclude_jar_prefixes()):
            raise SystemExit(f"排除前缀自检失败: {name!r} 应判为排除")

    # files[] 唯一性（cf_map 内部不应有重复 (projectID,fileID)）
    pairs = [(int(e["project_id"]), int(e["file_id"])) for e in cfmap.entries]
    if len(pairs) != len(set(pairs)):
        raise SystemExit("cf_map 存在重复 (project_id,file_id)")
    log(f"cf_map 唯一 (projectID,fileID) {len(pairs)} 条；文件名规范化 {len(SELFTEST_NAME_CASES)} 例 PASS")

    pw_bin = Path(args.packwiz) if args.packwiz else _resolve_tool_path(repo, pw_cfg["bin"])
    if not pw_bin.is_file():
        raise SystemExit(f"packwiz 二进制不存在: {pw_bin}")
    if not os.access(pw_bin, os.X_OK):
        raise SystemExit(f"packwiz 二进制不可执行（chmod +x）: {pw_bin}")
    got_sha = sha256_file(pw_bin)
    expect_sha = (pw_cfg.get("bin_sha256") or "").lower()
    if expect_sha and got_sha != expect_sha:
        raise SystemExit(f"packwiz 二进制 sha256 不符: {got_sha} 期望 {expect_sha}")
    log(f"packwiz: {pw_bin}  sha256 {got_sha}")
    log("场景测试（临时仓库，不联网）…")
    _selftest_scenarios(repo, imp, Path(cfmap_path), Path(pw_bin))
    log("selftest PASS")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="import_build.py",
                                description="BeLoong CurseForge 导入包构建与校验")
    p.add_argument("--rules", default=None, help="rules.json 路径（默认同目录）")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build-import", help="构建 CurseForge 导入包")
    b.add_argument("--repo", default=".", help="仓库路径")
    b.add_argument("--ref", default="HEAD", help="git ref（默认 HEAD）")
    b.add_argument("--out", default=None, help="输出 zip（默认 『化龍』导入包-<ver>.zip）")
    b.add_argument("--version", default=None, help="版本号（默认取 CHANGELOG）")
    b.add_argument("--cf-map", default=None,
                   help="cf_map.json 路径（默认 import_rules.json 的 packwiz.cf_map）")
    b.add_argument("--packwiz", default=None,
                   help="packwiz 二进制路径（默认 import_rules.json 的 packwiz.bin）")
    b.add_argument("--no-detect", action="store_true",
                   help="跳过 packwiz 指纹解析：cf_map 未命中的 jar 全部进 overrides/mods/")
    b.add_argument("--report", default=None, help="写出构建摘要 JSON")
    b.set_defaults(func=cmd_build_import)

    v = sub.add_parser("verify-import", help="校验导入包")
    v.add_argument("--output", required=True, help="待校验 zip")
    v.add_argument("--reference", default=None, help="参照导入包 zip")
    v.add_argument("--repo", default=".", help="仓库路径")
    v.add_argument("--ref", default="HEAD", help="git ref（默认 HEAD）")
    v.add_argument("--self-check", action="store_true",
                   help="无参照包时：垃圾=0 / overrides 全量 sha256 对拍仓库 / sidecar 三验")
    v.add_argument("--sha-sample", type=int, default=None,
                   help="sha256 抽样数（仅 --reference 模式，默认 200；--self-check 全量比对）")
    v.add_argument("--buildinfo", default=None,
                   help="构建 sidecar 路径（默认 <zip>.buildinfo.json）")
    v.add_argument("--report", default=None, help="报告 JSON 路径")
    v.set_defaults(func=cmd_verify_import)

    s = sub.add_parser("selftest", help="cf_map / 文件名规范化 / packwiz 自检（不联网）")
    s.add_argument("--repo", default=".", help="仓库路径")
    s.add_argument("--cf-map", default=None, help="cf_map.json 路径")
    s.add_argument("--packwiz", default=None, help="packwiz 二进制路径")
    s.set_defaults(func=cmd_selftest)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    rules = Rules.load(args.rules)
    imp = ImportRules(rules)
    try:
        return args.func(args, imp)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
