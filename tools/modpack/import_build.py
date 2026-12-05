#!/usr/bin/env python3
"""BeLoong（化龍）CurseForge『导入包』构建与校验工具。

子命令
------
build-import   仓库 tracked 内容 + CurseForge 指纹解析 → 『化龍』导入包-<ver>.zip
verify-import  导入包与参照包 / 仓库对拍，出 JSON 报告（--self-check 无参照包模式）

导入包结构（PCL2-CE `_DetectModpackType` 判定：zip 根有 manifest.json 且
manifestType=minecraftModpack → CurseForge type 0；PCL 解包后把 overrides/ 拷进
实例目录，files 按 projectID/fileID 下载）：

    manifest.json                      CF 清单（name/version/minecraft/files/…）
    modlist.html                       人类可读模组清单（CF 项目链接）
    profileImage/beloong_logo.png      包图标（静态资产，逐字节固定）
    overrides/…                        白名单内容层（config/kubejs/template/hotai/ldlib2/options.txt）
    overrides/mods/…                   未命中 CF 的 jar + 全部 .disabled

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
import struct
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

TOOL_VERSION = 1
CHUNK = 1 << 20
# CurseForge 指纹：murmur2 之前先剔除这 4 个空白字节（CF 官方客户端行为）
CF_WHITESPACE = bytes((9, 10, 13, 32))
_MURMUR_M = 0x5BD1E995
_MASK32 = 0xFFFFFFFF
VER_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]*")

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
# 指纹
# ---------------------------------------------------------------------------

def murmur2(data: bytes, seed: int = 1) -> int:
    """MurmurHash2（32 位，结果按无符号）。"""
    h = (seed ^ len(data)) & _MASK32
    n = len(data)
    nblocks = n >> 2
    for (k,) in struct.iter_unpack("<I", memoryview(data)[:nblocks << 2]):
        k = (k * _MURMUR_M) & _MASK32
        k ^= k >> 24
        k = (k * _MURMUR_M) & _MASK32
        h = ((h * _MURMUR_M) & _MASK32) ^ k
    tail = data[nblocks << 2:]
    if len(tail) == 3:
        h ^= tail[2] << 16
    if len(tail) >= 2:
        h ^= tail[1] << 8
    if len(tail) >= 1:
        h ^= tail[0]
    if tail:
        h = (h * _MURMUR_M) & _MASK32
    h ^= h >> 13
    h = (h * _MURMUR_M) & _MASK32
    h ^= h >> 15
    return h & _MASK32


def cf_fingerprint_bytes(data: bytes) -> int:
    """CurseForge 文件指纹 = murmur2(剔空白后的字节, seed=1)。"""
    return murmur2(data.translate(None, CF_WHITESPACE), 1)


def cf_fingerprint_file(path: str | os.PathLike) -> int:
    with open(path, "rb") as fh:
        return cf_fingerprint_bytes(fh.read())


# 指纹自检向量（回归用）。来源：`murmur2(seed=1)` 在本实现先对真实 CurseForge 文件
# 做过端到端校验之后生成，作为「别再改坏」的回归基线：
#   * 端到端校验：lithostitched-1.7.13-neoforge-21.1.jar（projectID 936015 / fileID 8378498，
#     852,541B）。CF API 的 fileFingerprint=1246622412，本实现算得同一值。
#     该 jar 内含大量空格/换行，命中即同时证明「按 9/10/13/32 剔空白」正确。
#   * 空串向量可手算复核：h=1^0=1 → h=h*m=0x5BD1E995 → h ^= h>>15（0xB7A3）= 0x5BD15E36。
SELFTEST_CASES = (
    ("empty", b"", 0x5BD15E36),
    ("hello", b"hello", 0xA631918E),
    ("abc", b"abc", 0x60A4FCC1),
)


def selftest_murmur2() -> list[dict]:
    """指纹算法自检：定值向量 + 空白剔除一致性。失败抛 SystemExit。"""
    out = []
    for name, data, expect in SELFTEST_CASES:
        got = murmur2(data, 1)
        if got != expect:
            raise SystemExit(f"murmur2 自检失败: {name} got=0x{got:08X} expect=0x{expect:08X}")
        out.append({"case": name, "value": f"0x{got:08X}"})
    if cf_fingerprint_bytes(b"a b\tc\nd\re ") != cf_fingerprint_bytes(b"abcde"):
        raise SystemExit("murmur2 自检失败: 空白剔除（0x09/0x0a/0x0d/0x20）不一致")
    out.append({"case": "whitespace-strip", "value": "ok"})
    return out


# ---------------------------------------------------------------------------
# CurseForge API
# ---------------------------------------------------------------------------

class CurseForge:
    """极简 CF API 客户端（只用到 /fingerprints 与 /mods/{id}）。"""

    def __init__(self, cfg: dict, api_key: str | None, api_base: str | None = None):
        self.base = (api_base or cfg["api_base"]).rstrip("/")
        self.key = api_key
        self.timeout = int(cfg.get("timeout", 60))
        self.batch = int(cfg.get("fingerprint_batch", 128))
        self.user_agent = cfg.get("user_agent", "BeLoong-modpack-tools/1")

    def _request(self, path: str, payload: dict | None = None) -> dict:
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.key:
            headers["x-api-key"] = self.key
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data else "GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def fingerprint_matches(self, fingerprints: list[int]) -> dict:
        """返回 {"exact": {fp: {"projectID","fileID","fileName","displayName"}},
        "unmatched": [...], "partial": {fp: ...}}。"""
        exact: dict[int, dict] = {}
        unmatched: list[int] = []
        partial: dict[int, dict] = {}
        for i in range(0, len(fingerprints), self.batch):
            chunk = fingerprints[i:i + self.batch]
            body = self._request("/fingerprints", {"fingerprints": chunk})
            data = body.get("data") or {}
            for item in data.get("exactMatches") or []:
                f = item.get("file") or {}
                fp = f.get("fingerprint")
                pid = f.get("modId", item.get("modId"))
                fid = item.get("id", f.get("id"))
                if fp is None or pid is None or fid is None:
                    continue
                exact[int(fp)] = {
                    "projectID": int(pid),
                    "fileID": int(fid),
                    "fileName": f.get("fileName") or "",
                    "displayName": f.get("displayName") or "",
                }
            for m in data.get("partialMatches") or []:
                f = m.get("file") or {}
                fp = f.get("fingerprint")
                if fp is None:
                    continue
                partial[int(fp)] = {
                    "projectID": int(f.get("modId", 0)),
                    "fileID": int(m.get("id", f.get("id", 0))) or None,
                    "fileName": f.get("fileName") or "",
                    "displayName": f.get("displayName") or "",
                }
            unmatched.extend(int(x) for x in (data.get("unmatchedFingerprints") or []))
        return {"exact": exact, "unmatched": unmatched, "partial": partial}

    def mod_info(self, project_id: int) -> dict | None:
        try:
            body = self._request(f"/mods/{project_id}")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
            return None
        data = body.get("data") or {}
        authors = data.get("authors") or []
        return {
            "name": data.get("name") or f"Project {project_id}",
            "slug": data.get("slug") or "",
            "author": ", ".join(a.get("name", "") for a in authors) or "",
            "links": data.get("links") or {},
        }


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


def _render_modlist(entries: list[dict]) -> bytes:
    lines = ["\ufeff<ul>"]
    for e in entries:
        slug = e.get("slug") or ""
        if slug:
            href = f"https://www.curseforge.com/minecraft/mc-mods/{slug}"
        else:
            href = e.get("links", {}).get("websiteUrl") or \
                f"https://www.curseforge.com/projects/{e['projectID']}"
        name = html.escape(e["name"], quote=False)
        author = html.escape(e["author"], quote=False)
        lines.append(f'<li><a href="{html.escape(href, quote=True)}">'
                     f"{name} (by {author})</a></li>")
    lines.append("</ul>")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _load_fallback_modlist(imp: ImportRules, reference_zip: Path | None,
                           repo: Path, ref: str) -> tuple[bytes, str]:
    """API 不可用 / --no-cf 时的 modlist.html：优先参照包，其次仓库内静态快照。"""
    if reference_zip and reference_zip.is_file():
        with zipfile.ZipFile(reference_zip) as zf:
            return zf.read("modlist.html"), f"reference:{reference_zip.name}"
    asset = imp.assets().get("modlist_fallback")
    if asset:
        path = repo / asset
        if path.is_file():
            return path.read_bytes(), f"asset:{asset}"
        try:
            blob = git(repo, "show", f"{ref}:{asset}", binary=True)
            assert isinstance(blob, bytes)
            return blob, f"asset:{asset}"
        except SystemExit:
            pass
    raise SystemExit("缺少 modlist.html 回退源（--reference 或 assets.modlist_fallback）")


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
    out_zip.parent.mkdir(parents=True, exist_ok=True)

    api_key = os.environ.get(imp.cfg["curseforge"]["api_key_env"])
    no_cf = bool(args.no_cf)
    if not no_cf and not api_key:
        log("WARN: 未设置 CURSEFORGE_API_KEY，自动降级为 --no-cf（files 列表留空）")
        no_cf = True

    selftest_murmur2()

    tracked = git_ls_tree(repo, ref)          # {path: size}
    mods_cfg = imp.mods_cfg()
    mods_dir = mods_cfg["repo_dir"].strip("/") + "/"
    jar_suffix = mods_cfg.get("jar_suffix", ".jar")
    disabled_suffix = mods_cfg.get("disabled_suffix", ".disabled")

    mods_tracked = {p: s for p, s in tracked.items() if p.startswith(mods_dir)}
    split = {p: s for p, s in tracked.items() if not p.startswith(mods_dir)}

    # ---- overrides 内容层（白名单 − 垃圾/运行时排除） ----
    override_files: dict[str, int] = {}
    warnings: list[str] = []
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

    # ---- mods：指纹解析 ----
    jar_names = sorted(p for p in mods_tracked if p.endswith(jar_suffix))
    disabled_names = sorted(p for p in mods_tracked if p.endswith(disabled_suffix))
    other_mods = sorted(p for p in mods_tracked
                        if p not in set(jar_names) | set(disabled_names))
    if other_mods:
        warnings.append(f"mods/ 下非 jar/.disabled 文件 {len(other_mods)} 个，原样入 overrides/mods/: "
                        + ", ".join(Path(p).name for p in other_mods[:5]))

    log(f"仓库 tracked: {len(tracked)} 文件；overrides 内容层 {len(override_files)}；"
        f"mods jar {len(jar_names)} / disabled {len(disabled_names)}")

    exported = None
    tmpdir = None
    try:
        # 需要文件内容：overrides 与未命中 jar 都要原样入包 → 先 git archive 到临时树
        tmpdir = Path(tempfile.mkdtemp(prefix="beloong-import-"))
        export_dir = tmpdir / "export"
        log("git archive 导出 tracked 内容…")
        export_repo(repo, ref, export_dir)

        cf_cfg = imp.cfg["curseforge"]
        client = None if no_cf else CurseForge(cf_cfg, api_key, args.api_base)

        overrides_mods: dict[str, int] = {}
        files_entries: list[dict] = []
        hit_meta: dict[str, dict] = {}
        fps: dict[int, str] = {}
        if jar_names:
            if no_cf:
                log("--no-cf：跳过指纹计算，全部 jar 进 overrides/mods/")
                for p in jar_names:
                    overrides_mods[p] = mods_tracked[p]
            else:
                if client is None:
                    raise SystemExit("内部错误: CurseForge 客户端未初始化")
                log(f"计算 {len(jar_names)} 个 jar 的 CurseForge 指纹…")
                fp_start = time.time()
                for i, p in enumerate(jar_names, 1):
                    fps[cf_fingerprint_file(export_dir / p)] = p
                    if i % 50 == 0:
                        log(f"  指纹 {i}/{len(jar_names)}")
                log(f"  指纹完成 {time.time() - fp_start:.1f}s，去重后 {len(fps)} 个哈希")
                log(f"POST {client.base}/fingerprints（{len(fps)} 个哈希，批 {client.batch}）…")
                try:
                    res = client.fingerprint_matches(list(fps))
                except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
                    log(f"WARN: CurseForge 指纹接口不可用（{exc}），降级为 --no-cf 语义")
                    warnings.append(f"CF 指纹接口失败: {exc}")
                    res = {"exact": {}, "unmatched": list(fps), "partial": {}}
                for fp, meta in res["exact"].items():
                    src = fps.get(fp)
                    if src:
                        hit_meta[src] = meta
                for fp, meta in res["partial"].items():
                    src = fps.get(fp)
                    if src and src not in hit_meta and meta.get("fileID"):
                        hit_meta[src] = meta
                        warnings.append(f"部分匹配（同名异容）: {Path(src).name} → "
                                        f"{meta['projectID']}/{meta['fileID']}")
                seen = set()
                for p in jar_names:
                    meta = hit_meta.get(p)
                    if not meta:
                        overrides_mods[p] = mods_tracked[p]
                        continue
                    key = (meta["projectID"], meta["fileID"])
                    if key in seen:
                        continue
                    seen.add(key)
                    files_entries.append({"projectID": meta["projectID"],
                                          "fileID": meta["fileID"],
                                          "required": True,
                                          "isLocked": False})
                log(f"  CF 命中 {len(hit_meta)}/{len(jar_names)} 个 jar，"
                    f"files 条目 {len(files_entries)}，未命中落 overrides {len(overrides_mods)}")
                # 命中校验：抽 3 个比对 CF 显示名与本地 jar 名
                sample = random.sample(sorted(hit_meta), min(3, len(hit_meta))) if hit_meta else []
                checks = []
                for p in sample:
                    meta = hit_meta[p]
                    local = Path(p).name
                    same = local == meta.get("fileName") or local.endswith(meta.get("fileName", "\0"))
                    checks.append({"jar": local, "cf_fileName": meta.get("fileName"),
                                   "cf_displayName": meta.get("displayName"),
                                   "name_consistent": bool(same)})
                    if not same:
                        warnings.append(f"CF 文件名与本地 jar 名不一致: {local} vs {meta.get('fileName')}")
                if checks:
                    log("  命中校验(3):")
                    for c in checks:
                        log(f"    {c['jar']} ↔ {c['cf_fileName']} "
                            f"({'一致' if c['name_consistent'] else '不一致'})")

        for p in disabled_names:
            overrides_mods[p] = mods_tracked[p]
        for p in other_mods:
            overrides_mods[p] = mods_tracked[p]

        # ---- 组装 staging ----
        stage = tmpdir / "stage"
        stage.mkdir()
        for rel in override_files:
            _stage_hardlink(export_dir / rel, stage / "overrides" / rel)
        for rel in overrides_mods:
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

        # ---- modlist.html ----
        modlist_mode = "fallback"
        if files_entries and client is not None:
            infos = {}
            for e in files_entries:
                info = client.mod_info(e["projectID"])
                if info is None:
                    warnings.append(f"modlist: /mods/{e['projectID']} 拉取失败")
                    infos = None
                    break
                infos[e["projectID"]] = info
            if infos:
                entries = [dict(infos[e["projectID"]], projectID=e["projectID"])
                           for e in files_entries]
                modlist_bytes = _render_modlist(entries)
                modlist_mode = "api"
            else:
                modlist_bytes, modlist_mode = _load_fallback_modlist(
                    imp, Path(args.reference) if args.reference else None, repo, ref)
                warnings.append(f"modlist.html 用回退源（{modlist_mode}）")
        else:
            modlist_bytes, modlist_mode = _load_fallback_modlist(
                imp, Path(args.reference) if args.reference else None, repo, ref)
            if no_cf:
                warnings.append(f"modlist.html 原样复制参照（{modlist_mode}）：--no-cf 未解析 files")
        (stage / "modlist.html").write_bytes(modlist_bytes)

        # ---- manifest.json ----
        files_entries.sort(key=lambda e: (e["projectID"], e["fileID"]))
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
        summary = {
            "tool_version": TOOL_VERSION,
            "version": ver,
            "mode": "no-cf" if not files_entries else "cf",
            "output": str(out_zip),
            "size_bytes": size,
            "entries": entries,
            "files": nfiles,
            "uncompressed_bytes": nbytes,
            "build_seconds": round(elapsed, 1),
            "manifest_sha256": sha256_file(stage / "manifest.json"),
            "cf": {
                "resolved": bool(files_entries),
                "files_entries": len(files_entries),
                "jar_hits": len(hit_meta),
                "jar_total": len(jar_names),
                "overrides_mods": len(overrides_mods),
            },
            "modlist_mode": modlist_mode,
            "override_files": len(override_files),
            "skipped_junk": len(skipped_junk),
            "warnings": warnings,
        }
        log("")
        log(f"完成: {out_zip}  {human(size)}  {entries} 条目 / {nfiles} 文件  {elapsed:.1f}s")
        log(f"  overrides 内容层 {len(override_files)}；overrides/mods {len(overrides_mods)}；"
            f"files {len(files_entries)}")
        if not files_entries:
            log("  WARN: files 列表未解析（--no-cf），导入时需 PCL 自行下载或由 overrides 提供 jar")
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
    unattributed = []
    for p in out_ov:
        if p in ref_ov:
            continue
        repo_path = p  # overrides 内路径与仓库相对路径同构（白名单即仓库路径）
        if repo_path in tracked and override_rel(imp, repo_path):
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

    # ---------- ③ 同名同大小抽样 sha256（流式比对，内存只占单文件） ----------
    sample_n = int(args.sha_sample or imp.cfg.get("sha256_sample", 200))
    candidates = [p for p, s in out_ov.items() if p in ref_ov and ref_ov[p] == s and p in tracked]
    if not candidates:  # 自检模式：与仓库同大小文件比对
        candidates = [p for p, s in out_ov.items() if p in tracked and tracked[p] == s]
    random.seed(20240808)
    sample = sorted(random.sample(candidates, min(sample_n, len(candidates))))
    sha_mismatch = _sha_compare(outp, imp.cfg["overrides_dir"].rstrip("/") + "/", sample,
                               repo, ref)
    if sha_mismatch:
        problems.append(f"sha256 抽样不一致 {len(sha_mismatch)} 项: "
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

    # modlist.html 差异（内容层：模式相关，不判 fail）
    modlist_info = {}
    if "modlist.html" in out_entries:
        out_ml = _zip_read(outp, ["modlist.html"])["modlist.html"].decode("utf-8", "replace")
        modlist_info["output_items"] = out_ml.count("<li>")
        modlist_info["has_bom"] = out_ml.startswith("\ufeff")
        if refp and "modlist.html" in ref_entries:
            ref_ml = _zip_read(refp, ["modlist.html"])["modlist.html"].decode("utf-8", "replace")
            modlist_info["reference_items"] = ref_ml.count("<li>")
            modlist_info["structure_ok"] = (out_ml.startswith("\ufeff<ul>")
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
        "mode": "cf" if (out_manifest.get("files") or []) else "no-cf",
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
            "sha256_mismatch": len(sha_mismatch),
            "mods": {
                "output_mods": len(out_mods),
                "reference_mods": len(ref_mods),
                "tracked_mods": len(mods_tracked),
                "cf_files_entries": len(out_manifest.get("files") or []),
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
    log(f"  sha256 抽样 {ov['sha256_sample']} 不一致 {ov['sha256_mismatch']}")
    md = ov["mods"]
    log(f"  mods: 产出 {md['output_mods']} / 参照 {md['reference_mods']} / "
        f"仓库 tracked {md['tracked_mods']} / files {md['cf_files_entries']} / 无法归属 {len(unowned)}")
    if modlist_info:
        log(f"modlist: {modlist_info.get('output_items')} 项（参照 "
            f"{modlist_info.get('reference_items', '-')}）"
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
# CLI
# ---------------------------------------------------------------------------

def cmd_selftest(args: argparse.Namespace, imp: ImportRules) -> int:
    """指纹算法自检：定值回归向量 + 空白剔除一致性。"""
    for item in selftest_murmur2():
        log(f"  {item['case']}: {item['value']}")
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
    b.add_argument("--no-cf", action="store_true",
                   help="不解析 CF 指纹：files=[]，全部 jar 进 overrides/mods/")
    b.add_argument("--reference", default=None,
                   help="参照导入包 zip（--no-cf 时用于复制 modlist.html）")
    b.add_argument("--api-base", default=None, help="覆盖 CF API base（调试/代理用）")
    b.add_argument("--report", default=None, help="写出构建摘要 JSON")
    b.set_defaults(func=cmd_build_import)

    v = sub.add_parser("verify-import", help="校验导入包")
    v.add_argument("--output", required=True, help="待校验 zip")
    v.add_argument("--reference", default=None, help="参照导入包 zip")
    v.add_argument("--repo", default=".", help="仓库路径")
    v.add_argument("--ref", default="HEAD", help="git ref（默认 HEAD）")
    v.add_argument("--self-check", action="store_true",
                   help="无参照包时：垃圾=0 / overrides 与仓库白名单对拍 / 抽样 sha256")
    v.add_argument("--sha-sample", type=int, default=None, help="sha256 抽样数（默认 200）")
    v.add_argument("--report", default=None, help="报告 JSON 路径")
    v.set_defaults(func=cmd_verify_import)

    s = sub.add_parser("selftest", help="指纹算法自检（回归向量）")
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
