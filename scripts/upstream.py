#!/usr/bin/env python3
"""Manually sync mods and configs from Fabulously Optimized upstream."""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import fnmatch
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
from typing import Any, cast

DEFAULT_REPO = "https://github.com/Fabulously-Optimized/fabulously-optimized.git"
DEFAULT_CACHE_DIR = ".cache/fo"
DEFAULT_CONFIG_MAP = {
    "config/modpack_defaults/config/": "config/",
    "config/modpack_defaults/options.txt": "config/defaultoptions/options.txt",
    "config/": "config/",
}
MANAGED_META_DIRS = ("mods", "resourcepacks", "shaderpacks", "datapacks")

ANSI_RED = "\033[91m"
ANSI_GREEN = "\033[92m"
ANSI_YELLOW = "\033[93m"
ANSI_CYAN = "\033[96m"
ANSI_DIM = "\033[2m"
ANSI_BOLD = "\033[1m"
ANSI_RESET = "\033[0m"

SEMVER_TAG_RE = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<pre>.+))?$"
)


@dataclasses.dataclass
class UpstreamConfig:
    path: pathlib.Path
    repo: str
    cache_dir: pathlib.Path
    ref: str
    config_map: dict[str, str]
    exclude_mods: list[str]
    exclude_configs: list[str]


@dataclasses.dataclass(frozen=True)
class MetaItem:
    rel_path: str  # e.g. "mods/sodium.pw.toml"
    category: str  # "mods", "resourcepacks", etc.
    stem: str  # e.g. "sodium"
    name: str
    filename: str
    side: str
    mod_key: str  # canonical identity key (e.g. "mr:AANobbMI", "cf:123", "stem:foo")
    modrinth_id: str | None
    modrinth_version: str | None
    content: bytes


@dataclasses.dataclass(frozen=True)
class ConfigEntry:
    local_path: str  # e.g. "config/BBEConfig.json" (relative to pack/)
    fo_path: str  # e.g. "config/modpack_defaults/config/BBEConfig.json"
    content: bytes


@dataclasses.dataclass(frozen=True)
class SharedModDiff:
    local: MetaItem
    fo: MetaItem
    version_changed: bool
    side_differs: bool


@dataclasses.dataclass(frozen=True)
class ConfigDiff:
    local_path: str
    fo_path: str | None
    kind: str  # "new", "changed", "differs", "removed"
    base_bytes: bytes | None
    local_bytes: bytes | None
    target_bytes: bytes | None


@dataclasses.dataclass
class SyncPlan:
    mc_version: str
    base_ref: str
    target_ref: str
    shared_updates: list[SharedModDiff]
    new_mods: list[MetaItem]
    removed_mods: list[MetaItem]
    excluded_mods: list[MetaItem]
    config_diffs: list[ConfigDiff]
    excluded_configs: list[str]


def find_repo_root() -> pathlib.Path:
    script_dir = pathlib.Path(__file__).resolve().parent
    for candidate in (script_dir.parent, pathlib.Path.cwd()):
        if (candidate / "upstream.toml").is_file() or (candidate / "pack").is_dir():
            return candidate
    return pathlib.Path.cwd()


def load_upstream_config(
    root: pathlib.Path, explicit_path: str | None
) -> UpstreamConfig:
    cfg_path = (
        pathlib.Path(explicit_path).expanduser().resolve()
        if explicit_path
        else root / "upstream.toml"
    )
    if not cfg_path.is_file():
        return UpstreamConfig(
            path=cfg_path,
            repo=DEFAULT_REPO,
            cache_dir=(root / DEFAULT_CACHE_DIR).resolve(),
            ref="",
            config_map=dict(DEFAULT_CONFIG_MAP),
            exclude_mods=[],
            exclude_configs=[],
        )

    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    upstream = cast("dict[str, Any]", data.get("upstream", {}))
    cfg_map_raw = cast("dict[str, Any]", data.get("config_map", {}))
    exclude = cast("dict[str, Any]", data.get("exclude", {}))

    repo = str(upstream.get("repo", DEFAULT_REPO))
    cache_rel = str(upstream.get("cache_dir", DEFAULT_CACHE_DIR))
    cache_dir = (
        pathlib.Path(cache_rel)
        if pathlib.Path(cache_rel).is_absolute()
        else (cfg_path.parent / cache_rel)
    ).resolve()
    ref = str(upstream.get("ref", "")).strip()
    config_map = (
        {str(k): str(v) for k, v in cfg_map_raw.items()}
        if cfg_map_raw
        else dict(DEFAULT_CONFIG_MAP)
    )
    exclude_mods = [str(x) for x in cast("list[Any]", exclude.get("mods", []))]
    exclude_configs = [str(x) for x in cast("list[Any]", exclude.get("configs", []))]

    return UpstreamConfig(
        path=cfg_path,
        repo=repo,
        cache_dir=cache_dir,
        ref=ref,
        config_map=config_map,
        exclude_mods=exclude_mods,
        exclude_configs=exclude_configs,
    )


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def save_upstream_config(cfg: UpstreamConfig, root: pathlib.Path) -> None:
    try:
        cache_str = cfg.cache_dir.relative_to(root).as_posix()
    except ValueError:
        cache_str = str(cfg.cache_dir)

    lines: list[str] = [
        "[upstream]",
        f"repo = {_toml_quote(cfg.repo)}",
        f"cache_dir = {_toml_quote(cache_str)}",
        "# Last synced FO Git tag (used as the 3-way merge base for configs and removal tracking).",
        f"ref = {_toml_quote(cfg.ref)}",
        "",
        "[config_map]",
        "# Longest-prefix rules mapping FO paths (under Packwiz/<mc>/) to local pack/ paths.",
    ]
    for src, dst in cfg.config_map.items():
        lines.append(f"{_toml_quote(src)} = {_toml_quote(dst)}")

    lines.extend(
        [
            "",
            "[exclude]",
            '# Modrinth mod-ids or file stems (e.g. "animatica") to ignore when syncing from FO.',
        ]
    )
    if cfg.exclude_mods:
        lines.append("mods = [")
        lines.extend(f"    {_toml_quote(m)}," for m in sorted(set(cfg.exclude_mods)))
        lines.append("]")
    else:
        lines.append("mods = []")

    lines.append(
        '# Local pack-relative config paths or globs (e.g. "config/isxander-main-menu-credits.json") to ignore.'
    )
    if cfg.exclude_configs:
        lines.append("configs = [")
        lines.extend(f"    {_toml_quote(c)}," for c in sorted(set(cfg.exclude_configs)))
        lines.append("]")
    else:
        lines.append("configs = []")

    cfg.path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_git(
    cache_dir: pathlib.Path, args: list[str], *, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cache_dir), *args],
        input=input_bytes,
        capture_output=True,
        check=False,
    )


def ensure_cache(cfg: UpstreamConfig, *, fetch: bool) -> None:
    if not (cfg.cache_dir / ".git").exists():
        cfg.cache_dir.parent.mkdir(parents=True, exist_ok=True)
        print(f"Cloning upstream into {cfg.cache_dir}...", file=sys.stderr)
        proc = subprocess.run(
            [
                "git",
                "clone",
                "--filter=blob:none",
                "--no-checkout",
                cfg.repo,
                str(cfg.cache_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to clone {cfg.repo}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return

    if fetch:
        proc = run_git(cfg.cache_dir, ["fetch", "--tags", "--prune", "origin"])
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            print(
                f"Warning: git fetch failed ({err}); using cached data.",
                file=sys.stderr,
            )


def parse_tag_version(
    tag: str,
) -> tuple[int, int, int, int, int, tuple[int | str, ...]] | None:
    match = SEMVER_TAG_RE.match(tag)
    if not match:
        return None
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    pre = match.group("pre")
    if not pre:
        # Pure stable release: stability=2, mr_patch=0
        return (major, minor, patch, 2, 0, ())
    mr_match = re.match(r"^mr\.(\d+)$", pre)
    if mr_match:
        # Modrinth-only re-tag on top of stable release
        return (major, minor, patch, 2, int(mr_match.group(1)), ())
    # Pre-release (alpha, beta, rc, etc.)
    lower = pre.lower()
    pre_rank = 1 if "rc" in lower else (0 if "beta" in lower else -1)
    parts: list[int | str] = [
        int(tok) if tok.isdigit() else tok for tok in re.split(r"[.\-]", lower)
    ]
    return (major, minor, patch, pre_rank, 0, tuple(parts))


def is_stable_tag(tag: str) -> bool:
    parsed = parse_tag_version(tag)
    if parsed is None:
        return False
    return parsed[3] >= 2


def list_tags_for_mc(cache_dir: pathlib.Path, mc_version: str) -> list[str]:
    """Return FO Git tags that released Packwiz/<mc_version>, sorted newest first."""
    pack_toml = f"Packwiz/{mc_version}/pack.toml"
    proc = run_git(
        cache_dir,
        ["log", "--all", "--format=%D", "--", pack_toml],
    )
    if proc.returncode != 0:
        return []

    tags: set[str] = set()
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        for part in line.split(","):
            token = part.strip()
            if token.startswith("tag: "):
                tags.add(token.removeprefix("tag: ").strip())

    def sort_key(
        tag: str,
    ) -> tuple[int, tuple[int, int, int, int, int, tuple[str, ...]], str]:
        parsed = parse_tag_version(tag)
        if parsed is None:
            return (0, (0, 0, 0, -9, 0, ()), tag)
        norm_parts = tuple(f"{p:08d}" if isinstance(p, int) else p for p in parsed[5])
        return (
            1,
            (parsed[0], parsed[1], parsed[2], parsed[3], parsed[4], norm_parts),
            tag,
        )

    return sorted(tags, key=sort_key, reverse=True)


def resolve_target_ref(
    cache_dir: pathlib.Path,
    mc_version: str,
    explicit_ref: str | None,
    *,
    allow_prerelease: bool,
) -> str:
    if explicit_ref:
        verify = run_git(
            cache_dir, ["rev-parse", "--verify", f"{explicit_ref}^{{commit}}"]
        )
        if verify.returncode != 0:
            raise RuntimeError(f"Git ref '{explicit_ref}' not found in {cache_dir}")
        return explicit_ref

    tags = list_tags_for_mc(cache_dir, mc_version)
    if not tags:
        raise RuntimeError(
            f"No Fabulously Optimized tags found for Packwiz/{mc_version}. "
            "Pass --ref <tag|origin/main> or --mc <version>."
        )

    if not allow_prerelease:
        stable = [t for t in tags if is_stable_tag(t)]
        if stable:
            return stable[0]
        raise RuntimeError(
            f"No stable FO tag found for MC {mc_version} "
            f"(latest prerelease: {tags[0]}). Re-run with --prerelease or --ref {tags[0]}."
        )

    return tags[0]


def read_git_tree_blobs(
    cache_dir: pathlib.Path, ref: str, prefix: str
) -> dict[str, bytes]:
    """Read all files under `<ref>:<prefix>` in two fast git calls (works with blobless clones)."""
    ls_proc = run_git(cache_dir, ["ls-tree", "-r", ref, prefix])
    if ls_proc.returncode != 0:
        return {}

    entries: list[tuple[str, str]] = []  # (rel_path, oid)
    prefix_slash = prefix.rstrip("/") + "/"
    for line in ls_proc.stdout.decode("utf-8", errors="replace").splitlines():
        if "\t" not in line:
            continue
        meta_part, full_path = line.split("\t", 1)
        fields = meta_part.split()
        if len(fields) < 3 or fields[1] != "blob":
            continue
        oid = fields[2]
        if full_path.startswith(prefix_slash):
            rel = full_path[len(prefix_slash) :]
            entries.append((rel, oid))

    if not entries:
        return {}

    batch_input = "".join(f"{oid}\n" for _, oid in entries).encode("ascii")
    cat_proc = run_git(cache_dir, ["cat-file", "--batch"], input_bytes=batch_input)
    if cat_proc.returncode != 0:
        err = cat_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git cat-file failed for {ref}:{prefix}: {err}")

    out = cat_proc.stdout
    pos = 0
    blobs: dict[str, bytes] = {}
    for rel, _ in entries:
        nl = out.find(b"\n", pos)
        if nl == -1:
            break
        header = out[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        parts = header.split()
        if len(parts) < 3 or parts[1] == "missing":
            continue
        size = int(parts[2])
        blobs[rel] = out[pos : pos + size]
        pos += size + 1  # skip trailing newline after blob

    return blobs


def parse_meta_item(rel_path: str, raw: bytes) -> MetaItem | None:
    if not rel_path.endswith(".pw.toml"):
        return None
    parts = pathlib.PurePosixPath(rel_path).parts
    if len(parts) < 2 or parts[0] not in MANAGED_META_DIRS:
        return None

    try:
        meta = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None

    stem = pathlib.PurePosixPath(rel_path).name.removesuffix(".pw.toml")
    update = cast("dict[str, Any]", meta.get("update", {}))
    mr_raw = update.get("modrinth")
    mr = cast("dict[str, Any]", mr_raw) if isinstance(mr_raw, dict) else None
    cf_raw = update.get("curseforge")
    cf = cast("dict[str, Any]", cf_raw) if isinstance(cf_raw, dict) else None

    mr_id = str(mr["mod-id"]) if mr and mr.get("mod-id") else None
    mr_ver = str(mr["version"]) if mr and mr.get("version") else None

    if mr_id:
        mod_key = f"mr:{mr_id}"
    elif cf and cf.get("project-id"):
        mod_key = f"cf:{cf['project-id']}"
    else:
        mod_key = f"stem:{stem.lower()}"

    return MetaItem(
        rel_path=rel_path,
        category=parts[0],
        stem=stem,
        name=str(meta.get("name", stem)),
        filename=str(meta.get("filename", "")),
        side=str(meta.get("side", "both")),
        mod_key=mod_key,
        modrinth_id=mr_id,
        modrinth_version=mr_ver,
        content=raw,
    )


def load_local_pack(
    pack_dir: pathlib.Path,
) -> tuple[str, dict[str, MetaItem], dict[str, bytes]]:
    pack_toml = tomllib.loads((pack_dir / "pack.toml").read_text(encoding="utf-8"))
    mc_version = str(
        cast("dict[str, Any]", pack_toml.get("versions", {})).get("minecraft", "")
    )

    index_rel = str(
        cast("dict[str, Any]", pack_toml.get("index", {})).get("file", "index.toml")
    )
    index_data = tomllib.loads((pack_dir / index_rel).read_text(encoding="utf-8"))

    metas: dict[str, MetaItem] = {}
    configs: dict[str, bytes] = {}
    for entry_raw in cast("list[Any]", index_data.get("files", [])):
        entry = cast("dict[str, Any]", entry_raw)
        rel = str(entry["file"])
        full = pack_dir / rel
        if not full.is_file():
            continue
        raw = full.read_bytes()
        if entry.get("metafile"):
            item = parse_meta_item(rel, raw)
            if item:
                metas[item.mod_key] = item
        elif rel.startswith("config/"):
            configs[rel] = raw

    # Also include any untracked local config files under pack/config/ (excluding pack/config/FO/).
    cfg_root = pack_dir / "config"
    if cfg_root.is_dir():
        for p in sorted(cfg_root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(pack_dir).as_posix()
            if rel.startswith("config/FO/") or rel in configs:
                continue
            configs[rel] = p.read_bytes()

    return mc_version, metas, configs


def map_fo_config_path(fo_rel: str, config_map: dict[str, str]) -> str | None:
    if not fo_rel.startswith("config/"):
        return None
    # Match longest rule first.
    for src in sorted(config_map, key=len, reverse=True):
        dst = config_map[src]
        if src.endswith("/"):
            if fo_rel.startswith(src):
                return dst + fo_rel[len(src) :]
        elif fo_rel == src:
            return dst
    return None


def load_fo_snapshot(
    cache_dir: pathlib.Path,
    ref: str,
    mc_version: str,
    config_map: dict[str, str],
) -> tuple[dict[str, MetaItem], dict[str, ConfigEntry]]:
    blobs = read_git_tree_blobs(cache_dir, ref, f"Packwiz/{mc_version}")
    metas: dict[str, MetaItem] = {}
    configs: dict[str, ConfigEntry] = {}

    for rel, raw in sorted(blobs.items()):
        if rel.endswith(".pw.toml"):
            item = parse_meta_item(rel, raw)
            if item:
                metas[item.mod_key] = item
            continue
        mapped = map_fo_config_path(rel, config_map)
        if mapped:
            # Prefer direct config/ over modpack_defaults/ only if both map to the same destination.
            if mapped in configs and rel.startswith("config/modpack_defaults/"):
                continue
            configs[mapped] = ConfigEntry(local_path=mapped, fo_path=rel, content=raw)

    return metas, configs


def is_mod_excluded(item: MetaItem, exclude_mods: list[str]) -> bool:
    tokens = {x.lower() for x in exclude_mods}
    if item.stem.lower() in tokens or item.name.lower() in tokens:
        return True
    return bool(item.modrinth_id and item.modrinth_id.lower() in tokens)


def is_config_excluded(local_path: str, exclude_configs: list[str]) -> bool:
    for pattern in exclude_configs:
        if local_path == pattern or fnmatch.fnmatch(local_path, pattern):
            return True
    return False


def build_sync_plan(
    pack_dir: pathlib.Path,
    cfg: UpstreamConfig,
    mc_version: str,
    target_ref: str,
) -> SyncPlan:
    _, local_metas, local_configs = load_local_pack(pack_dir)
    fo_target_metas, fo_target_configs = load_fo_snapshot(
        cfg.cache_dir, target_ref, mc_version, cfg.config_map
    )

    fo_base_metas: dict[str, MetaItem] = {}
    fo_base_configs: dict[str, ConfigEntry] = {}
    if cfg.ref:
        fo_base_metas, fo_base_configs = load_fo_snapshot(
            cfg.cache_dir, cfg.ref, mc_version, cfg.config_map
        )

    shared_updates: list[SharedModDiff] = []
    new_mods: list[MetaItem] = []
    excluded_mods: list[MetaItem] = []

    for mod_key, fo_item in sorted(
        fo_target_metas.items(), key=lambda kv: kv[1].rel_path.lower()
    ):
        if mod_key in local_metas:
            local_item = local_metas[mod_key]
            ver_changed = (
                local_item.modrinth_version != fo_item.modrinth_version
                if (local_item.modrinth_version or fo_item.modrinth_version)
                else local_item.filename != fo_item.filename
            )
            side_differs = local_item.side != fo_item.side
            if ver_changed:
                shared_updates.append(
                    SharedModDiff(
                        local=local_item,
                        fo=fo_item,
                        version_changed=ver_changed,
                        side_differs=side_differs,
                    )
                )
        elif is_mod_excluded(fo_item, cfg.exclude_mods):
            excluded_mods.append(fo_item)
        else:
            new_mods.append(fo_item)

    removed_mods: list[MetaItem] = []
    if fo_base_metas:
        for mod_key, _base_item in sorted(
            fo_base_metas.items(), key=lambda kv: kv[1].rel_path.lower()
        ):
            if mod_key not in fo_target_metas and mod_key in local_metas:
                removed_mods.append(local_metas[mod_key])

    config_diffs: list[ConfigDiff] = []
    excluded_configs: list[str] = []

    all_cfg_paths = sorted(set(fo_target_configs) | set(fo_base_configs))
    for local_path in all_cfg_paths:
        if is_config_excluded(local_path, cfg.exclude_configs):
            excluded_configs.append(local_path)
            continue

        base_entry = fo_base_configs.get(local_path)
        target_entry = fo_target_configs.get(local_path)
        local_bytes = local_configs.get(local_path)

        if target_entry and local_bytes is None:
            config_diffs.append(
                ConfigDiff(
                    local_path=local_path,
                    fo_path=target_entry.fo_path,
                    kind="new",
                    base_bytes=base_entry.content if base_entry else None,
                    local_bytes=None,
                    target_bytes=target_entry.content,
                )
            )
        elif target_entry and local_bytes is not None:
            if local_bytes == target_entry.content:
                continue
            if cfg.ref:
                # 3-way aware: only flag if FO actually changed this file since base_ref.
                if (
                    base_entry is not None
                    and base_entry.content == target_entry.content
                ):
                    continue
                kind = "changed"
            else:
                kind = "differs"
            config_diffs.append(
                ConfigDiff(
                    local_path=local_path,
                    fo_path=target_entry.fo_path,
                    kind=kind,
                    base_bytes=base_entry.content if base_entry else None,
                    local_bytes=local_bytes,
                    target_bytes=target_entry.content,
                )
            )
        elif not target_entry and base_entry and local_bytes is not None:
            config_diffs.append(
                ConfigDiff(
                    local_path=local_path,
                    fo_path=None,
                    kind="removed",
                    base_bytes=base_entry.content,
                    local_bytes=local_bytes,
                    target_bytes=None,
                )
            )

    return SyncPlan(
        mc_version=mc_version,
        base_ref=cfg.ref,
        target_ref=target_ref,
        shared_updates=shared_updates,
        new_mods=new_mods,
        removed_mods=removed_mods,
        excluded_mods=excluded_mods,
        config_diffs=config_diffs,
        excluded_configs=excluded_configs,
    )


def _c(text: str, code: str, *, use_color: bool) -> str:
    return f"{code}{text}{ANSI_RESET}" if use_color else text


def format_status(plan: SyncPlan, *, show_excluded: bool, use_color: bool) -> str:
    base_str = plan.base_ref or "none (initial sync)"
    lines: list[str] = [
        _c(
            f"Upstream: Fabulously Optimized | MC {plan.mc_version} | Base: {base_str} -> Target: {plan.target_ref}",
            ANSI_BOLD,
            use_color=use_color,
        ),
        "",
    ]

    if plan.shared_updates:
        lines.append(
            _c(
                f"Shared mods with FO version differences ({len(plan.shared_updates)}):",
                ANSI_CYAN,
                use_color=use_color,
            )
        )
        for diff in plan.shared_updates:
            side_note = (
                f" [local side={diff.local.side}, FO={diff.fo.side}]"
                if diff.side_differs
                else ""
            )
            lines.append(
                f"  ~ {diff.local.stem} ({diff.local.name}): "
                f"{diff.local.filename} -> {diff.fo.filename}{side_note}"
            )
        lines.append("")

    if plan.new_mods:
        lines.append(
            _c(f"New in FO ({len(plan.new_mods)}):", ANSI_GREEN, use_color=use_color)
        )
        lines.extend(
            f"  + {item.stem} ({item.name}) [{item.category}, side={item.side}]"
            for item in plan.new_mods
        )
        lines.append("")

    if plan.removed_mods:
        lines.append(
            _c(
                f"Removed from FO since {plan.base_ref} ({len(plan.removed_mods)}):",
                ANSI_RED,
                use_color=use_color,
            )
        )
        lines.extend(
            f"  - {item.stem} ({item.name}) [{item.rel_path}]"
            for item in plan.removed_mods
        )
        lines.append("")

    if plan.config_diffs:
        lines.append(
            _c(f"Configs ({len(plan.config_diffs)}):", ANSI_YELLOW, use_color=use_color)
        )
        for cdiff in plan.config_diffs:
            tag = {
                "new": "+",
                "changed": "~",
                "differs": "?",
                "removed": "-",
            }.get(cdiff.kind, "?")
            lines.append(f"  {tag} [{cdiff.kind:7}] {cdiff.local_path}")
        lines.append("")

    if show_excluded and (plan.excluded_mods or plan.excluded_configs):
        lines.append(_c("Excluded:", ANSI_DIM, use_color=use_color))
        lines.extend(
            f"  x mod    {item.stem} ({item.name})" for item in plan.excluded_mods
        )
        lines.extend(f"  x config {path}" for path in plan.excluded_configs)
        lines.append("")

    if not (
        plan.shared_updates or plan.new_mods or plan.removed_mods or plan.config_diffs
    ):
        lines.append("Everything is up to date with FO (excluding ignored items).")
    else:
        lines.append(
            f"Summary: {len(plan.shared_updates)} shared diffs, "
            f"{len(plan.new_mods)} new mods, "
            f"{len(plan.removed_mods)} removed mods, "
            f"{len(plan.config_diffs)} config diffs "
            f"({len(plan.excluded_mods)} mods / {len(plan.excluded_configs)} configs excluded)"
        )

    return "\n".join(lines)


def apply_mod_pull(
    pack_dir: pathlib.Path, fo_item: MetaItem, local_item: MetaItem | None
) -> str:
    content_text = fo_item.content.decode("utf-8")
    if local_item is not None:
        # Preserve local filename path AND local side override.
        if local_item.side != fo_item.side:
            content_text = re.sub(
                r'^side\s*=\s*"[^"]*"',
                f'side = "{local_item.side}"',
                content_text,
                count=1,
                flags=re.MULTILINE,
            )
        dest = pack_dir / local_item.rel_path
        dest.write_text(content_text, encoding="utf-8")
        return f"updated {local_item.rel_path} (kept side={local_item.side})"

    dest = pack_dir / fo_item.rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content_text, encoding="utf-8")
    return f"added {fo_item.rel_path}"


def apply_config_pull(
    pack_dir: pathlib.Path,
    cdiff: ConfigDiff,
    target_ref: str,
    *,
    overwrite: bool = False,
) -> tuple[str, bool]:
    """Copy or 3-way merge a config file. Returns (status_message, has_conflicts)."""
    if cdiff.target_bytes is None:
        return (f"skipped {cdiff.local_path} (removed upstream)", False)

    dest = pack_dir / cdiff.local_path
    dest.parent.mkdir(parents=True, exist_ok=True)

    if cdiff.local_bytes is None or overwrite:
        dest.write_bytes(cdiff.target_bytes)
        action = "overwrote" if cdiff.local_bytes is not None else "added"
        return (f"{action} {cdiff.local_path}", False)

    # 3-way merge using git merge-file.
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = pathlib.Path(tmp)
        ours = tmp_dir / "ours"
        base = tmp_dir / "base"
        theirs = tmp_dir / "theirs"
        ours.write_bytes(cdiff.local_bytes)
        base.write_bytes(cdiff.base_bytes if cdiff.base_bytes is not None else b"")
        theirs.write_bytes(cdiff.target_bytes)

        proc = subprocess.run(
            [
                "git",
                "merge-file",
                "-L",
                "local",
                "-L",
                f"FO base ({'none' if cdiff.base_bytes is None else 'synced'})",
                "-L",
                f"FO ({target_ref})",
                str(ours),
                str(base),
                str(theirs),
            ],
            capture_output=True,
            check=False,
        )
        merged = ours.read_bytes()
        dest.write_bytes(merged)
        if proc.returncode == 0:
            return (f"merged {cdiff.local_path} cleanly", False)
        if proc.returncode > 0:
            return (
                f"merged {cdiff.local_path} WITH CONFLICTS ({proc.returncode}) — resolve in VS Code",
                True,
            )
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git merge-file failed for {cdiff.local_path}: {err}")


def print_config_diff(cdiff: ConfigDiff, target_ref: str, *, use_color: bool) -> None:
    if cdiff.target_bytes is None:
        print(f"File {cdiff.local_path} was removed in FO ({target_ref}).")
        return
    try:
        target_lines = cdiff.target_bytes.decode("utf-8").splitlines(keepends=True)
        left_bytes = (
            cdiff.base_bytes
            if (cdiff.base_bytes is not None and cdiff.kind == "changed")
            else (cdiff.local_bytes or b"")
        )
        left_label = (
            "FO base"
            if (cdiff.base_bytes is not None and cdiff.kind == "changed")
            else ("local" if cdiff.local_bytes is not None else "/dev/null")
        )
        left_lines = left_bytes.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        print(f"(Binary file: {cdiff.local_path})")
        return

    diff_lines = list(
        difflib.unified_diff(
            left_lines,
            target_lines,
            fromfile=f"{left_label}:{cdiff.local_path}",
            tofile=f"FO({target_ref}):{cdiff.fo_path or cdiff.local_path}",
            n=3,
        )
    )
    if not diff_lines:
        print("(No textual diff)")
        return
    for line in diff_lines:
        if use_color:
            if line.startswith("+") and not line.startswith("+++"):
                sys.stdout.write(f"{ANSI_GREEN}{line}{ANSI_RESET}")
            elif line.startswith("-") and not line.startswith("---"):
                sys.stdout.write(f"{ANSI_RED}{line}{ANSI_RESET}")
            elif line.startswith("@@"):
                sys.stdout.write(f"{ANSI_CYAN}{line}{ANSI_RESET}")
            else:
                sys.stdout.write(line)
        else:
            sys.stdout.write(line)
    if not diff_lines[-1].endswith("\n"):
        print()


def refresh_pack(pack_dir: pathlib.Path) -> bool:
    proc = subprocess.run(
        ["packwiz", "refresh"],
        cwd=pack_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip()
        print(f"Warning: 'packwiz refresh' failed: {msg}", file=sys.stderr)
        return False
    return True


def match_mod_query(query: str, items: list[MetaItem]) -> MetaItem | None:
    q = query.lower().removesuffix(".pw.toml")
    for item in items:
        if (
            item.stem.lower() == q
            or item.name.lower() == q
            or (item.modrinth_id and item.modrinth_id.lower() == q)
            or item.rel_path.lower() == query.lower()
        ):
            return item
    return None


def match_config_query(query: str, diffs: list[ConfigDiff]) -> ConfigDiff | None:
    q = query.lstrip("./")
    for cdiff in diffs:
        if (
            cdiff.local_path == q
            or cdiff.local_path == f"config/{q}"
            or pathlib.PurePosixPath(cdiff.local_path).name == q
        ):
            return cdiff
    return None


def run_interactive_review(
    root: pathlib.Path,
    pack_dir: pathlib.Path,
    cfg: UpstreamConfig,
    plan: SyncPlan,
    *,
    use_color: bool,
    no_refresh: bool,
) -> int:
    print(format_status(plan, show_excluded=False, use_color=use_color))
    print()

    changed_pack = False
    changed_cfg = False
    conflicts: list[str] = []
    quit_early = False

    if plan.shared_updates:
        print(_c("--- Review shared mod updates ---", ANSI_CYAN, use_color=use_color))
        for diff in plan.shared_updates:
            print(
                f"  {diff.local.name} ({diff.local.stem}): "
                f"{diff.local.filename} -> {diff.fo.filename} (side={diff.local.side})"
            )
            while True:
                ans = input("  [p]ull / [s]kip / [q]uit? ").strip().lower()
                if ans in ("p", "pull"):
                    print("   ", apply_mod_pull(pack_dir, diff.fo, diff.local))
                    changed_pack = True
                    break
                if ans in ("s", "skip", ""):
                    break
                if ans in ("q", "quit"):
                    quit_early = True
                    break
            if quit_early:
                break

    if not quit_early and plan.new_mods:
        print(_c("\n--- Review new FO mods ---", ANSI_GREEN, use_color=use_color))
        for item in plan.new_mods:
            print(f"  + {item.name} ({item.stem}) [{item.category}, side={item.side}]")
            while True:
                ans = input("  [p]ull / [s]kip / [e]xclude / [q]uit? ").strip().lower()
                if ans in ("p", "pull"):
                    print("   ", apply_mod_pull(pack_dir, item, None))
                    changed_pack = True
                    break
                if ans in ("e", "exclude"):
                    cfg.exclude_mods.append(item.stem)
                    changed_cfg = True
                    print(f"    excluded {item.stem}")
                    break
                if ans in ("s", "skip", ""):
                    break
                if ans in ("q", "quit"):
                    quit_early = True
                    break
            if quit_early:
                break

    if not quit_early and plan.removed_mods:
        print(
            _c("\n--- Review mods removed from FO ---", ANSI_RED, use_color=use_color)
        )
        for item in plan.removed_mods:
            print(f"  - {item.name} ({item.stem}) [{item.rel_path}]")
            while True:
                ans = input("  [r]emove locally / [k]eep / [q]uit? ").strip().lower()
                if ans in ("r", "remove"):
                    target_file = pack_dir / item.rel_path
                    if target_file.is_file():
                        target_file.unlink()
                        changed_pack = True
                        print(f"    removed {item.rel_path}")
                    break
                if ans in ("k", "keep", ""):
                    break
                if ans in ("q", "quit"):
                    quit_early = True
                    break
            if quit_early:
                break

    if not quit_early and plan.config_diffs:
        print(_c("\n--- Review configs ---", ANSI_YELLOW, use_color=use_color))
        for cdiff in plan.config_diffs:
            print(f"  [{cdiff.kind}] {cdiff.local_path}")
            while True:
                if cdiff.kind == "removed":
                    prompt = "  [r]emove locally / [k]eep / [e]xclude / [q]uit? "
                elif cdiff.kind == "new":
                    prompt = "  [p]ull / [d]iff / [s]kip / [e]xclude / [q]uit? "
                else:
                    prompt = "  [m]erge / [o]verwrite / [d]iff / [s]kip / [e]xclude / [q]uit? "
                ans = input(prompt).strip().lower()
                if ans in ("d", "diff"):
                    print_config_diff(cdiff, plan.target_ref, use_color=use_color)
                    continue
                if cdiff.kind == "removed" and ans in ("r", "remove"):
                    target_file = pack_dir / cdiff.local_path
                    if target_file.is_file():
                        target_file.unlink()
                        changed_pack = True
                        print(f"    removed {cdiff.local_path}")
                    break
                if cdiff.kind == "new" and ans in ("p", "pull"):
                    msg, _ = apply_config_pull(pack_dir, cdiff, plan.target_ref)
                    print("   ", msg)
                    changed_pack = True
                    break
                if cdiff.kind in ("changed", "differs") and ans in ("m", "merge"):
                    msg, conflicted = apply_config_pull(
                        pack_dir, cdiff, plan.target_ref
                    )
                    print("   ", msg)
                    changed_pack = True
                    if conflicted:
                        conflicts.append(cdiff.local_path)
                    break
                if cdiff.kind in ("changed", "differs") and ans in ("o", "overwrite"):
                    msg, _ = apply_config_pull(
                        pack_dir, cdiff, plan.target_ref, overwrite=True
                    )
                    print("   ", msg)
                    changed_pack = True
                    break
                if ans in ("e", "exclude"):
                    cfg.exclude_configs.append(cdiff.local_path)
                    changed_cfg = True
                    print(f"    excluded {cdiff.local_path}")
                    break
                if ans in ("s", "skip", "k", "keep", ""):
                    break
                if ans in ("q", "quit"):
                    quit_early = True
                    break
            if quit_early:
                break

    if not quit_early and cfg.ref != plan.target_ref:
        mark = (
            input(f"\nMark {plan.target_ref} as synced in upstream.toml? [y/N] ")
            .strip()
            .lower()
        )
        if mark in ("y", "yes"):
            cfg.ref = plan.target_ref
            changed_cfg = True

    if changed_cfg:
        save_upstream_config(cfg, root)
        print(f"Saved {cfg.path}")

    if changed_pack and not no_refresh and refresh_pack(pack_dir):
        print("Refreshed pack/index.toml")

    if conflicts:
        print("\nFiles with merge conflicts to resolve:")
        for path in conflicts:
            print(f"  - pack/{path}")
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="Path to upstream.toml (default: repo root).")
    common.add_argument(
        "--pack-dir", help="Path to local packwiz directory (default: pack/)."
    )
    common.add_argument(
        "--mc", help="Override Minecraft version (default: pack/pack.toml)."
    )
    common.add_argument(
        "--ref", help="Explicit FO Git tag/commit/branch to compare against."
    )
    common.add_argument(
        "--prerelease",
        action="store_true",
        help="Allow FO pre-release tags (-alpha/-beta) when auto-selecting target tag.",
    )
    common.add_argument(
        "--no-fetch",
        action="store_true",
        help="Do not fetch from GitHub; use the local .cache/fo clone as-is.",
    )
    common.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="Colorize output (default: auto).",
    )

    parser = argparse.ArgumentParser(
        description="Manually sync mods and configs from Fabulously Optimized upstream."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser(
        "status", parents=[common], help="Show mods and configs differing from FO."
    )
    p_status.add_argument(
        "--show-excluded",
        action="store_true",
        help="Also list items excluded in upstream.toml.",
    )

    p_tags = sub.add_parser(
        "tags",
        parents=[common],
        help="List available FO tags for the target MC version.",
    )
    p_tags.add_argument(
        "--limit", type=int, default=15, help="Max tags to display (default: 15)."
    )

    p_pull = sub.add_parser(
        "pull", parents=[common], help="Selectively pull mods and/or configs from FO."
    )
    p_pull.add_argument(
        "--mod",
        action="append",
        default=[],
        metavar="NAME",
        help="Mod slug, name, or Modrinth ID to pull (repeatable).",
    )
    p_pull.add_argument(
        "--config-file",
        action="append",
        default=[],
        metavar="PATH",
        help="Config path or filename to pull/3-way-merge (repeatable).",
    )
    p_pull.add_argument(
        "--shared-mods",
        action="store_true",
        help="Pull version updates for all shared mods (preserving local side).",
    )
    p_pull.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing config files directly instead of 3-way merging.",
    )
    p_pull.add_argument(
        "--no-refresh",
        action="store_true",
        help="Skip running 'packwiz refresh' after pulling.",
    )

    p_review = sub.add_parser(
        "review",
        parents=[common],
        help="Interactively review and apply FO mod/config updates.",
    )
    p_review.add_argument(
        "--no-refresh",
        action="store_true",
        help="Skip running 'packwiz refresh' after reviewing.",
    )

    p_excl = sub.add_parser(
        "exclude",
        parents=[common],
        help="Add mods or configs to upstream.toml exclude list.",
    )
    p_excl.add_argument(
        "--mod",
        action="append",
        default=[],
        metavar="NAME",
        help="Mod stem or Modrinth ID to exclude (repeatable).",
    )
    p_excl.add_argument(
        "--config-file",
        action="append",
        default=[],
        metavar="PATH",
        help="Config path or glob pattern to exclude (repeatable).",
    )

    sub.add_parser(
        "mark",
        parents=[common],
        help="Mark the resolved target FO tag as the synced baseline in upstream.toml.",
    )

    return parser


def run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = find_repo_root()
    pack_dir = (
        pathlib.Path(args.pack_dir).expanduser().resolve()
        if args.pack_dir
        else (root / "pack").resolve()
    )
    if not (pack_dir / "pack.toml").is_file():
        print(f"Error: pack.toml not found in {pack_dir}", file=sys.stderr)
        return 2

    cfg = load_upstream_config(root, args.config)
    use_color = args.color == "always" or (
        args.color == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    )

    if args.command == "exclude":
        if not args.mod and not args.config_file:
            print(
                "Specify at least one --mod or --config-file to exclude.",
                file=sys.stderr,
            )
            return 2
        for m in args.mod:
            val = m.strip().removesuffix(".pw.toml")
            if val and val not in cfg.exclude_mods:
                cfg.exclude_mods.append(val)
        for c in args.config_file:
            val = c.strip().lstrip("./")
            if val and not val.startswith("config/"):
                val = f"config/{val}"
            if val and val not in cfg.exclude_configs:
                cfg.exclude_configs.append(val)
        save_upstream_config(cfg, root)
        print(f"Updated exclusions in {cfg.path}")
        return 0

    try:
        ensure_cache(cfg, fetch=not args.no_fetch)
        local_mc, local_metas, _ = load_local_pack(pack_dir)
        mc_version = args.mc or local_mc
    except (FileNotFoundError, RuntimeError, tomllib.TOMLDecodeError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2

    if args.command == "tags":
        tags = list_tags_for_mc(cfg.cache_dir, mc_version)
        if not tags:
            print(f"No FO tags found for MC {mc_version}")
            return 1
        print(f"FO tags for MC {mc_version}:")
        for tag in tags[: args.limit]:
            kind = "stable" if is_stable_tag(tag) else "prerelease"
            marker = " (synced)" if tag == cfg.ref else ""
            print(f"  {tag:24} [{kind}]{marker}")
        return 0

    try:
        target_ref = resolve_target_ref(
            cfg.cache_dir,
            mc_version,
            args.ref,
            allow_prerelease=args.prerelease,
        )
    except RuntimeError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2

    if args.command == "mark":
        cfg.ref = target_ref
        save_upstream_config(cfg, root)
        print(f"Marked {target_ref} as synced baseline in {cfg.path}")
        return 0

    try:
        plan = build_sync_plan(pack_dir, cfg, mc_version, target_ref)
    except RuntimeError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2

    if args.command == "status":
        print(
            format_status(plan, show_excluded=args.show_excluded, use_color=use_color)
        )
        return 0

    if args.command == "review":
        return run_interactive_review(
            root,
            pack_dir,
            cfg,
            plan,
            use_color=use_color,
            no_refresh=args.no_refresh,
        )

    if args.command == "pull":
        if not (args.mod or args.config_file or args.shared_mods):
            print(
                "Specify --mod <name>, --config-file <path>, or --shared-mods.",
                file=sys.stderr,
            )
            return 2

        fo_all_mods = (
            [d.fo for d in plan.shared_updates] + plan.new_mods + plan.excluded_mods
        )
        changed_pack = False
        conflicts: list[str] = []
        had_error = False

        if args.shared_mods:
            for diff in plan.shared_updates:
                print(apply_mod_pull(pack_dir, diff.fo, diff.local))
                changed_pack = True

        for query in args.mod:
            fo_item = match_mod_query(query, fo_all_mods)
            if fo_item is None:
                # Also check up-to-date FO mods in case user explicitly requested one.
                fo_all_snapshot, _ = load_fo_snapshot(
                    cfg.cache_dir, target_ref, mc_version, cfg.config_map
                )
                fo_item = match_mod_query(query, list(fo_all_snapshot.values()))
            if fo_item is None:
                print(f"Mod not found in FO ({target_ref}): {query}", file=sys.stderr)
                had_error = True
                continue
            local_item = local_metas.get(fo_item.mod_key)
            print(apply_mod_pull(pack_dir, fo_item, local_item))
            changed_pack = True

        for query in args.config_file:
            cdiff = match_config_query(query, plan.config_diffs)
            if cdiff is None:
                _, fo_cfgs = load_fo_snapshot(
                    cfg.cache_dir, target_ref, mc_version, cfg.config_map
                )
                _, _, local_cfgs = load_local_pack(pack_dir)
                q = query.lstrip("./")
                for lp, entry in fo_cfgs.items():
                    if lp in (q, f"config/{q}") or pathlib.PurePosixPath(lp).name == q:
                        cdiff = ConfigDiff(
                            local_path=lp,
                            fo_path=entry.fo_path,
                            kind="differs" if lp in local_cfgs else "new",
                            base_bytes=None,
                            local_bytes=local_cfgs.get(lp),
                            target_bytes=entry.content,
                        )
                        break
            if cdiff is None:
                print(
                    f"Config not found in FO ({target_ref}): {query}", file=sys.stderr
                )
                had_error = True
                continue
            msg, conflicted = apply_config_pull(
                pack_dir, cdiff, target_ref, overwrite=args.overwrite
            )
            print(msg)
            changed_pack = True
            if conflicted:
                conflicts.append(cdiff.local_path)

        if changed_pack and not args.no_refresh and refresh_pack(pack_dir):
            print("Refreshed pack/index.toml")

        if conflicts:
            print("\nFiles with merge conflicts to resolve:")
            for path in conflicts:
                print(f"  - pack/{path}")
            return 1
        return 1 if had_error else 0

    return 0


if __name__ == "__main__":
    raise SystemExit(run())
