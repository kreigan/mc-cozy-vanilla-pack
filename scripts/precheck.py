#!/usr/bin/env python3
"""Check whether this packwiz project can be upgraded to a target Minecraft version."""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import json
import os
import pathlib
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, cast

MODRINTH_API = "https://api.modrinth.com/v2"
USER_AGENT = "mc-cozy-vanilla-pack/precheck/2.0"
KNOWN_MOD_LOADERS = ("fabric", "neoforge", "forge", "quilt", "liteloader")
IRIS_MODRINTH_ID = "YL57xq9U"
CHANNEL_PRIORITY = {"release": 0, "beta": 1, "alpha": 2}
CATEGORY_LABELS = {
    "mods": "mod",
    "resourcepacks": "resourcepack",
    "shaderpacks": "shaderpack",
    "datapacks": "datapack",
}
CATEGORY_SORT = {
    "mod": 0,
    "resourcepack": 1,
    "shaderpack": 2,
    "datapack": 3,
}
ANSI_LIGHT_RED = "\033[91m"
ANSI_LIGHT_YELLOW = "\033[93m"
ANSI_LIGHT_MAGENTA = "\033[95m"
ANSI_RESET = "\033[0m"


@dataclasses.dataclass(frozen=True)
class PackInfo:
    name: str
    version: str
    minecraft: str
    loader: str | None
    loader_version: str | None
    pack_dir: pathlib.Path
    index_path: pathlib.Path


@dataclasses.dataclass
class PackItem:
    rel_path: str
    category: str
    name: str
    filename: str
    side: str
    optional: bool
    source: str
    modrinth_id: str | None = None
    modrinth_version: str | None = None
    download_hash: str | None = None
    download_hash_format: str | None = None


@dataclasses.dataclass
class CheckResult:
    item: PackItem
    status: str  # OK, NO, UNCHECKED, ERROR
    blocking: bool
    matched_game_versions: list[str] = dataclasses.field(default_factory=list[str])
    best_channel: str | None = None
    current_compatible: bool = False
    latest_game_version: str | None = None
    current_version_number: str | None = None
    matched_version_number: str | None = None
    detail: str = ""
    project_title: str | None = None
    project_url: str | None = None


class ModrinthClient:
    def __init__(self, timeout: float = 20.0, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = retries

    def request(
        self, path: str, *, params: dict[str, Any] | None = None, data: Any = None
    ) -> Any:
        url = f"{MODRINTH_API}{path}"
        if params:
            encoded_params: dict[str, str] = {}
            for key, value in params.items():
                if value is None:
                    continue
                if isinstance(value, bool):
                    encoded_params[key] = "true" if value else "false"
                elif isinstance(value, (list, dict)):
                    encoded_params[key] = json.dumps(value, separators=(",", ":"))
                else:
                    encoded_params[key] = str(value)
            if encoded_params:
                url = f"{url}?{urllib.parse.urlencode(encoded_params)}"

        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"

        last_err: Exception | None = None
        for attempt in range(self.retries):
            req = urllib.request.Request(url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                last_err = err
                if err.code == 429 and attempt + 1 < self.retries:
                    reset = err.headers.get("X-Ratelimit-Reset") or err.headers.get(
                        "Retry-After"
                    )
                    wait = (
                        float(reset) + 0.5
                        if reset and reset.isdigit()
                        else 2.0 * (attempt + 1)
                    )
                    time.sleep(min(wait, 60.0))
                    continue
                if 500 <= err.code < 600 and attempt + 1 < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as err:
                last_err = err
                if attempt + 1 < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        assert last_err is not None
        raise last_err

    def get_game_versions(self) -> list[dict[str, Any]]:
        return self.request("/tag/game_version")

    def get_projects(self, project_ids: list[str]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        unique_ids = sorted(set(project_ids))
        for i in range(0, len(unique_ids), 100):
            chunk = unique_ids[i : i + 100]
            for proj in self.request("/projects", params={"ids": chunk}):
                result[proj["id"]] = proj
        return result

    def get_versions(self, version_ids: list[str]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        unique_ids = sorted(set(version_ids))
        for i in range(0, len(unique_ids), 100):
            chunk = unique_ids[i : i + 100]
            for ver in self.request("/versions", params={"ids": chunk}):
                result[ver["id"]] = ver
        return result

    def lookup_hashes(
        self, hashes: list[str], algorithm: str
    ) -> dict[str, dict[str, Any]]:
        if not hashes:
            return {}
        result: dict[str, dict[str, Any]] = {}
        unique_hashes = sorted(set(hashes))
        for i in range(0, len(unique_hashes), 100):
            chunk = unique_hashes[i : i + 100]
            found = self.request(
                "/version_files", data={"hashes": chunk, "algorithm": algorithm}
            )
            result.update(found)
        return result

    def get_project_versions(
        self, project_id: str, loaders: list[str] | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"include_changelog": False}
        if loaders:
            params["loaders"] = loaders
        return self.request(
            f"/project/{urllib.parse.quote(project_id, safe='')}/version", params=params
        )


def resolve_pack_dir(explicit_dir: str | None) -> pathlib.Path:
    if explicit_dir:
        pack_dir = pathlib.Path(explicit_dir).expanduser().resolve()
        if not (pack_dir / "pack.toml").is_file():
            raise FileNotFoundError(f"pack.toml not found in {pack_dir}")
        return pack_dir

    script_dir = pathlib.Path(__file__).resolve().parent
    cwd = pathlib.Path.cwd()
    candidates = [
        script_dir.parent / "pack",
        script_dir,
        cwd,
        cwd / "pack",
    ]
    for candidate in candidates:
        if (candidate / "pack.toml").is_file():
            return candidate

    raise FileNotFoundError(
        "Could not find pack.toml in pack/, next to precheck.py, or in current directory"
    )


def load_pack(
    pack_dir: pathlib.Path, loader_override: str | None = None
) -> tuple[PackInfo, list[PackItem]]:
    pack_toml_path = pack_dir / "pack.toml"
    pack_data = tomllib.loads(pack_toml_path.read_text(encoding="utf-8"))

    versions = pack_data.get("versions", {})
    minecraft = str(versions.get("minecraft", "?"))

    loader = loader_override
    loader_version: str | None = None
    if loader:
        loader_version = str(versions[loader]) if loader in versions else None
    else:
        for candidate in KNOWN_MOD_LOADERS:
            if candidate in versions:
                loader = candidate
                loader_version = str(versions[candidate])
                break

    index_rel = pack_data.get("index", {}).get("file", "index.toml")
    index_path = (pack_dir / index_rel).resolve()
    if not index_path.is_file():
        raise FileNotFoundError(f"Packwiz index file not found: {index_path}")

    pack_info = PackInfo(
        name=str(pack_data.get("name", pack_dir.name)),
        version=str(pack_data.get("version", "")),
        minecraft=minecraft,
        loader=loader,
        loader_version=loader_version,
        pack_dir=pack_dir,
        index_path=index_path,
    )

    index_data = tomllib.loads(index_path.read_text(encoding="utf-8"))
    items: list[PackItem] = []

    for entry in index_data.get("files", []):
        if not entry.get("metafile"):
            continue
        rel_path = entry["file"]
        meta_path = index_path.parent / rel_path
        if not meta_path.is_file():
            items.append(
                PackItem(
                    rel_path=rel_path,
                    category=_infer_category(rel_path),
                    name=pathlib.Path(rel_path).stem,
                    filename="",
                    side="both",
                    optional=False,
                    source="missing-file",
                )
            )
            continue

        meta = tomllib.loads(meta_path.read_text(encoding="utf-8"))
        update = meta.get("update", {})
        download = meta.get("download", {})
        option = meta.get("option", {})

        modrinth_raw = update.get("modrinth")
        modrinth_info = (
            cast("dict[str, Any]", modrinth_raw)
            if isinstance(modrinth_raw, dict)
            else None
        )
        if modrinth_info and modrinth_info.get("mod-id"):
            source = "modrinth"
            modrinth_id = str(modrinth_info["mod-id"])
            modrinth_version = (
                str(modrinth_info["version"]) if modrinth_info.get("version") else None
            )
        elif "curseforge" in update:
            source = "curseforge"
            modrinth_id = None
            modrinth_version = None
        elif update:
            source = ",".join(sorted(update.keys()))
            modrinth_id = None
            modrinth_version = None
        else:
            source = "custom"
            modrinth_id = None
            modrinth_version = None

        items.append(
            PackItem(
                rel_path=rel_path,
                category=_infer_category(rel_path),
                name=str(meta.get("name", meta_path.stem)),
                filename=str(meta.get("filename", "")),
                side=str(meta.get("side", "both")),
                optional=bool(option.get("optional", False)),
                source=source,
                modrinth_id=modrinth_id,
                modrinth_version=modrinth_version,
                download_hash=str(download["hash"]) if download.get("hash") else None,
                download_hash_format=str(download["hash-format"]).lower()
                if download.get("hash-format")
                else None,
            )
        )

    return pack_info, items


def _infer_category(rel_path: str) -> str:
    parts = pathlib.PurePosixPath(rel_path).parts
    if len(parts) > 1:
        return CATEGORY_LABELS.get(parts[0], parts[0])
    return "other"


def is_stable_game_version(gv: str, gv_types: dict[str, str]) -> bool:
    if gv in gv_types:
        return gv_types[gv] == "release"
    return not re.search(r"-(snapshot|pre|rc)|^[0-9]{2}w[0-9]{2}", gv, re.IGNORECASE)


def matches_target(
    gv: str,
    targets: list[str],
    *,
    prefix: bool,
    include_snapshots: bool,
    gv_types: dict[str, str],
) -> bool:
    for target in targets:
        if gv == target:
            return True
        if prefix:
            if gv.startswith(f"{target}."):
                if include_snapshots or is_stable_game_version(gv, gv_types):
                    return True
            elif include_snapshots and gv.startswith(f"{target}-"):
                return True
    return False


def _fallback_version_key(gv: str) -> tuple[int, tuple[int, ...], str]:
    # Sort unknown versions descending by numeric components when not in Modrinth's tag order.
    nums = tuple(int(part) for part in re.findall(r"\d+", gv))
    is_prerelease = 1 if re.search(r"-(snapshot|pre|rc)", gv, re.IGNORECASE) else 0
    return (is_prerelease, tuple(-n for n in nums), gv)


def pick_latest_game_version(
    game_versions: set[str],
    gv_rank: dict[str, int],
    gv_types: dict[str, str],
) -> str | None:
    if not game_versions:
        return None
    stable = [gv for gv in game_versions if is_stable_game_version(gv, gv_types)]
    pool = stable or list(game_versions)
    return min(pool, key=lambda gv: (gv_rank.get(gv, 10**9), _fallback_version_key(gv)))


def sort_game_versions(game_versions: set[str], gv_rank: dict[str, int]) -> list[str]:
    return sorted(
        game_versions,
        key=lambda gv: (gv_rank.get(gv, 10**9), _fallback_version_key(gv)),
    )


def determine_loaders(
    item: PackItem,
    pack_info: PackInfo,
    project: dict[str, Any] | None,
    current_version: dict[str, Any] | None,
    has_iris: bool,
) -> list[str] | None:
    project_type = (project or {}).get("project_type")

    if item.category == "mod" or project_type == "mod":
        if not pack_info.loader:
            return None
        if pack_info.loader == "quilt":
            return ["quilt", "fabric"]
        return [pack_info.loader]

    if item.category == "resourcepack" or project_type == "resourcepack":
        if project_type == "resourcepack":
            return None
        return ["minecraft"]

    if item.category == "shaderpack" or project_type == "shader":
        if has_iris:
            return ["iris"]
        if current_version and current_version.get("loaders"):
            return list(current_version["loaders"])
        return None

    if item.category == "datapack" or project_type == "datapack":
        return ["datapack"]

    if current_version and current_version.get("loaders"):
        return list(current_version["loaders"])
    return None


def check_item(
    item: PackItem,
    *,
    client: ModrinthClient,
    pack_info: PackInfo,
    project: dict[str, Any] | None,
    current_version: dict[str, Any] | None,
    has_iris: bool,
    targets: list[str],
    prefix: bool,
    include_snapshots: bool,
    allowed_channels: set[str],
    gv_rank: dict[str, int],
    gv_types: dict[str, str],
) -> CheckResult:
    if item.source == "missing-file":
        return CheckResult(
            item=item,
            status="ERROR",
            blocking=not item.optional,
            detail="Metafile referenced in index.toml is missing on disk",
        )

    if not item.modrinth_id:
        return CheckResult(
            item=item,
            status="UNCHECKED",
            blocking=not item.optional,
            detail=f"non-Modrinth source ({item.source}); verify manually",
        )

    title = (project or {}).get("title") or item.name
    slug = (project or {}).get("slug") or item.modrinth_id
    project_type = (project or {}).get("project_type") or item.category
    url_segment = (
        project_type
        if project_type in ("mod", "resourcepack", "shader", "datapack")
        else "project"
    )
    project_url = f"https://modrinth.com/{url_segment}/{slug}"

    cur_ver_num = (
        str(current_version["version_number"])
        if current_version and current_version.get("version_number")
        else None
    )

    loaders = determine_loaders(item, pack_info, project, current_version, has_iris)
    try:
        versions = client.get_project_versions(item.modrinth_id, loaders=loaders)
    except urllib.error.HTTPError as err:
        return CheckResult(
            item=item,
            status="ERROR",
            blocking=not item.optional,
            current_version_number=cur_ver_num,
            detail=f"Modrinth HTTP {err.code}",
            project_title=title,
            project_url=project_url,
        )
    except (urllib.error.URLError, TimeoutError) as err:
        return CheckResult(
            item=item,
            status="ERROR",
            blocking=not item.optional,
            current_version_number=cur_ver_num,
            detail=f"network error: {err}",
            project_title=title,
            project_url=project_url,
        )

    versions.sort(key=lambda v: v.get("date_published", ""), reverse=True)

    matching_versions = [
        ver
        for ver in versions
        if any(
            matches_target(
                gv,
                targets,
                prefix=prefix,
                include_snapshots=include_snapshots,
                gv_types=gv_types,
            )
            for gv in ver.get("game_versions", [])
        )
    ]

    if matching_versions:
        # Pick the highest-priority channel that satisfies the target (release > beta > alpha).
        best_channel = min(
            (v.get("version_type", "alpha") for v in matching_versions),
            key=lambda c: CHANNEL_PRIORITY.get(c, 9),
        )
        best_channel_versions = [
            v
            for v in matching_versions
            if v.get("version_type", "alpha") == best_channel
        ]
        best_version = max(
            best_channel_versions,
            key=lambda v: v.get("date_published", ""),
        )
        matched_gvs = sort_game_versions(
            {
                gv
                for v in best_channel_versions
                for gv in v.get("game_versions", [])
                if matches_target(
                    gv,
                    targets,
                    prefix=prefix,
                    include_snapshots=include_snapshots,
                    gv_types=gv_types,
                )
            },
            gv_rank,
        )
        best_ver_num = str(best_version.get("version_number") or best_version["id"])
        best_ver_id = best_version.get("id")
        version_url = (
            f"{project_url}/version/{urllib.parse.quote(str(best_ver_id), safe='')}"
            if best_ver_id
            else project_url
        )
        is_allowed = best_channel in allowed_channels
        current_compat = bool(
            is_allowed
            and item.modrinth_version
            and any(v.get("id") == item.modrinth_version for v in best_channel_versions)
        )

        detail = best_ver_num
        best_matched_gvs = {
            gv
            for gv in best_version.get("game_versions", [])
            if matches_target(
                gv,
                targets,
                prefix=prefix,
                include_snapshots=include_snapshots,
                gv_types=gv_types,
            )
        }
        latest_gv = pick_latest_game_version(best_matched_gvs, gv_rank, gv_types)

        return CheckResult(
            item=item,
            status="OK" if is_allowed else "NO",
            blocking=False if is_allowed else not item.optional,
            matched_game_versions=matched_gvs if is_allowed else [],
            best_channel=best_channel,
            current_compatible=current_compat,
            latest_game_version=latest_gv,
            current_version_number=cur_ver_num,
            matched_version_number=best_ver_num,
            detail=detail,
            project_title=title,
            project_url=version_url,
        )

    all_gvs = {gv for v in versions for gv in v.get("game_versions", [])}
    latest_gv = pick_latest_game_version(all_gvs, gv_rank, gv_types)
    if latest_gv:
        latest_candidates = [
            v for v in versions if latest_gv in v.get("game_versions", [])
        ]
        latest_best_channel = min(
            (v.get("version_type", "alpha") for v in latest_candidates),
            key=lambda c: CHANNEL_PRIORITY.get(c, 9),
        )
        latest_channel_candidates = [
            v
            for v in latest_candidates
            if v.get("version_type", "alpha") == latest_best_channel
        ]
        latest_version = max(
            latest_channel_candidates,
            key=lambda v: v.get("date_published", ""),
        )
        latest_ver_num = str(
            latest_version.get("version_number") or latest_version["id"]
        )
        latest_ver_id = latest_version.get("id")
        version_url = (
            f"{project_url}/version/{urllib.parse.quote(str(latest_ver_id), safe='')}"
            if latest_ver_id
            else project_url
        )
        detail = latest_ver_num
    else:
        latest_best_channel = None
        latest_ver_num = None
        version_url = project_url
        detail = "none"

    return CheckResult(
        item=item,
        status="NO",
        blocking=not item.optional,
        best_channel=latest_best_channel,
        latest_game_version=latest_gv,
        current_version_number=cur_ver_num,
        matched_version_number=latest_ver_num,
        detail=detail,
        project_title=title,
        project_url=version_url,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check whether a packwiz project (mods, resourcepacks, shaderpacks, datapacks) "
        "is upgradable to a destination Minecraft version."
    )
    parser.add_argument(
        "target",
        help="Destination Minecraft version to check (e.g. 26.3, 26.4, 26.4.1, 1.21.11).",
    )
    parser.add_argument(
        "--pack-dir",
        help="Path to the packwiz project directory containing pack.toml (default: script directory or CWD).",
    )
    parser.add_argument(
        "--acceptable",
        action="append",
        default=[],
        metavar="VERSION",
        help="Additional acceptable Minecraft version(s), comma-separated or repeated "
        "(mirrors packwiz acceptable-game-versions).",
    )
    parser.add_argument(
        "--prefix",
        action="store_true",
        help="Match any stable version in the target series (e.g. 26.4 matches 26.4, 26.4.1).",
    )
    parser.add_argument(
        "--include-snapshots",
        action="store_true",
        help="Include snapshots, pre-releases, and RCs when using --prefix.",
    )
    parser.add_argument(
        "--loader",
        help="Override mod loader detected from pack.toml (e.g. fabric, neoforge, forge, quilt).",
    )
    parser.add_argument(
        "--channel",
        choices=("release", "beta", "alpha"),
        default="release",
        help="Lowest acceptable Modrinth version channel (default: release; priority: release > beta > alpha).",
    )
    parser.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="Colorize incompatible (red), beta (yellow), and alpha (magenta) rows (default: auto).",
    )
    parser.add_argument(
        "--blocking-only",
        action="store_true",
        help="Only print items that block the upgrade (plus summary).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Maximum concurrent Modrinth API requests (default: 8).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output machine-readable JSON instead of a table.",
    )
    return parser


def format_report(
    pack_info: PackInfo,
    targets: list[str],
    results: list[CheckResult],
    *,
    prefix: bool,
    allowed_channels: set[str],
    blocking_only: bool,
    use_color: bool = False,
) -> str:
    lines: list[str] = []
    loader_str = (
        f"{pack_info.loader} {pack_info.loader_version}".strip()
        if pack_info.loader
        else "none"
    )
    target_desc = ", ".join(f"{t}*" if prefix else t for t in targets)
    ordered_channels = sorted(
        allowed_channels, key=lambda c: CHANNEL_PRIORITY.get(c, 9)
    )
    min_channel = ordered_channels[-1]
    flags_note = f" (channel: {min_channel})" if min_channel != "release" else ""
    lines.append(
        f"Pack: {pack_info.name}"
        + (f" {pack_info.version}" if pack_info.version else "")
        + f" | Current: MC {pack_info.minecraft} ({loader_str}) -> Target: MC {target_desc}{flags_note}"
    )
    lines.append("")

    ordered = sorted(
        results,
        key=lambda r: r.item.rel_path.lower(),
    )

    visible = [r for r in ordered if not blocking_only or r.status != "OK"]
    if visible:
        rows: list[
            tuple[CheckResult, tuple[str, str, str, str, str, str, str, str, str]]
        ] = []
        for r in visible:
            status_label = (
                f"{r.status} (opt)"
                if r.item.optional and r.status != "OK"
                else r.status
            )
            name = r.project_title or r.item.name
            current = r.current_version_number or r.item.modrinth_version or "-"
            mc_ver = r.latest_game_version or "-"
            channel = r.best_channel or "-"
            url = r.project_url or "-"
            rows.append(
                (
                    r,
                    (
                        status_label,
                        r.item.category,
                        r.item.side,
                        name,
                        current,
                        r.detail,
                        mc_ver,
                        channel,
                        url,
                    ),
                )
            )

        headers = (
            "STATUS",
            "TYPE",
            "SIDE",
            "NAME",
            "CURRENT",
            "LATEST",
            "MC",
            "CHANNEL",
            "URL",
        )
        widths = [
            max(len(headers[i]), *(len(row[i]) for _, row in rows))
            for i in range(len(headers))
        ]
        # Avoid padding the last column.
        fmt = (
            f"{{:<{widths[0]}}} | {{:<{widths[1]}}} | {{:<{widths[2]}}} | "
            f"{{:<{widths[3]}}} | {{:<{widths[4]}}} | {{:<{widths[5]}}} | "
            f"{{:<{widths[6]}}} | {{:<{widths[7]}}} | {{}}"
        )
        lines.append(fmt.format(*headers))
        lines.append(
            "-+-".join("-" * w for w in widths[:8]) + "-+-" + "-" * min(widths[8], 40)
        )
        for result, row in rows:
            line = fmt.format(*row)
            if use_color:
                if result.status != "OK":
                    line = f"{ANSI_LIGHT_RED}{line}{ANSI_RESET}"
                elif result.best_channel == "beta":
                    line = f"{ANSI_LIGHT_YELLOW}{line}{ANSI_RESET}"
                elif result.best_channel == "alpha":
                    line = f"{ANSI_LIGHT_MAGENTA}{line}{ANSI_RESET}"
            lines.append(line)
        lines.append("")

    # Category summary
    by_category: dict[str, list[CheckResult]] = {}
    for r in results:
        by_category.setdefault(r.item.category, []).append(r)

    summary_parts: list[str] = []
    for cat in sorted(by_category, key=lambda c: (CATEGORY_SORT.get(c, 99), c)):
        cat_results = by_category[cat]
        ok_count = sum(1 for r in cat_results if r.status == "OK")
        summary_parts.append(f"{cat}s: {ok_count}/{len(cat_results)}")

    blocking_items = [r for r in results if r.blocking]
    optional_failures = [r for r in results if not r.blocking and r.status != "OK"]
    total = len(results)
    ok_total = sum(1 for r in results if r.status == "OK")

    lines.append(
        "Summary: "
        + ", ".join(summary_parts)
        + f" (total: {ok_total}/{total} compatible)"
    )
    if optional_failures:
        lines.append(f"Non-blocking optional items not ready: {len(optional_failures)}")

    if not blocking_items:
        lines.append(f"Verdict: UPGRADABLE to {target_desc}")
    else:
        no_count = sum(1 for r in blocking_items if r.status == "NO")
        unchecked_count = sum(1 for r in blocking_items if r.status == "UNCHECKED")
        err_count = sum(1 for r in blocking_items if r.status == "ERROR")
        reasons: list[str] = []
        if no_count:
            reasons.append(f"{no_count} incompatible")
        if unchecked_count:
            reasons.append(f"{unchecked_count} unchecked")
        if err_count:
            reasons.append(f"{err_count} errors")
        lines.append(f"Verdict: NOT UPGRADABLE to {target_desc} ({', '.join(reasons)})")

    return "\n".join(lines)


def run(argv: list[str] | None = None, client: ModrinthClient | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    targets = [args.target.strip()]
    for raw in args.acceptable:
        for raw_part in raw.split(","):
            part = raw_part.strip()
            if part and part not in targets:
                targets.append(part)

    try:
        pack_dir = resolve_pack_dir(args.pack_dir)
        pack_info, items = load_pack(pack_dir, loader_override=args.loader)
    except (FileNotFoundError, tomllib.TOMLDecodeError, KeyError) as err:
        print(f"Error loading packwiz project: {err}", file=sys.stderr)
        return 2

    if not items:
        print(f"No packwiz metafiles found in {pack_info.index_path}", file=sys.stderr)
        return 2

    api = client or ModrinthClient()

    gv_rank: dict[str, int] = {}
    gv_types: dict[str, str] = {}
    try:
        tags = api.get_game_versions()
        for idx, entry in enumerate(tags):
            ver_name = entry.get("version")
            if ver_name:
                gv_rank[ver_name] = idx
                gv_types[ver_name] = entry.get("version_type", "release")
    except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError) as err:
        print(
            f"Warning: failed to fetch Modrinth game version list ({err}); using fallback ordering.",
            file=sys.stderr,
        )

    if gv_rank:
        matched_known = any(
            matches_target(
                gv,
                targets,
                prefix=args.prefix,
                include_snapshots=args.include_snapshots,
                gv_types=gv_types,
            )
            for gv in gv_rank
        )
        if not matched_known:
            print(
                f"Warning: target version {', '.join(targets)} was not found in Modrinth's known game versions.",
                file=sys.stderr,
            )

    # Try resolving non-Modrinth items by file hash on Modrinth (sha512 / sha1).
    for alg in ("sha512", "sha1"):
        candidates = [
            item
            for item in items
            if not item.modrinth_id
            and item.source != "missing-file"
            and item.download_hash
            and item.download_hash_format == alg
        ]
        if not candidates:
            continue
        try:
            found = api.lookup_hashes(
                [c.download_hash for c in candidates if c.download_hash], alg
            )
        except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError):
            continue
        for item in candidates:
            ver = found.get(item.download_hash or "")
            if ver and ver.get("project_id"):
                item.modrinth_id = ver["project_id"]
                item.modrinth_version = ver.get("id")
                item.source = f"{item.source}->modrinth"

    modrinth_ids = [item.modrinth_id for item in items if item.modrinth_id]
    version_ids = [item.modrinth_version for item in items if item.modrinth_version]

    projects: dict[str, dict[str, Any]] = {}
    current_versions: dict[str, dict[str, Any]] = {}
    if modrinth_ids:
        try:
            projects = api.get_projects(modrinth_ids)
        except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError) as err:
            print(f"Error querying Modrinth projects: {err}", file=sys.stderr)
            return 2
    if version_ids:
        try:
            current_versions = api.get_versions(version_ids)
        except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError):
            # Non-fatal: current version metadata is helpful but not required.
            current_versions = {}

    has_iris = any(
        item.category == "mod"
        and (
            item.modrinth_id == IRIS_MODRINTH_ID
            or (projects.get(item.modrinth_id or "", {}).get("slug") == "iris")
            or pathlib.Path(item.rel_path).stem.startswith("iris")
        )
        for item in items
    )

    max_priority = CHANNEL_PRIORITY[args.channel]
    allowed_channels = {
        ch for ch, prio in CHANNEL_PRIORITY.items() if prio <= max_priority
    }

    use_color = args.color == "always" or (
        args.color == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    )

    max_workers = max(1, min(args.workers, len(items)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                check_item,
                item,
                client=api,
                pack_info=pack_info,
                project=projects.get(item.modrinth_id or ""),
                current_version=current_versions.get(item.modrinth_version or ""),
                has_iris=has_iris,
                targets=targets,
                prefix=args.prefix,
                include_snapshots=args.include_snapshots,
                allowed_channels=allowed_channels,
                gv_rank=gv_rank,
                gv_types=gv_types,
            ): item
            for item in items
        }
        results = [
            future.result() for future in concurrent.futures.as_completed(future_map)
        ]

    upgradable = not any(r.blocking for r in results)

    if args.json_output:
        ordered_channels = sorted(
            allowed_channels, key=lambda c: CHANNEL_PRIORITY.get(c, 9)
        )
        payload = {
            "pack": {
                "name": pack_info.name,
                "version": pack_info.version,
                "current_minecraft": pack_info.minecraft,
                "loader": pack_info.loader,
                "loader_version": pack_info.loader_version,
            },
            "targets": targets,
            "prefix": args.prefix,
            "channel": args.channel,
            "allowed_channels": ordered_channels,
            "upgradable": upgradable,
            "summary": {
                "total": len(results),
                "compatible": sum(1 for r in results if r.status == "OK"),
                "blocking": sum(1 for r in results if r.blocking),
            },
            "items": [
                {
                    "file": r.item.rel_path,
                    "name": r.project_title or r.item.name,
                    "type": r.item.category,
                    "side": r.item.side,
                    "optional": r.item.optional,
                    "source": r.item.source,
                    "modrinth_id": r.item.modrinth_id,
                    "status": r.status,
                    "blocking": r.blocking,
                    "matched_game_versions": r.matched_game_versions,
                    "best_channel": r.best_channel,
                    "current_version": r.current_version_number,
                    "current_compatible": r.current_compatible,
                    "latest_game_version": r.latest_game_version,
                    "matched_version_number": r.matched_version_number,
                    "detail": r.detail,
                    "url": r.project_url,
                }
                for r in sorted(
                    results,
                    key=lambda x: x.item.rel_path.lower(),
                )
            ],
        }
        print(json.dumps(payload, indent=2))
    else:
        print(
            format_report(
                pack_info,
                targets,
                results,
                prefix=args.prefix,
                allowed_channels=allowed_channels,
                blocking_only=args.blocking_only,
                use_color=use_color,
            )
        )

    return 0 if upgradable else 1


if __name__ == "__main__":
    raise SystemExit(run())
