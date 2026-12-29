#!/usr/bin/env python3
"""Check and optionally install missing Modrinth dependencies for a packwiz project."""

from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, cast

MODRINTH_API = "https://api.modrinth.com/v2"
USER_AGENT = "mc-cozy-vanilla-pack/check-deps/1.0"
KNOWN_MOD_LOADERS = ("fabric", "neoforge", "forge", "quilt", "liteloader")
DEFAULT_MAX_PASSES = 5


@dataclasses.dataclass(frozen=True)
class PackInfo:
    name: str
    version: str
    minecraft: str
    loader: str | None
    pack_dir: pathlib.Path
    index_path: pathlib.Path


@dataclasses.dataclass(frozen=True)
class PackItem:
    rel_path: str
    name: str
    source: str
    side: str = "both"
    modrinth_id: str | None = None
    modrinth_version: str | None = None


@dataclasses.dataclass
class MissingDep:
    project_id: str
    title: str
    slug: str
    project_type: str
    url: str
    dependency_type: str  # "required" or "optional"
    side: str = "both"
    version_ids: set[str] = dataclasses.field(default_factory=set[str])
    required_by: set[str] = dataclasses.field(default_factory=set[str])


class ModrinthClient:
    def __init__(self, timeout: float = 20.0, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = retries

    def request(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        url = f"{MODRINTH_API}{path}"
        if params:
            encoded_params: dict[str, str] = {}
            for key, value in params.items():
                if value is None:
                    continue
                if isinstance(value, (list, dict)):
                    encoded_params[key] = json.dumps(value, separators=(",", ":"))
                else:
                    encoded_params[key] = str(value)
            if encoded_params:
                url = f"{url}?{urllib.parse.urlencode(encoded_params)}"

        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        last_err: Exception | None = None
        for attempt in range(self.retries):
            req = urllib.request.Request(url, headers=headers)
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

    def get_versions(self, version_ids: list[str]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        unique_ids = sorted(set(version_ids))
        for i in range(0, len(unique_ids), 100):
            chunk = unique_ids[i : i + 100]
            for ver in self.request("/versions", params={"ids": chunk}):
                result[str(ver["id"])] = cast("dict[str, Any]", ver)
        return result

    def get_projects(self, project_ids: list[str]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        unique_ids = sorted(set(project_ids))
        for i in range(0, len(unique_ids), 100):
            chunk = unique_ids[i : i + 100]
            for proj in self.request("/projects", params={"ids": chunk}):
                result[str(proj["id"])] = cast("dict[str, Any]", proj)
        return result


def resolve_pack_dir(explicit_dir: str | None) -> pathlib.Path:
    if explicit_dir:
        pack_dir = pathlib.Path(explicit_dir).expanduser().resolve()
        if not (pack_dir / "pack.toml").is_file():
            raise FileNotFoundError(f"pack.toml not found in {pack_dir}")
        return pack_dir

    script_dir = pathlib.Path(__file__).resolve().parent
    cwd = pathlib.Path.cwd()
    for candidate in (script_dir.parent / "pack", script_dir, cwd, cwd / "pack"):
        if (candidate / "pack.toml").is_file():
            return candidate

    raise FileNotFoundError(
        "Could not find pack.toml in pack/, next to check-deps.py, or in current directory"
    )


def load_pack(pack_dir: pathlib.Path) -> tuple[PackInfo, list[PackItem]]:
    pack_data = tomllib.loads((pack_dir / "pack.toml").read_text(encoding="utf-8"))
    versions = pack_data.get("versions", {})
    minecraft = str(versions.get("minecraft", "?"))

    loader: str | None = None
    for candidate in KNOWN_MOD_LOADERS:
        if candidate in versions:
            loader = candidate
            break

    index_rel = str(pack_data.get("index", {}).get("file", "index.toml"))
    index_path = (pack_dir / index_rel).resolve()
    if not index_path.is_file():
        raise FileNotFoundError(f"Packwiz index file not found: {index_path}")

    pack_info = PackInfo(
        name=str(pack_data.get("name", pack_dir.name)),
        version=str(pack_data.get("version", "")),
        minecraft=minecraft,
        loader=loader,
        pack_dir=pack_dir,
        index_path=index_path,
    )

    index_data = tomllib.loads(index_path.read_text(encoding="utf-8"))
    items: list[PackItem] = []

    for entry in index_data.get("files", []):
        if not entry.get("metafile"):
            continue
        rel_path = str(entry["file"])
        meta_path = index_path.parent / rel_path
        if not meta_path.is_file():
            continue

        meta = tomllib.loads(meta_path.read_text(encoding="utf-8"))
        update = meta.get("update", {})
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
        else:
            source = ",".join(sorted(update.keys())) if update else "custom"
            modrinth_id = None
            modrinth_version = None

        items.append(
            PackItem(
                rel_path=rel_path,
                name=str(meta.get("name", meta_path.stem)),
                source=source,
                side=str(meta.get("side", "both")),
                modrinth_id=modrinth_id,
                modrinth_version=modrinth_version,
            )
        )

    return pack_info, items


def effective_side(sides: set[str]) -> str:
    if sides == {"client"}:
        return "client"
    if sides == {"server"}:
        return "server"
    return "both"


def find_missing_dependencies(
    items: list[PackItem],
    client: ModrinthClient,
    *,
    include_optional: bool,
    loader: str | None = None,
) -> tuple[list[MissingDep], list[PackItem]]:
    installed_project_ids = {item.modrinth_id for item in items if item.modrinth_id}
    version_items = [item for item in items if item.modrinth_version]
    skipped_items = [item for item in items if item.source != "modrinth"]

    versions = client.get_versions(
        [item.modrinth_version for item in version_items if item.modrinth_version]
    )

    allowed_dep_types = {"required", "optional"} if include_optional else {"required"}

    # First pass: collect raw dependencies and any version_ids missing a project_id.
    raw_deps: list[tuple[PackItem, str, str | None, str | None]] = []
    unresolved_vids: list[str] = []
    for item in version_items:
        ver = versions.get(item.modrinth_version or "")
        if not ver:
            continue
        for dep_raw in ver.get("dependencies", []):
            dep = cast("dict[str, Any]", dep_raw)
            dep_type = str(dep.get("dependency_type", ""))
            if dep_type not in allowed_dep_types:
                continue
            pid = str(dep["project_id"]) if dep.get("project_id") else None
            vid = str(dep["version_id"]) if dep.get("version_id") else None
            if not pid and vid:
                unresolved_vids.append(vid)
            if pid or vid:
                raw_deps.append((item, dep_type, pid, vid))

    resolved_versions = client.get_versions(unresolved_vids) if unresolved_vids else {}

    # Aggregate missing dependencies by project_id.
    grouped: dict[str, tuple[str, set[str], set[str], set[str]]] = {}
    for item, dep_type, raw_pid, vid in raw_deps:
        pid = raw_pid
        if not pid and vid and vid in resolved_versions:
            resolved_pid = resolved_versions[vid].get("project_id")
            pid = str(resolved_pid) if resolved_pid else None
        if not pid or pid in installed_project_ids:
            continue

        if pid not in grouped:
            grouped[pid] = (dep_type, set(), set(), set())
        else:
            existing_type, vids, reqs, sides = grouped[pid]
            if dep_type == "required" and existing_type != "required":
                grouped[pid] = ("required", vids, reqs, sides)

        if vid:
            grouped[pid][1].add(vid)
        grouped[pid][2].add(item.name)
        grouped[pid][3].add(item.side)

    if not grouped:
        return [], skipped_items

    allowed_loaders: set[str] | None = None
    if loader:
        allowed_loaders = {"quilt", "fabric"} if loader == "quilt" else {loader}

    projects = client.get_projects(list(grouped.keys()))
    missing: list[MissingDep] = []
    for pid, (dep_type, vids, reqs, sides) in grouped.items():
        proj = projects.get(pid, {})
        title = str(proj.get("title") or pid)
        slug = str(proj.get("slug") or pid)
        project_type = str(proj.get("project_type") or "mod")
        if project_type == "mod" and allowed_loaders is not None:
            proj_loaders = {
                str(ld).lower() for ld in cast("list[Any]", proj.get("loaders", []))
            }
            if proj_loaders and not (proj_loaders & allowed_loaders):
                continue
        url_segment = (
            project_type
            if project_type in ("mod", "resourcepack", "shader", "datapack")
            else "project"
        )
        missing.append(
            MissingDep(
                project_id=pid,
                title=title,
                slug=slug,
                project_type=project_type,
                url=f"https://modrinth.com/{url_segment}/{slug}",
                dependency_type=dep_type,
                side=effective_side(sides),
                version_ids=vids,
                required_by=reqs,
            )
        )

    missing.sort(
        key=lambda d: (0 if d.dependency_type == "required" else 1, d.title.lower())
    )
    return missing, skipped_items


def install_dependency(
    pack_dir: pathlib.Path, dep: MissingDep
) -> subprocess.CompletedProcess[str]:
    cmd = ["packwiz", "modrinth", "add", "--project-id", dep.project_id]
    if len(dep.version_ids) == 1:
        cmd.extend(["--version-id", next(iter(dep.version_ids))])
    cmd.append("-y")
    return subprocess.run(
        cmd,
        cwd=pack_dir,
        capture_output=True,
        text=True,
        check=False,
    )


def set_metafile_side(
    pack_dir: pathlib.Path, project_id: str, desired_side: str
) -> bool:
    if desired_side not in ("client", "server"):
        return False
    _, items = load_pack(pack_dir)
    for item in items:
        if item.modrinth_id != project_id:
            continue
        if item.side == desired_side:
            return False
        meta_path = pack_dir / item.rel_path
        text = meta_path.read_text(encoding="utf-8")
        new_text, count = re.subn(
            r'^side\s*=\s*"[^"]*"',
            f'side = "{desired_side}"',
            text,
            count=1,
            flags=re.MULTILINE,
        )
        if count == 0:
            return False
        meta_path.write_text(new_text, encoding="utf-8")
        return True
    return False


def refresh_pack(pack_dir: pathlib.Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["packwiz", "refresh"],
        cwd=pack_dir,
        capture_output=True,
        text=True,
        check=False,
    )


def format_report(
    pack_info: PackInfo,
    missing: list[MissingDep],
    skipped: list[PackItem],
) -> str:
    lines: list[str] = [
        f"Pack: {pack_info.name}"
        + (f" {pack_info.version}" if pack_info.version else "")
        + f" | MC {pack_info.minecraft} ({pack_info.loader or 'none'})",
        "",
    ]

    if missing:
        rows = [
            (
                dep.dependency_type,
                dep.project_type,
                dep.side,
                dep.title,
                ", ".join(sorted(dep.required_by)),
                dep.url,
            )
            for dep in missing
        ]
        headers = ("DEP TYPE", "CATEGORY", "SIDE", "MISSING", "REQUIRED BY", "URL")
        widths = [
            max(len(headers[i]), *(len(row[i]) for row in rows))
            for i in range(len(headers))
        ]
        fmt = (
            f"{{:<{widths[0]}}} | {{:<{widths[1]}}} | {{:<{widths[2]}}} | "
            f"{{:<{widths[3]}}} | {{:<{widths[4]}}} | {{}}"
        )
        lines.append(fmt.format(*headers))
        lines.append(
            "-+-".join("-" * w for w in widths[:5]) + "-+-" + "-" * min(widths[5], 40)
        )
        lines.extend(fmt.format(*row) for row in rows)
        lines.append("")
        lines.append(f"Missing dependencies: {len(missing)}")
    else:
        lines.append("All checked Modrinth dependencies are satisfied.")

    if skipped:
        lines.append(f"Skipped non-Modrinth items: {len(skipped)}")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check and optionally install missing Modrinth dependencies for a packwiz project."
    )
    parser.add_argument(
        "--pack-dir",
        help="Path to the packwiz project directory containing pack.toml (default: pack/ or CWD).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Install missing dependencies with 'packwiz modrinth add' (loops for transitive deps).",
    )
    parser.add_argument(
        "--include-optional",
        action="store_true",
        help="Also report (and install with --apply) optional dependencies.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output machine-readable JSON.",
    )
    return parser


def run(argv: list[str] | None = None, client: ModrinthClient | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        pack_dir = resolve_pack_dir(args.pack_dir)
        pack_info, items = load_pack(pack_dir)
    except (FileNotFoundError, tomllib.TOMLDecodeError, KeyError) as err:
        print(f"Error loading packwiz project: {err}", file=sys.stderr)
        return 2

    api = client or ModrinthClient()

    if not args.apply:
        try:
            missing, skipped = find_missing_dependencies(
                items,
                api,
                include_optional=args.include_optional,
                loader=pack_info.loader,
            )
        except (urllib.error.URLError, TimeoutError, urllib.error.HTTPError) as err:
            print(f"Error querying Modrinth: {err}", file=sys.stderr)
            return 2

        if args.json_output:
            payload = {
                "pack": {
                    "name": pack_info.name,
                    "version": pack_info.version,
                    "minecraft": pack_info.minecraft,
                    "loader": pack_info.loader,
                },
                "include_optional": args.include_optional,
                "missing": [
                    {
                        "project_id": dep.project_id,
                        "title": dep.title,
                        "slug": dep.slug,
                        "type": dep.project_type,
                        "dependency_type": dep.dependency_type,
                        "side": dep.side,
                        "version_ids": sorted(dep.version_ids),
                        "required_by": sorted(dep.required_by),
                        "url": dep.url,
                    }
                    for dep in missing
                ],
                "skipped_non_modrinth": len(skipped),
            }
            print(json.dumps(payload, indent=2))
        else:
            print(format_report(pack_info, missing, skipped))

        has_missing_required = any(d.dependency_type == "required" for d in missing)
        return 1 if has_missing_required else 0

    installed_any: list[str] = []
    failed: list[tuple[MissingDep, str]] = []
    attempted_pids: set[str] = set()
    sides_updated = False

    for pass_num in range(1, DEFAULT_MAX_PASSES + 1):
        try:
            pack_info, items = load_pack(pack_dir)
            missing, skipped = find_missing_dependencies(
                items,
                api,
                include_optional=args.include_optional,
                loader=pack_info.loader,
            )
        except (
            FileNotFoundError,
            tomllib.TOMLDecodeError,
            KeyError,
            urllib.error.URLError,
            TimeoutError,
            urllib.error.HTTPError,
        ) as err:
            print(f"Error during pass {pass_num}: {err}", file=sys.stderr)
            return 2

        pending = [dep for dep in missing if dep.project_id not in attempted_pids]
        if not pending:
            if pass_num == 1:
                print(format_report(pack_info, [], skipped))
            break

        print(f"Pass {pass_num}: installing {len(pending)} missing dependencies...")
        for dep in pending:
            attempted_pids.add(dep.project_id)
            req_by = ", ".join(sorted(dep.required_by))
            print(
                f"  + {dep.title} ({dep.dependency_type}, side: {dep.side}, needed by: {req_by})"
            )
            proc = install_dependency(pack_dir, dep)
            if proc.returncode == 0:
                installed_any.append(dep.title)
                if set_metafile_side(pack_dir, dep.project_id, dep.side):
                    sides_updated = True
                    print(f"    -> set side = {dep.side!r}")
            else:
                reason = (proc.stderr or proc.stdout).strip().splitlines()
                msg = reason[-1] if reason else f"exit code {proc.returncode}"
                failed.append((dep, msg))
                print(f"    FAILED: {msg}", file=sys.stderr)

    if sides_updated:
        refresh_proc = refresh_pack(pack_dir)
        if refresh_proc.returncode != 0:
            print(
                "Warning: 'packwiz refresh' failed after updating side fields.",
                file=sys.stderr,
            )
            return 1

    print()
    print(f"Installed: {len(installed_any)}")
    if failed:
        print(f"Failed: {len(failed)}")
        for dep, msg in failed:
            print(f"  - {dep.title} ({dep.url}): {msg}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
