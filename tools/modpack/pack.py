#!/usr/bin/env python3
"""BeLoong（化龍）整合包打包工具。

子命令
------
build-base  从作者发布的懒人包 zip 中抽出「静态层」，产出可长期复用的 base zip + manifest。
build       把 base zip 与仓库 tracked 内容合成一份完整懒人包 zip。
verify      把产出 zip 与参照 zip / 仓库 tracked 做结构与内容对拍，出 JSON 报告。

设计约束
--------
* 纯标准库，Python >= 3.10。
* 所有规则（白名单、垃圾清单、版本号来源、sha 策略）来自同目录 rules.json。
* 不做 git 写操作；只调用 `git archive` / `git ls-tree` 读取仓库。
"""

from __future__ import annotations

import argparse
import hashlib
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
import zipfile
from fnmatch import fnmatch
from collections import Counter, OrderedDict
from pathlib import Path, PurePosixPath

TOOL_VERSION = 1
CHUNK = 1 << 20
# 产出 zip 的固定时间戳：让同一输入产出同一条目元数据，便于比对。
ZIP_TIMESTAMP = (2024, 8, 8, 0, 0, 0)
ZIP_FILE_ATTR = 0o644 << 16
ZIP_DIR_ATTR = (0o40755 << 16) | 0x10

DEFAULT_RULES = Path(__file__).resolve().with_name("rules.json")

# 分类标签（同时作为 base manifest 的 source 标记）
CLS_LAUNCHER = "launcher"
CLS_ASSETS = "assets"
CLS_LIBRARIES = "libraries"
CLS_INSTANCE_STATIC = "instance-static"
CLS_GITIGNORED = "gitignored-content"
CLS_CONTENT = "content-layer"
CLS_JUNK = "junk"
CLS_EXCLUDED = "excluded-from-base"
CLS_EXCLUDED_DIR = "excluded-parent-dir"
CLS_ROOT = "root"
CLS_UNKNOWN = "unknown"

BASE_CLASSES = (CLS_LAUNCHER, CLS_ASSETS, CLS_LIBRARIES, CLS_INSTANCE_STATIC,
                CLS_GITIGNORED, CLS_ROOT)


def log(msg: str = "") -> None:
    print(msg, flush=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.2f}{unit}"
        n /= 1000.0
    return f"{n:.2f}TB"


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------

class Rules:
    def __init__(self, data: dict, path: Path):
        self.data = data
        self.path = path

    @classmethod
    def load(cls, path: str | os.PathLike | None) -> "Rules":
        p = Path(path) if path else DEFAULT_RULES
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return cls(data, p)

    def __getitem__(self, key):
        return self.data[key]

    @property
    def ref_top(self) -> str:
        return self.data["reference"]["top_dir"]

    @property
    def ref_token(self) -> str:
        return self.data["reference"]["name_token"]

    def out_top(self, ver: str) -> str:
        return self.data["reference"]["output_top_dir_template"].format(ver=ver)

    @property
    def token_prefix(self) -> str:
        return self.data["reference"].get("token_prefix", "BeLoong ")

    def out_token(self, ver: str) -> str:
        return self.token_prefix + ver

    def out_zip_name(self, ver: str) -> str:
        return self.data["reference"]["output_zip_template"].format(ver=ver)

    def version_dir(self, ver: str) -> str:
        return self.data["reference"]["version_dir_template"].format(ver=ver)

    @property
    def ref_version(self) -> str:
        return self.ref_token[len(self.token_prefix):]

    @property
    def ref_version_dir(self) -> str:
        return self.version_dir(self.ref_version)

    def whitelist(self) -> list[dict]:
        return self.data["instance"]["content_whitelist"]

    def target(self, entry: dict, ver: str) -> str:
        return entry["target"].format(ver=ver, token=self.out_token(ver))


def remap_name(name: str, ref_top: str, ref_token: str, out_top: str, out_token: str) -> str:
    """把参照 zip 里的版本字面量映射到目标版本。

    * 顶层目录 ``BeLoong-1.4`` → ``BeLoong-<ver>``
    * 路径段等值 ``BeLoong 1.4`` → ``BeLoong <ver>``
    * 以 ``BeLoong 1.4`` 开头且后接 ``- . _ 空格`` 的段（如 ``BeLoong 1.4-natives``、
      ``BeLoong 1.4.jar``）只替换前缀
    """
    if name == ref_top:
        return out_top
    if not name.startswith(ref_top + "/"):
        raise ValueError(f"路径不在参照顶层目录 {ref_top}/ 之下: {name}")
    rest = name[len(ref_top) + 1:]
    if rest == "":
        return out_top + "/"
    segs = rest.split("/")
    mapped = []
    for seg in segs:
        if seg == ref_token:
            mapped.append(out_token)
        elif (seg.startswith(ref_token) and len(seg) > len(ref_token)
              and seg[len(ref_token)] in "-._ "):
            mapped.append(out_token + seg[len(ref_token):])
        else:
            mapped.append(seg)
    return out_top + "/" + "/".join(mapped)


def _glob_contains(rel: str, glob: str) -> bool:
    """rel 命中 glob，或 rel 位于命中 glob 的某个上级目录之下。"""
    if fnmatch(rel, glob):
        return True
    parts = rel.split("/")
    for i in range(1, len(parts)):
        if fnmatch("/".join(parts[:i]), glob):
            return True
    return False


class Classifier:
    """把 zip 成员路径归入：launcher / assets / libraries / instance-static /
    gitignored-content / content-layer / junk / root / unknown。"""

    def __init__(self, rules: Rules, token: str):
        self.rules = rules
        self.token = token
        self.top = rules.ref_top
        inst = rules["instance"]
        self.version_prefix = f".minecraft/versions/{token}/"
        self.sibling_static_dirs = {
            d.format(token=token) for d in inst.get("sibling_static_dirs", [])}
        self.junk_dirs = [d.strip("/") for d in inst["junk_dirs"]]
        self.junk_files = set(inst["junk_files"])
        self.junk_globs = list(inst.get("junk_globs", []))
        self.static_dirs = [d.format(token=token) for d in inst["static_dirs"]]
        self.gitignored = [p.strip("/") for p in inst["gitignored_content"]]
        self.excluded = [(e["path"].format(token=token,
                                           ver=token[len(rules.token_prefix):]).strip("/"),
                          e.get("reason", "excluded"))
                         for e in inst.get("excluded_from_base", [])]
        self.excluded_siblings = {
            d.format(token=token) for d in inst.get("excluded_siblings", [])}
        self.content_dirs = [
            e["target"].format(token=token, ver=token[len(rules.token_prefix):])
            for e in rules.whitelist() if e["type"] == "dir"]
        self.content_files = {
            e["target"].format(token=token, ver=token[len(rules.token_prefix):])
            for e in rules.whitelist() if e["type"] == "file"}
        self.structural_dirs = {p.strip("/") for p in rules["structural_dirs"]}

    def classify(self, name: str) -> tuple[str, str, str | None]:
        """返回 (分类, 相对路径, 类别说明)。"""
        top = self.top
        if name == top or name == top + "/":
            return CLS_ROOT, "", None
        if not name.startswith(top + "/"):
            return CLS_UNKNOWN, name, None
        rel = name[len(top) + 1:]

        if rel.startswith(self.version_prefix):
            vrel = rel[len(self.version_prefix):]
            return self._classify_instance(vrel)

        if rel.rstrip("/") in self.structural_dirs:
            return CLS_ROOT, rel, "structural"

        if rel.startswith(".minecraft/versions/"):
            # versions/ 下的同级目录：排除的运行产物（<token>-natives）或静态件
            after = rel[len(".minecraft/versions/"):]
            head = after.split("/")[0]
            if head in self.excluded_siblings:
                return CLS_EXCLUDED, rel, "runtime-artifact"
            if head in self.sibling_static_dirs:
                return CLS_INSTANCE_STATIC, rel, head
            return CLS_UNKNOWN, rel, None

        if rel.startswith(".minecraft/assets/"):
            return CLS_ASSETS, rel, None
        if rel.startswith(".minecraft/libraries/"):
            return CLS_LIBRARIES, rel, None
        if rel.rstrip("/") in self.rules["runtime_static_files"]:
            return CLS_LAUNCHER, rel, None

        for entry in self.rules["launcher"]:
            if rel == entry or rel == entry + "/" or rel.startswith(entry + "/"):
                return CLS_LAUNCHER, rel, None
        return CLS_UNKNOWN, rel, None

    def _classify_instance(self, vrel: str) -> tuple[str, str, str | None]:
        if vrel == "":
            # 版本目录本身
            return CLS_INSTANCE_STATIC, vrel, "version-dir"
        rel = vrel.rstrip("/")
        head = rel.split("/")[0]
        if head in self.junk_dirs:
            return CLS_JUNK, vrel, head
        if rel in self.junk_files:
            return CLS_JUNK, vrel, "file:" + rel
        for g in self.junk_globs:
            if _glob_contains(rel, g):
                return CLS_JUNK, vrel, "glob:" + g
        for p, reason in self.excluded:
            if rel == p or rel.startswith(p + "/"):
                return CLS_EXCLUDED, vrel, reason
        # 只被部分排除的父目录（例如 CustomSkinLoader/ 下仅 Core/ 被排除）：
        # base 不需要空骨架，但产出里合法存在，单列一类以免误报「误带入」。
        for p, reason in self.excluded:
            if p.startswith(rel + "/"):
                return CLS_EXCLUDED_DIR, vrel, reason
        if head in self.static_dirs:
            return CLS_INSTANCE_STATIC, vrel, head
        for g in self.gitignored:
            if rel == g or rel.startswith(g + "/"):
                return CLS_GITIGNORED, vrel, g
        # gitignored 路径的上级目录（如 data/、data/serilum/、defaultconfigs/）也归为
        # gitignored-content，让 base 保留目录骨架
        for g in self.gitignored:
            if g.startswith(rel + "/"):
                return CLS_GITIGNORED, vrel, g
        if head in self.content_dirs:
            return CLS_CONTENT, vrel, head
        if rel in self.content_files:
            return CLS_CONTENT, vrel, rel
        return CLS_UNKNOWN, vrel, None


# ---------------------------------------------------------------------------
# git 辅助
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# build-base
# ---------------------------------------------------------------------------

def cmd_build_base(args, rules: Rules) -> int:
    ref_zip = Path(args.reference).resolve()
    out_zip = Path(args.out).resolve()
    manifest_path = Path(args.manifest).resolve() if args.manifest else \
        out_zip.with_name(out_zip.name + ".manifest.json")
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    clf = Classifier(rules, rules.ref_token)
    members: list[dict] = []
    excluded: list[dict] = []
    counts = Counter()
    excl_counts = Counter()
    excl_bytes = 0
    part = out_zip.with_name(out_zip.name + ".part")
    t0 = time.time()

    with zipfile.ZipFile(ref_zip) as zf, zipfile.ZipFile(
            part, "w", zipfile.ZIP_DEFLATED, compresslevel=args.compresslevel,
            allowZip64=True) as zo:
        infos = zf.infolist()
        log(f"[build-base] 参照包 {ref_zip} 共 {len(infos)} 条目，开始抽取静态层…")
        for idx, info in enumerate(infos, 1):
            name = info.filename
            cls, _rel, cat = clf.classify(name)
            if cls == CLS_UNKNOWN:
                raise SystemExit(
                    f"参照包里出现无法归类的条目：{name}\n"
                    f"请更新 {rules.path} 的 instance.* 规则后再跑。")
            if cls in (CLS_CONTENT, CLS_JUNK, CLS_EXCLUDED, CLS_EXCLUDED_DIR):
                reason = {CLS_CONTENT: "content-layer", CLS_JUNK: "junk"}.get(
                    cls, cat or "runtime-artifact")
                if cls == CLS_EXCLUDED_DIR:
                    reason = "parent-of-excluded"
                excluded.append({
                    "path": name,
                    "kind": "dir" if info.is_dir() else "file",
                    "size": info.file_size,
                    "reason": reason,
                    "category": cat,
                })
                excl_counts[reason] += 1
                excl_bytes += info.file_size
                continue

            data = b"" if info.is_dir() else zf.read(info)
            rewritten = None
            if not info.is_dir():
                rel = name[len(rules.ref_top) + 1:]
                resets = rules.data.get("privacy_resets", {})
                if rel in resets:
                    data = (json.dumps(resets[rel], ensure_ascii=False, indent=2)
                            + "\n").encode("utf-8")
                    rewritten = "privacy-reset"
            zi = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            if info.is_dir():
                zi.external_attr = ZIP_DIR_ATTR
                zi.compress_type = zipfile.ZIP_STORED
            else:
                zi.external_attr = info.external_attr or ZIP_FILE_ATTR
                zi.compress_type = zipfile.ZIP_DEFLATED
            zi.create_system = info.create_system or 3
            zo.writestr(zi, data)
            members.append({
                "path": info.filename,
                "kind": "dir" if info.is_dir() else "file",
                "size": info.file_size if not rewritten else len(data),
                "sha256": None if info.is_dir() else sha256_bytes(data),
                "source": cls,
                "category": cat,
                **({"rewritten": rewritten} if rewritten else {}),
            })
            counts[cls] += 1
            if idx % 1000 == 0:
                log(f"  … 已处理 {idx}/{len(infos)} 条目")
    os.replace(part, out_zip)

    file_bytes = sum(m["size"] for m in members if m["kind"] == "file")
    manifest = OrderedDict([
        ("tool", "tools/modpack/pack.py"),
        ("tool_version", TOOL_VERSION),
        ("generated_at", time.strftime("%Y-%m-%dT%H:%M:%S%z")),
        ("rules", str(rules.path)),
        ("reference_zip", str(ref_zip)),
        ("reference_entry_count", len(members) + len(excluded)),
        ("reference_file_count", sum(1 for m in members if m["kind"] == "file")),
        ("base_zip", str(out_zip)),
        ("base_zip_size", out_zip.stat().st_size),
        ("base_zip_sha256", sha256_file(out_zip)),
        ("base_entry_count", len(members)),
        ("base_file_count", sum(1 for m in members if m["kind"] == "file")),
        ("base_uncompressed_bytes", file_bytes),
        ("source_counts", dict(sorted(counts.items()))),
        ("excluded_summary", {
            "total": len(excluded),
            "by_reason": dict(sorted(excl_counts.items())),
            "by_category": dict(sorted(Counter(e["category"] for e in excluded).items())),
            "uncompressed_bytes": excl_bytes,
        }),
        ("source_tag_legend", {
            "launcher": "启动器层：PCL2 启动器、Java 安装包、PCL/ 目录、launcher_profiles.json、PCL.ini",
            "assets": ".minecraft/assets/（含 indexes 与 objects）",
            "libraries": ".minecraft/libraries/",
            "instance-static": "版本级静态件：versions/<token>/PCL/",
            "gitignored-content": "被 .gitignore 忽略但随包分发的实例内容：resourcepacks/、"
                                  "CustomSkinLoader/（Core 除外，见 excluded_from_base）",
            "root": "顶层目录条目本身",
        }),
        ("excluded_from_base_legend", {
            e["path"]: {"reason": e.get("reason"), "note": e.get("note", "")}
            for e in rules["instance"].get("excluded_from_base", [])
        } | {
            d.format(token=rules.ref_token): {"reason": "runtime-artifact",
                                              "note": "PCL 启动时解压生成的运行产物"}
            for d in rules["instance"].get("excluded_siblings", [])
        }),
        ("members", members),
        ("excluded", excluded),
    ])
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
        fh.write("\n")

    log(f"[build-base] 完成：{out_zip}")
    log(f"  条目 {len(members)}（文件 {sum(1 for m in members if m['kind'] == 'file')}），"
        f"压缩后 {human(out_zip.stat().st_size)}，解压后 {human(file_bytes)}")
    log("  静态层来源：" + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    log(f"  排除 {len(excluded)} 条目（{human(excl_bytes)} 解压后）：" +
        ", ".join(f"{k}={v}" for k, v in sorted(excl_counts.items())))
    log(f"  manifest: {manifest_path}（{human(manifest_path.stat().st_size)}）")
    log(f"  用时 {time.time() - t0:.1f}s")
    return 0


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

def load_version_json(repo_bytes: bytes, ver: str, assets_dir: Path, policy: str) -> bytes:
    data = json.loads(repo_bytes.decode("utf-8"))
    data["id"] = f"BeLoong {ver}"
    if policy == "base":
        aid = data.get("assetIndex", {}).get("id")
        if not aid:
            raise SystemExit("仓库 BeLoong.json 缺少 assetIndex.id，无法应用 policy=base")
        idx_path = assets_dir / f"{aid}.json"
        if not idx_path.exists():
            raise SystemExit(f"asset_index_sha_policy=base 但 base 中缺少 {idx_path}")
        raw = idx_path.read_bytes()
        sha = hashlib.sha1(raw).hexdigest()
        idx = json.loads(raw)
        total = sum(o.get("size", 0) for o in idx.get("objects", {}).values())
        data["assetIndex"]["sha1"] = sha
        data["assetIndex"]["size"] = len(raw)
        data["assetIndex"]["totalSize"] = total
        data["assetIndex"]["url"] = (
            f"https://piston-meta.mojang.com/v1/packages/{sha}/{aid}.json")
    elif policy != "repo":
        raise SystemExit(f"未知 asset_index_sha_policy: {policy}")
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_zip_from_tree(root: Path, out_zip: Path, compresslevel: int) -> tuple[int, int, int]:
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


def cmd_build(args, rules: Rules) -> int:
    t0 = time.time()
    base_zip = Path(args.base).resolve()
    repo = resolve_repo(args.repo)
    ref = args.ref
    if args.name_token:
        rules.data["reference"]["name_token"] = args.name_token

    ver = args.version or detect_version(repo, rules, ref)
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]*", ver):
        raise SystemExit(f"版本号不合法: {ver!r}")
    out_zip = (Path(args.out) if args.out else Path.cwd() / rules.out_zip_name(ver)).resolve()
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    out_top = rules.out_top(ver)
    out_token = rules.out_token(ver)
    version_dir = rules.version_dir(ver)
    log(f"[build] 版本={ver}  顶层目录={out_top}  版本目录={version_dir}")

    staging = Path(tempfile.mkdtemp(prefix="beloong-staging-", dir=str(out_zip.parent)))
    snap = Path(tempfile.mkdtemp(prefix="beloong-repo-", dir=str(out_zip.parent)))
    try:
        # 1) 解 base 到 staging，并按版本重映射路径
        log(f"[build] 展开 base：{base_zip}")
        with zipfile.ZipFile(base_zip) as zf:
            infos = zf.infolist()
            if not infos:
                raise SystemExit(f"base zip 是空的: {base_zip}")
            if not any(i.filename.startswith(rules.ref_top + "/") for i in infos):
                raise SystemExit(
                    f"base zip 顶层不是 {rules.ref_top}/，请用 build-base 重新生成")
            n = 0
            for info in infos:
                new_name = remap_name(info.filename, rules.ref_top, rules.ref_token,
                                      out_top, out_token)
                target = staging / new_name
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                rel_out = new_name[len(out_top) + 1:]
                resets = rules.data.get("privacy_resets", {})
                if rel_out in resets:
                    with open(target, "wb") as dst:
                        dst.write((json.dumps(resets[rel_out], ensure_ascii=False,
                                              indent=2) + "\n").encode("utf-8"))
                else:
                    with zf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, CHUNK)
                n += 1
                if n % 1000 == 0:
                    log(f"  … base 已展开 {n} 个文件")
        log(f"[build] base 展开完成：{n} 个文件")

        # 2) 取仓库干净 tracked 内容
        log(f"[build] 导出仓库 {ref} 的 tracked 内容")
        export_repo(repo, ref, snap)
        inst_dir = staging / out_top / PurePosixPath(version_dir)
        inst_dir.mkdir(parents=True, exist_ok=True)

        # 3) 按白名单覆盖内容层
        overlay_files = 0
        overlay_bytes = 0
        for entry in rules.whitelist():
            src = snap / entry["repo"]
            tgt_rel = rules.target(entry, ver)
            if entry["type"] == "dir":
                if not src.is_dir():
                    raise SystemExit(f"仓库里缺少白名单目录: {entry['repo']}")
                for base_root, _dirs, files in os.walk(src):
                    for f in sorted(files):
                        sp = Path(base_root) / f
                        rel = sp.relative_to(src).as_posix()
                        dp = inst_dir / tgt_rel / rel
                        dp.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(sp, dp)
                        overlay_files += 1
                        overlay_bytes += sp.stat().st_size
            else:
                if not src.is_file():
                    raise SystemExit(f"仓库里缺少白名单文件: {entry['repo']}")
                raw = src.read_bytes()
                if entry.get("version_json"):
                    assets_dir = staging / out_top / ".minecraft" / "assets" / "indexes"
                    raw = load_version_json(
                        raw, ver, assets_dir, rules["asset_index_sha_policy"])
                dp = inst_dir / tgt_rel
                dp.parent.mkdir(parents=True, exist_ok=True)
                dp.write_bytes(raw)
                overlay_files += 1
                overlay_bytes += len(raw)
        log(f"[build] 内容层覆盖 {overlay_files} 个文件（{human(overlay_bytes)}）")

        # 4) 白名单外的 tracked 文件：不进包，但必须吼一声
        covered_dirs = [e["repo"].strip("/") + "/" for e in rules.whitelist()
                        if e["type"] == "dir"]
        covered_files = {e["repo"] for e in rules.whitelist() if e["type"] == "file"}
        expected = [p for p in rules["expected_unpackaged"]]
        warns = []
        tracked = git_ls_tree(repo, ref)
        for path in sorted(tracked):
            if path in covered_files or any(path.startswith(d) for d in covered_dirs):
                continue
            if any(path == p or path.startswith(p.rstrip("/") + "/") for p in expected):
                continue
            warns.append(path)
        if warns:
            log(f"[build] WARN 有 {len(warns)} 个 tracked 文件不在内容白名单内，不会进包：")
            for p in warns[:50]:
                log(f"    - {p}")
            if len(warns) > 50:
                log(f"    … 其余 {len(warns) - 50} 个略")
            log("    （如属预期请加入 rules.json 的 instance.content_whitelist 或 expected_unpackaged）")
        else:
            log("[build] 白名单覆盖了全部应入包内容，无 WARN")

        # 5) 压缩输出
        log("[build] 压缩产出…")
        entries, nfiles, total = write_zip_from_tree(staging, out_zip, args.compresslevel)
        size = out_zip.stat().st_size
        log(f"[build] 完成：{out_zip}")
        log(f"  条目 {entries}（文件 {nfiles}），解压后 {human(total)}，压缩后 {human(size)}")
        log(f"  用时 {time.time() - t0:.1f}s")
        if args.keep_staging:
            log(f"  已保留 staging: {staging}")
            staging = Path("/nonexistent-kept")
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(snap, ignore_errors=True)
    return 0


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------

def _zip_dir_set(zf: zipfile.ZipFile) -> set[str]:
    return {i.filename for i in zf.infolist() if i.is_dir()}


def cmd_verify(args, rules: Rules) -> int:
    t0 = time.time()
    out_path = Path(args.output).resolve()
    ref_path = Path(args.reference).resolve()
    failures: list[str] = []
    repo = resolve_repo(args.repo) if args.repo else None

    with zipfile.ZipFile(ref_path) as rz, zipfile.ZipFile(out_path) as oz:
        ref_infos = rz.infolist()
        out_infos = oz.infolist()
        out_names = {i.filename: i for i in out_infos}
        out_dirs = {n for n, i in out_names.items() if i.is_dir()}

        tops = {i.filename.split("/")[0] for i in out_infos if i.filename}
        tops.discard("")
        if len(tops) != 1:
            raise SystemExit(f"产出 zip 顶层目录应唯一，实际: {sorted(tops)}")
        out_top = tops.pop()
        m = re.fullmatch(r"BeLoong-(.+)", out_top)
        if not m:
            raise SystemExit(f"产出 zip 顶层目录不符合 BeLoong-<ver>: {out_top}")
        ver = m.group(1)
        out_token = rules.out_token(ver)

        clf_ref = Classifier(rules, rules.ref_token)
        clf_out = Classifier(rules, out_token)
        # 输出侧顶层目录名与 rules 模板一致
        expect_top = rules.out_top(ver)
        if out_top != expect_top:
            failures.append(f"顶层目录 {out_top} != 预期 {expect_top}")

        # ---------------- ① 结构 / 目录映射 ----------------
        missing, size_mismatch = [], []
        rewrites: list[dict] = []
        base_dirs_ref: set[str] = set()
        base_names_ref: set[str] = set()
        expected_excluded: Counter = Counter()
        resets = rules.data.get("privacy_resets", {})
        for info in ref_infos:
            cls, _rel, _cat = clf_ref.classify(info.filename)
            if cls in (CLS_EXCLUDED, CLS_EXCLUDED_DIR):
                expected_excluded[str(_cat)] += 1
                continue
            mapped = remap_name(info.filename, rules.ref_top, rules.ref_token,
                                out_top, out_token)
            if cls not in BASE_CLASSES:
                continue
            base_names_ref.add(mapped)
            if info.is_dir():
                base_dirs_ref.add(mapped)
                if mapped not in out_dirs:
                    missing.append({"path": mapped, "kind": "dir"})
            else:
                oi = out_names.get(mapped)
                if oi is None or oi.is_dir():
                    missing.append({"path": mapped, "kind": "file", "ref_size": info.file_size})
                elif oi.file_size != info.file_size:
                    rel_mapped = mapped[len(out_top) + 1:]
                    if rel_mapped in resets:
                        rewrites.append({"path": mapped, "ref_size": info.file_size,
                                         "out_size": oi.file_size,
                                         "reason": "privacy-reset"})
                    else:
                        size_mismatch.append({"path": mapped, "ref_size": info.file_size,
                                              "out_size": oi.file_size})

        junk_found, unknown_out, content_out = [], [], {}
        excluded_present: list[dict] = []
        base_names_out: set[str] = set()
        for name, info in out_names.items():
            cls, rel, cat = clf_out.classify(name)
            if cls == CLS_JUNK:
                junk_found.append({"path": name, "category": cat,
                                   "kind": "dir" if info.is_dir() else "file"})
            elif cls == CLS_EXCLUDED:
                excluded_present.append({"path": name, "reason": cat})
            elif cls == CLS_EXCLUDED_DIR:
                pass  # 只被部分排除的父目录，产出里合法存在
            elif cls == CLS_UNKNOWN:
                unknown_out.append({"path": name})
            elif cls == CLS_CONTENT:
                if not info.is_dir():
                    content_out[rel] = info
            elif cls in BASE_CLASSES:
                base_names_out.add(name)
        unexpected_base = sorted(base_names_out - base_names_ref)

        # 内容层应与仓库 tracked 完全同集合（名字层面对拍，json 内容会被 id 补丁）
        content_vs_repo: dict[str, object] = {"available": False}
        tracked: dict[str, int] = {}
        if repo is not None:
            tracked = git_ls_tree(repo, args.ref)
            repo_content = {}
            for entry in rules.whitelist():
                p = entry["repo"]
                if entry["type"] == "dir":
                    for tp, size in tracked.items():
                        if tp.startswith(p.rstrip("/") + "/"):
                            repo_content[tp] = size
                else:
                    if p in tracked:
                        repo_content[entry["target"].format(
                            ver=ver, token=out_token)] = tracked[p]
            out_only = sorted(set(content_out) - set(repo_content))
            missing_content = sorted(set(repo_content) - set(content_out))
            size_bad = sorted(k for k in set(content_out) & set(repo_content)
                              if content_out[k].file_size != repo_content[k]
                              and not k.endswith(f"BeLoong {ver}.json"))
            content_vs_repo = {
                "available": True,
                "repo_content_files": len(repo_content),
                "out_content_files": len(content_out),
                "out_only": out_only[:100], "out_only_count": len(out_only),
                "missing": missing_content[:100], "missing_count": len(missing_content),
                "size_mismatch": size_bad[:100], "size_mismatch_count": len(size_bad),
            }
            if out_only:
                failures.append(f"产出内容层多出 {len(out_only)} 个仓库没有的文件")
            if missing_content:
                failures.append(f"产出内容层缺少 {len(missing_content)} 个仓库 tracked 文件")
            if size_bad:
                failures.append(f"产出内容层有 {len(size_bad)} 个文件大小与仓库不一致")

        structure = {
            "base_layer_files_checked": sum(
                1 for i in ref_infos
                if not i.is_dir() and clf_ref.classify(i.filename)[0] in BASE_CLASSES),
            "missing": missing[:200], "missing_count": len(missing),
            "size_mismatch": size_mismatch[:200], "size_mismatch_count": len(size_mismatch),
            "expected_rewrites": rewrites[:50], "expected_rewrite_count": len(rewrites),
            "unexpected_base_entries": unexpected_base[:200],
            "unexpected_base_count": len(unexpected_base),
            "unknown_output_entries": unknown_out[:200],
            "unknown_output_count": len(unknown_out),
            "content_layer_vs_repo": content_vs_repo,
        }
        if missing:
            failures.append(f"静态层缺失 {len(missing)} 个条目")
        if size_mismatch:
            failures.append(f"静态层大小不一致 {len(size_mismatch)} 个")
        if unexpected_base:
            failures.append(f"产出里多出 {len(unexpected_base)} 个静态层条目（参照包里没有）")
        if unknown_out:
            failures.append(f"产出里有 {len(unknown_out)} 个无法归类的条目")

        # ---------------- ② 运行垃圾 + 隐私文件 ----------------
        if junk_found:
            failures.append(f"产出里出现运行垃圾 {len(junk_found)} 个条目")
        privacy: dict[str, object] = {"checked": False}
        for rel_path, want in resets.items():
            member = f"{out_top}/{rel_path}"
            if member not in out_names:
                failures.append(f"隐私文件缺失：{member}")
                continue
            try:
                got = json.loads(oz.read(member).decode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - 报告里如实记录
                failures.append(f"隐私文件无法解析 JSON：{member}（{exc}）")
                continue
            privacy = {"checked": True, "path": member, "keys": sorted(got),
                       "ok": got == want}
            if got != want:
                failures.append(
                    f"隐私文件未重置：{member} 与 rules.privacy_resets 不一致（可能含作者登录态）")

        # ---------------- ③ 内容层差异（参照包 vs 仓库 tracked） ----------------
        content_diff: dict[str, object] = {"available": False}
        hidden_same_size: list[str] = []
        same_size: set[str] = set()
        if repo is not None:
            def to_repo_rel(vrel: str) -> str:
                if vrel == f"{rules.ref_token}.jar":
                    return "BeLoong.jar"
                if vrel == f"{rules.ref_token}.json":
                    return "BeLoong.json"
                return vrel

            ref_content = {}
            for i in ref_infos:
                if i.is_dir():
                    continue
                cls, rel, _cat = clf_ref.classify(i.filename)
                if cls == CLS_CONTENT:
                    ref_content[to_repo_rel(rel)] = i.file_size
            file_entries = {e["repo"] for e in rules.whitelist() if e["type"] == "file"}
            repo_content_files = {p: s for p, s in tracked.items()
                                  if p in file_entries or
                                  any(p.startswith(e["repo"].strip("/") + "/")
                                      for e in rules.whitelist() if e["type"] == "dir")}
            same_name = set(ref_content) & set(repo_content_files)
            same_size = {k for k in same_name if ref_content[k] == repo_content_files[k]}
            added = sorted(set(repo_content_files) - set(ref_content))
            removed = sorted(set(ref_content) - set(repo_content_files))
            changed = sorted(k for k in same_name if ref_content[k] != repo_content_files[k])

            def root_of(p: str) -> str:
                for e in rules.whitelist():
                    if e["type"] == "dir" and (p == e["repo"] or p.startswith(e["repo"] + "/")):
                        return e["repo"]
                return "（版本根文件）"

            by_root = {}
            for kind, paths in (("added", added), ("removed", removed),
                                ("size_changed", changed)):
                for p in paths:
                    r = by_root.setdefault(root_of(p), {"added": 0, "removed": 0,
                                                        "size_changed": 0, "identical": 0,
                                                        "same_size_diff_bytes": 0,
                                                        "ref_only_files": [], "repo_only_files": [],
                                                        "size_changed_files": []})
                    r[kind] += 1
                    key = {"added": "repo_only_files", "removed": "ref_only_files",
                           "size_changed": "size_changed_files"}[kind]
                    if len(r[key]) < 200:
                        r[key].append({"path": p, "ref_size": ref_content.get(p),
                                       "repo_size": repo_content_files.get(p)})
            for p in sorted(same_size):
                r = by_root.setdefault(root_of(p), {"added": 0, "removed": 0,
                                                    "size_changed": 0, "identical": 0,
                                                    "same_size_diff_bytes": 0,
                                                    "ref_only_files": [], "repo_only_files": [],
                                                    "size_changed_files": []})
                r["identical"] += 1

            content_diff = {
                "available": True,
                "ref_content_files": len(ref_content),
                "repo_content_files": len(repo_content_files),
                "added": added, "added_count": len(added),
                "removed": removed, "removed_count": len(removed),
                "size_changed": [{"path": p, "ref_size": ref_content[p],
                                  "repo_size": repo_content_files[p]} for p in changed],
                "size_changed_count": len(changed),
                "same_size_pairs": len(same_size),
                "by_root": dict(sorted(by_root.items())),
                "note": ("内容层以仓库 tracked 为准；本节的 added/removed/size_changed 记录的是"
                         "1.4 参照包与当前 main 的差异，属于版本升级的预期结果，不判失败。"),
            }

        # ---------------- ④ sha256 抽样 ----------------
        rng = random.Random(args.seed)
        sample_n = args.sample_size
        content_sample = {"sampled": 0, "mismatch": [], "reclassified_same_size_diff": []}
        static_sample = {"sampled": 0, "mismatch": []}

        if repo is not None:
            cands = sorted(same_size)
            rng.shuffle(cands)
            picks = cands[:sample_n]
            for p in picks:
                if p == "BeLoong.jar":
                    ref_name = f"{rules.ref_token}.jar"
                    out_name = f"{out_token}.jar"
                elif p == "BeLoong.json":
                    ref_name = f"{rules.ref_token}.json"
                    out_name = f"{out_token}.json"
                else:
                    ref_name = p
                    out_name = p
                ref_member = f"{rules.ref_top}/{rules.ref_version_dir}/{ref_name}"
                out_member = f"{out_top}/{rules.version_dir(ver)}/{out_name}"
                try:
                    a = sha256_bytes(rz.read(ref_member))
                except KeyError:
                    continue
                try:
                    b = sha256_bytes(oz.read(out_member))
                except KeyError:
                    content_sample["mismatch"].append(
                        {"path": out_member, "reason": "missing-in-output"})
                    continue
                content_sample["sampled"] += 1
                if a != b:
                    repo_path = repo / p
                    repo_sha = sha256_file(repo_path) if repo_path.is_file() else None
                    if repo_sha == b:
                        content_sample["reclassified_same_size_diff"].append(
                            {"path": p, "reason": "同名同大小但 1.4→main 内容已变，与仓库一致"})
                        hidden_same_size.append(p)
                    else:
                        content_sample["mismatch"].append(
                            {"path": p, "reason": "output 与参照包及仓库都不一致"})
            if content_sample["mismatch"]:
                failures.append(f"内容层抽样 {len(content_sample['mismatch'])} 个 sha256 不一致")
        content_diff["hidden_same_size_diffs"] = sorted(hidden_same_size)
        content_diff["hidden_same_size_diff_count"] = len(hidden_same_size)

        # 静态层抽样：base 层必须字节级一致（隐私重置文件除外）
        reset_members = {f"{rules.ref_top}/{r}" for r in resets}
        static_pairs = []
        for info in ref_infos:
            if info.is_dir() or info.filename in reset_members:
                continue
            cls = clf_ref.classify(info.filename)[0]
            if cls not in BASE_CLASSES:
                continue
            mapped = remap_name(info.filename, rules.ref_top, rules.ref_token,
                                out_top, out_token)
            oi = out_names.get(mapped)
            if oi is not None and oi.file_size == info.file_size:
                static_pairs.append((info.filename, mapped))
        static_pairs.sort()
        rng.shuffle(static_pairs)
        for ref_name, out_name in static_pairs[:sample_n]:
            static_sample["sampled"] += 1
            if sha256_bytes(rz.read(ref_name)) != sha256_bytes(oz.read(out_name)):
                static_sample["mismatch"].append({"path": out_name})
        if static_sample["mismatch"]:
            failures.append(f"静态层抽样 {len(static_sample['mismatch'])} 个 sha256 不一致")

        # ---------------- 汇总 ----------------
        out_files = [i for i in out_infos if not i.is_dir()]
        report = OrderedDict([
            ("tool", "tools/modpack/pack.py verify"),
            ("tool_version", TOOL_VERSION),
            ("generated_at", time.strftime("%Y-%m-%dT%H:%M:%S%z")),
            ("rules", str(rules.path)),
            ("output", {
                "path": str(out_path), "version": ver, "top_dir": out_top,
                "entries": len(out_infos), "files": len(out_files),
                "uncompressed_bytes": sum(i.file_size for i in out_infos),
                "size": out_path.stat().st_size,
            }),
            ("reference", {
                "path": str(ref_path), "entries": len(ref_infos),
                "files": sum(1 for i in ref_infos if not i.is_dir()),
                "uncompressed_bytes": sum(i.file_size for i in ref_infos),
                "size": ref_path.stat().st_size,
            }),
            ("verdict", "FAIL" if failures else "PASS"),
            ("failures", failures),
            ("structure", structure),
            ("junk", {"count": len(junk_found), "found": junk_found[:200]}),
            ("privacy", privacy),
            ("expected_excluded", {
                "count": sum(expected_excluded.values()),
                "by_reason": dict(sorted(expected_excluded.items())),
                "present_in_output": excluded_present[:200],
                "present_in_output_count": len(excluded_present),
                "note": "按 rules.json 判定不进入 base 的运行产物/运行时自释放内容；"
                        "参照包里有、产出里没有属预期，不判结构差异。",
            }),
            ("content_diff", content_diff),
            ("sha256_sample", {"content": content_sample, "static": static_sample,
                               "seed": args.seed, "sample_size": sample_n}),
        ])

    # 打印人类可读摘要
    log("=" * 72)
    log(f"verify 报告：{report['verdict']}")
    log(f"  产出  {out_path}")
    log(f"        版本 {ver}，条目 {report['output']['entries']}，"
        f"文件 {report['output']['files']}，解压后 {human(report['output']['uncompressed_bytes'])}，"
        f"压缩后 {human(report['output']['size'])}")
    log(f"  参照  {ref_path}")
    log(f"        条目 {report['reference']['entries']}，文件 {report['reference']['files']}，"
        f"解压后 {human(report['reference']['uncompressed_bytes'])}")
    log("① 结构/目录映射："
        f"缺失 {structure['missing_count']}，大小不符 {structure['size_mismatch_count']}，"
        f"多余 {structure['unexpected_base_count']}，未归类 {structure['unknown_output_count']}"
        f"（预期改写 {structure['expected_rewrite_count']}）")
    if structure["content_layer_vs_repo"]["available"]:
        c = structure["content_layer_vs_repo"]
        log(f"   内容层 vs 仓库：多出 {c['out_only_count']}，缺失 {c['missing_count']}，"
            f"大小不符 {c['size_mismatch_count']}")
    log(f"② 运行垃圾：{len(junk_found)} 个")
    log(f"   预期排除（不进 base）：{sum(expected_excluded.values())} 个条目 "
        f"{dict(sorted(expected_excluded.items()))}；产出里误带入 {len(excluded_present)} 个")
    log(f"   隐私重置：{privacy}")
    if content_diff["available"]:
        log(f"③ 内容层差异（1.4 → main）：新增 {content_diff['added_count']}，"
            f"删除 {content_diff['removed_count']}，大小变化 {content_diff['size_changed_count']}，"
            f"同名同大小 {content_diff['same_size_pairs']}")
        by_root = content_diff.get("by_root")
        if isinstance(by_root, dict):
            for root, stat in sorted(by_root.items()):
                log(f"    {root:24s} +{stat['added']:<4d} -{stat['removed']:<4d} "
                    f"~{stat['size_changed']:<5d} ={stat['identical']}")
    log(f"④ sha256 抽样：内容层 {content_sample['sampled']} 个（不一致 "
        f"{len(content_sample['mismatch'])}，同大小内容变更 "
        f"{len(content_sample['reclassified_same_size_diff'])}），"
        f"静态层 {static_sample['sampled']} 个（不一致 {len(static_sample['mismatch'])}）")
    if failures:
        log("FAIL 原因：")
        for f in failures:
            log(f"  - {f}")
    log(f"用时 {time.time() - t0:.1f}s")

    if args.report:
        rp = Path(args.report).resolve()
        rp.parent.mkdir(parents=True, exist_ok=True)
        with open(rp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        log(f"JSON 报告：{rp}（{human(rp.stat().st_size)}）")
    return 0 if not failures else 2


# ---------------------------------------------------------------------------
# verify --self-check：CI 无原始参照包时的降级自检
# ---------------------------------------------------------------------------

def cmd_selfcheck(args, rules: Rules) -> int:
    """以 base zip 为静态层基准、仓库 tracked 为内容层基准的自检。

    CI 里没有作者原始懒人包，verify 的「与参照包对拍」无法执行。本模式把
    静态层基准换成 build 用的 base zip（它是参照包静态层的逐条拷贝，带同样
    的 sha256），仍然做五件事：
      ① base zip ↔ 产出：条目/大小逐条比对（隐私重置允许大小改写）；
      ② 运行垃圾必须 0 + 隐私文件必须等于 privacy_resets + 产出条目必须可归类；
      ③ 内容层 vs 仓库 tracked：多出/缺失/大小不符必须全 0；
      ④ sha256 抽样：静态层 vs base、内容层 vs 仓库各 200；
      ⑤ 版本 json 的 assetIndex 必须与随包 assets/indexes/<id>.json 自洽
         （sha1/size/totalSize/url）。
    """
    t0 = time.time()
    out_path = Path(args.output).resolve()
    base_path = Path(args.base).resolve()
    repo = resolve_repo(args.repo)
    failures: list[str] = []

    with zipfile.ZipFile(base_path) as bz, zipfile.ZipFile(out_path) as oz:
        base_infos = bz.infolist()
        out_infos = oz.infolist()
        out_names = {i.filename: i for i in out_infos}
        out_dirs = {n for n, i in out_names.items() if i.is_dir()}

        tops = {i.filename.split("/")[0] for i in out_infos if i.filename}
        tops.discard("")
        if len(tops) != 1:
            raise SystemExit(f"产出 zip 顶层目录应唯一，实际: {sorted(tops)}")
        out_top = tops.pop()
        m = re.fullmatch(r"BeLoong-(.+)", out_top)
        if not m:
            raise SystemExit(f"产出 zip 顶层目录不符合 BeLoong-<ver>: {out_top}")
        ver = m.group(1)
        out_token = rules.out_token(ver)
        clf_out = Classifier(rules, out_token)
        expect_top = rules.out_top(ver)
        if out_top != expect_top:
            failures.append(f"顶层目录 {out_top} != 预期 {expect_top}")

        resets = rules.data.get("privacy_resets", {})

        # ---------------- ① base zip → 产出：结构 / 大小 ----------------
        missing, size_mismatch, rewrites = [], [], []
        base_names: set[str] = set()
        for info in base_infos:
            mapped = remap_name(info.filename, rules.ref_top, rules.ref_token,
                                out_top, out_token)
            base_names.add(mapped)
            if info.is_dir():
                if mapped not in out_dirs:
                    missing.append({"path": mapped, "kind": "dir"})
                continue
            oi = out_names.get(mapped)
            if oi is None or oi.is_dir():
                missing.append({"path": mapped, "kind": "file", "base_size": info.file_size})
            elif oi.file_size != info.file_size:
                rel_mapped = mapped[len(out_top) + 1:]
                if rel_mapped in resets:
                    rewrites.append({"path": mapped, "base_size": info.file_size,
                                     "out_size": oi.file_size, "reason": "privacy-reset"})
                else:
                    size_mismatch.append({"path": mapped, "base_size": info.file_size,
                                          "out_size": oi.file_size})

        # ---------------- ② 垃圾 / 隐私 / 归类 ----------------
        junk_found, unknown_out, excluded_present = [], [], []
        content_out: dict[str, zipfile.ZipInfo] = {}
        base_names_out: set[str] = set()
        for name, info in out_names.items():
            cls, rel, cat = clf_out.classify(name)
            if cls == CLS_JUNK:
                junk_found.append({"path": name, "category": cat,
                                   "kind": "dir" if info.is_dir() else "file"})
            elif cls == CLS_EXCLUDED:
                excluded_present.append({"path": name, "reason": cat})
            elif cls == CLS_EXCLUDED_DIR:
                pass
            elif cls == CLS_UNKNOWN:
                unknown_out.append({"path": name})
            elif cls == CLS_CONTENT:
                if not info.is_dir():
                    content_out[rel] = info
            elif cls in BASE_CLASSES:
                base_names_out.add(name)
        unexpected_base = sorted(base_names_out - base_names)

        privacy: dict[str, object] = {"checked": False}
        for rel_path, want in resets.items():
            member = f"{out_top}/{rel_path}"
            if member not in out_names:
                failures.append(f"隐私文件缺失：{member}")
                continue
            try:
                got = json.loads(oz.read(member).decode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - 报告里如实记录
                failures.append(f"隐私文件无法解析 JSON：{member}（{exc}）")
                continue
            privacy = {"checked": True, "path": member, "ok": got == want}
            if got != want:
                failures.append(f"隐私文件未重置：{member} 与 rules.privacy_resets 不一致")

        if missing:
            failures.append(f"静态层缺失 {len(missing)} 个条目")
        if size_mismatch:
            failures.append(f"静态层大小不一致 {len(size_mismatch)} 个")
        if unexpected_base:
            failures.append(f"产出里多出 {len(unexpected_base)} 个静态层条目（base 里没有）")
        if unknown_out:
            failures.append(f"产出里有 {len(unknown_out)} 个无法归类的条目")
        if junk_found:
            failures.append(f"产出里出现运行垃圾 {len(junk_found)} 个条目")

        # ---------------- ③ 内容层 vs 仓库 tracked ----------------
        tracked = git_ls_tree(repo, args.ref)
        repo_content: dict[str, int] = {}
        for entry in rules.whitelist():
            p = entry["repo"]
            if entry["type"] == "dir":
                for tp, size in tracked.items():
                    if tp.startswith(p.rstrip("/") + "/"):
                        repo_content[tp] = size
            elif p in tracked:
                repo_content[entry["target"].format(
                    ver=ver, token=out_token)] = tracked[p]
        out_only = sorted(set(content_out) - set(repo_content))
        missing_content = sorted(set(repo_content) - set(content_out))
        size_bad = sorted(k for k in set(content_out) & set(repo_content)
                          if content_out[k].file_size != repo_content[k]
                          and not k.endswith(f"BeLoong {ver}.json"))
        content_vs_repo = {
            "available": True,
            "repo_content_files": len(repo_content),
            "out_content_files": len(content_out),
            "out_only": out_only[:100], "out_only_count": len(out_only),
            "missing": missing_content[:100], "missing_count": len(missing_content),
            "size_mismatch": size_bad[:100], "size_mismatch_count": len(size_bad),
        }
        if out_only:
            failures.append(f"产出内容层多出 {len(out_only)} 个仓库没有的文件")
        if missing_content:
            failures.append(f"产出内容层缺少 {len(missing_content)} 个仓库 tracked 文件")
        if size_bad:
            failures.append(f"产出内容层有 {len(size_bad)} 个文件大小与仓库不一致")

        # ---------------- ④ sha256 抽样 ----------------
        rng = random.Random(args.seed)
        sample_n = args.sample_size
        reset_members = {f"{out_top}/{r}" for r in resets}

        static_cands = []
        for info in base_infos:
            if info.is_dir():
                continue
            mapped = remap_name(info.filename, rules.ref_top, rules.ref_token,
                                out_top, out_token)
            if mapped in reset_members:
                continue
            oi = out_names.get(mapped)
            if oi is not None and oi.file_size == info.file_size:
                static_cands.append((info.filename, mapped))
        static_cands.sort()
        rng.shuffle(static_cands)
        static_sample = {"sampled": 0, "mismatch": []}
        for bname, oname in static_cands[:sample_n]:
            static_sample["sampled"] += 1
            if sha256_bytes(bz.read(bname)) != sha256_bytes(oz.read(oname)):
                static_sample["mismatch"].append({"path": oname})
        if static_sample["mismatch"]:
            failures.append(f"静态层抽样 {len(static_sample['mismatch'])} 个 sha256 不一致")

        content_sample = {"sampled": 0, "mismatch": [], "missing_repo": []}
        cands = sorted(k for k in set(content_out) & set(repo_content)
                       if content_out[k].file_size == repo_content[k]
                       and not k.endswith(f"BeLoong {ver}.json"))
        rng.shuffle(cands)
        for relp in cands[:sample_n]:
            out_member = f"{out_top}/{rules.version_dir(ver)}/{relp}"
            if out_member not in out_names:
                content_sample["mismatch"].append({"path": out_member,
                                                   "reason": "missing-in-output"})
                continue
            src = repo / relp
            if not src.is_file():
                content_sample["missing_repo"].append(relp)
                continue
            content_sample["sampled"] += 1
            if sha256_bytes(oz.read(out_member)) != sha256_file(src):
                content_sample["mismatch"].append({"path": out_member,
                                                   "reason": "output!=repo"})
        if content_sample["mismatch"]:
            failures.append(f"内容层抽样 {len(content_sample['mismatch'])} 个 sha256 与仓库不一致")

        # ---------------- ⑤ assetIndex 自洽 ----------------
        asset_index: dict[str, object] = {"checked": False}
        vjson_member = f"{out_top}/{rules.version_dir(ver)}/{out_token}.json"
        try:
            vjson = json.loads(oz.read(vjson_member).decode("utf-8"))
        except KeyError:
            failures.append(f"版本 json 缺失：{vjson_member}")
        else:
            decl = vjson.get("assetIndex") or {}
            aid = decl.get("id")
            if not aid:
                failures.append("版本 json 缺少 assetIndex.id")
            else:
                idx_member = f"{out_top}/.minecraft/assets/indexes/{aid}.json"
                try:
                    raw = oz.read(idx_member)
                except KeyError:
                    failures.append(f"随包资源索引缺失：{idx_member}")
                else:
                    sha1 = hashlib.sha1(raw).hexdigest()
                    idx = json.loads(raw)
                    total = sum(o.get("size", 0) for o in idx.get("objects", {}).values())
                    ok = (decl.get("sha1") == sha1 and decl.get("size") == len(raw)
                          and decl.get("totalSize") == total
                          and str(decl.get("url", "")).endswith(f"/{sha1}/{aid}.json"))
                    asset_index = {
                        "checked": True, "id": aid, "ok": ok,
                        "declared_sha1": decl.get("sha1"), "actual_sha1": sha1,
                        "declared_size": decl.get("size"), "actual_size": len(raw),
                        "declared_total": decl.get("totalSize"), "actual_total": total,
                        "url": decl.get("url"),
                    }
                    if not ok:
                        failures.append("assetIndex 与随包索引不一致"
                                        "（sha1/size/totalSize/url 任一不符）")

        # ---------------- 汇总 ----------------
        out_files = [i for i in out_infos if not i.is_dir()]
        structure = {
            "base_layer_files_checked": sum(1 for i in base_infos if not i.is_dir()),
            "missing": missing[:200], "missing_count": len(missing),
            "size_mismatch": size_mismatch[:200],
            "size_mismatch_count": len(size_mismatch),
            "expected_rewrites": rewrites[:50],
            "expected_rewrite_count": len(rewrites),
            "unexpected_base_entries": unexpected_base[:200],
            "unexpected_base_count": len(unexpected_base),
            "unknown_output_entries": unknown_out[:200],
            "unknown_output_count": len(unknown_out),
            "content_layer_vs_repo": content_vs_repo,
        }
        report = OrderedDict([
            ("tool", "tools/modpack/pack.py verify --self-check"),
            ("tool_version", TOOL_VERSION),
            ("generated_at", time.strftime("%Y-%m-%dT%H:%M:%S%z")),
            ("rules", str(rules.path)),
            ("output", {
                "path": str(out_path), "version": ver, "top_dir": out_top,
                "entries": len(out_infos), "files": len(out_files),
                "uncompressed_bytes": sum(i.file_size for i in out_infos),
                "size": out_path.stat().st_size,
            }),
            ("base", {
                "path": str(base_path), "entries": len(base_infos),
                "files": sum(1 for i in base_infos if not i.is_dir()),
                "size": base_path.stat().st_size,
            }),
            ("verdict", "FAIL" if failures else "PASS"),
            ("failures", failures),
            ("structure", {
                "base_layer_files_checked": sum(1 for i in base_infos if not i.is_dir()),
                "missing": missing[:200], "missing_count": len(missing),
                "size_mismatch": size_mismatch[:200],
                "size_mismatch_count": len(size_mismatch),
                "expected_rewrites": rewrites[:50],
                "expected_rewrite_count": len(rewrites),
                "unexpected_base_entries": unexpected_base[:200],
                "unexpected_base_count": len(unexpected_base),
                "unknown_output_entries": unknown_out[:200],
                "unknown_output_count": len(unknown_out),
                "content_layer_vs_repo": content_vs_repo,
            }),
            ("junk", {"count": len(junk_found), "found": junk_found[:200]}),
            ("privacy", privacy),
            ("expected_excluded", {
                "present_in_output": excluded_present[:200],
                "present_in_output_count": len(excluded_present),
            }),
            ("sha256_sample", {"content": content_sample, "static": static_sample,
                               "seed": args.seed, "sample_size": sample_n}),
            ("asset_index", asset_index),
        ])

    log("=" * 72)
    log(f"self-check 报告：{report['verdict']}（无参照包，基准 = base zip + 仓库 tracked）")
    log(f"  产出  {out_path}")
    log(f"        版本 {ver}，条目 {report['output']['entries']}，"
        f"文件 {report['output']['files']}，解压后 {human(report['output']['uncompressed_bytes'])}，"
        f"压缩后 {human(report['output']['size'])}")
    log(f"  基准  {base_path}（{human(report['base']['size'])}）")
    log("① 结构（base→产出）："
        f"缺失 {structure['missing_count']}，大小不符 {structure['size_mismatch_count']}，"
        f"多余 {structure['unexpected_base_count']}，未归类 {structure['unknown_output_count']}"
        f"（隐私改写 {structure['expected_rewrite_count']}）")
    log(f"   内容层 vs 仓库：多出 {content_vs_repo['out_only_count']}，"
        f"缺失 {content_vs_repo['missing_count']}，"
        f"大小不符 {content_vs_repo['size_mismatch_count']}")
    log(f"② 运行垃圾：{len(junk_found)} 个；隐私重置 {privacy}")
    log(f"④ sha256 抽样：静态层 {static_sample['sampled']} 个（不一致 "
        f"{len(static_sample['mismatch'])}），内容层 {content_sample['sampled']} 个（不一致 "
        f"{len(content_sample['mismatch'])}）")
    log(f"⑤ assetIndex：{asset_index}")
    if failures:
        log("FAIL 原因：")
        for f in failures:
            log(f"  - {f}")
    log(f"用时 {time.time() - t0:.1f}s")

    if args.report:
        rp = Path(args.report).resolve()
        rp.parent.mkdir(parents=True, exist_ok=True)
        with open(rp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        log(f"JSON 报告：{rp}（{human(rp.stat().st_size)}）")
    return 0 if not failures else 2


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pack.py", description="BeLoong 整合包打包工具（build-base / build / verify）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--rules", default=None,
                        help="规则文件路径（默认 tools/modpack/rules.json）")
    common.add_argument("--compresslevel", type=int, default=6,
                        help="zip 压缩级别（默认 6）")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build-base", parents=[common],
                       help="从参照懒人包抽取静态层生成 base.zip")
    b.add_argument("--reference", required=True, help="作者发布的参照懒人包 zip")
    b.add_argument("--out", required=True, help="base zip 输出路径")
    b.add_argument("--manifest", default=None,
                   help="manifest JSON 输出路径（默认 <out>.manifest.json）")

    c = sub.add_parser("build", parents=[common],
                       help="base + 仓库 tracked 内容 → 完整懒人包")
    c.add_argument("--base", required=True, help="build-base 产出的 base zip")
    c.add_argument("--repo", required=True, help="BeLoong git 仓库路径")
    c.add_argument("--out", default=None,
                   help="产出 zip 路径（默认当前目录下 『化龍』懒人包-<ver>.zip）")
    c.add_argument("--version", default=None, help="版本号（缺省从 CHANGELOG.md 解析）")
    c.add_argument("--name-token", default=None,
                   help="base zip 里的版本字面量（默认取 rules.json 的 BeLoong 1.4）")
    c.add_argument("--ref", default="HEAD", help="仓库 git ref（默认 HEAD）")
    c.add_argument("--keep-staging", action="store_true", help="保留 staging 目录便于排查")

    v = sub.add_parser("verify", parents=[common],
                       help="对拍产出 zip 与参照 zip / 仓库（无参照包时用 --self-check）")
    v.add_argument("--output", required=True, help="待验证的产出 zip")
    v.add_argument("--reference", default=None,
                   help="参照懒人包 zip（与 --self-check 二选一）")
    v.add_argument("--self-check", action="store_true",
                   help="无参照包自检：以 --base 为静态层基准（需同时给 --repo）")
    v.add_argument("--base", default=None,
                   help="--self-check 模式下的 base zip（静态层基准 + sha256 抽样来源）")
    v.add_argument("--repo", default=None, help="仓库路径（提供后启用内容层对拍与抽样）")
    v.add_argument("--ref", default="HEAD", help="仓库 git ref（默认 HEAD）")
    v.add_argument("--report", default=None, help="JSON 报告输出路径")
    v.add_argument("--sample-size", type=int, default=200, help="④ 抽样数量（默认 200）")
    v.add_argument("--seed", type=int, default=20241205, help="④ 抽样随机种子")
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    rules = Rules.load(args.rules)
    if args.cmd == "build-base":
        return cmd_build_base(args, rules)
    if args.cmd == "build":
        return cmd_build(args, rules)
    if args.cmd == "verify":
        if args.self_check:
            if not args.base:
                parser.error("--self-check 需要 --base <base zip>")
            if not args.repo:
                parser.error("--self-check 需要 --repo <仓库路径>（内容层对拍）")
            return cmd_selfcheck(args, rules)
        if not args.reference:
            parser.error("verify 需要 --reference <参照 zip>，或用 --self-check --base ...")
        return cmd_verify(args, rules)
    parser.error("unknown command")
    return 1


if __name__ == "__main__":
    sys.exit(main())
