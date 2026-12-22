#!/usr/bin/env python3
"""Sync AvailabilityVersions availability.dsl from macOS dyld binaries.

Workflow:
  1. discover    - Match upstream apple-oss-distributions/AvailabilityVersions tags
                   to their latest corresponding macOS release via distribution-macOS,
                   resolve the macOS IPSW URL, and emit pending update targets.
  2. extract     - Use `ipsw extract --remote --files --ranged` to download only
                   /usr/lib/dyld (and SystemVersion.plist) without fetching the full IPSW.
  3. update-dsl  - Parse dyld3::sVersionMap from /usr/lib/dyld (Fat or Thin Mach-O,
                   auto-detecting VersionSetEntry stride), append missing sets to
                   availability.dsl, and verify every template + VersionMap.h round-trip.
"""

from __future__ import annotations

import argparse
import base64
import glob
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

UPSTREAM_AV_REPO = "apple-oss-distributions/AvailabilityVersions"
UPSTREAM_DIST_REPO = "apple-oss-distributions/distribution-macOS"
IPSW_ME_DEVICE = "VirtualMac2,1"
IPSW_ME_URL = f"https://api.ipsw.me/v4/device/{IPSW_ME_DEVICE}?type=ipsw"

# Field layout order in dyld3::VersionSetEntry (first 8 uint32_t fields).
# Newer macOS builds may append additional fields (e.g., stride=10 / 40 bytes);
# the parser detects the struct stride dynamically from the first two known rows.
VERSION_SET_FIELDS = (
    "set",
    "macos",
    "ios",
    "watchos",
    "tvos",
    "bridgeos",
    "driverkit",
    "visionos",
)

# Canonical platform line order used in availability.dsl.
DSL_PLATFORM_ORDER = (
    ("macos", 1),
    ("ios", 2),
    ("tvos", 4),
    ("watchos", 3),
    ("bridgeos", 5),
    ("driverkit", 6),
    ("visionos", 7),
)

# Historical anchor rows in sVersionMap:
#   [0] fall_2011: set=2011.9.1 (0x07db0901), macos=10.7.0 (0x000a0700), ios=5.0.0 (0x00050000)
#   [1] fall_2012: set=2012.9.1 (0x07dc0901), macos=10.8.0 (0x000a0800), ios=6.0.0 (0x00060000)
SIG_FALL_2011 = struct.pack("<III", 0x07DB0901, 0x000A0700, 0x00050000)
SIG_FALL_2012 = struct.pack("<III", 0x07DC0901, 0x000A0800, 0x00060000)

# fall_2025 (2025.0.0) introduced the 26.0 marketing version alias while keeping
# 16.0/19.0/12.0/3.0 in dyld3::sVersionMap.
FALL_2025_SET_HEX = 0x07E90000
FALL_2025_ALIAS_PLATFORMS = {"macos", "ios", "tvos", "watchos", "visionos"}

USER_AGENT = "OpenSwiftUIProject-AvailabilityVersions-Sync/1.0"


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version_str))


def decode_packed_version(val: int) -> tuple[int, int, int]:
    return ((val >> 16) & 0xFFFF, (val >> 8) & 0xFF, val & 0xFF)


def format_dsl_version(val: int) -> str:
    major, minor, rev = decode_packed_version(val)
    if rev != 0:
        return f"{major}.{minor}.{rev}"
    return f"{major}.{minor}"


def format_version3(val: int) -> str:
    major, minor, rev = decode_packed_version(val)
    return f"{major}.{minor}.{rev}"


# Historical 2023 SU set names that use 2023.15.1..2023.17.1 instead of the 2024+ YYYY.N.0 scheme.
KNOWN_SET_NAMES = {
    0x07E70F01: "2023_SU_E",
    0x07E71001: "2023_SU_F",
    0x07E71101: "2023_SU_G",
}


def format_set_name(set_val: int) -> str:
    if set_val in KNOWN_SET_NAMES:
        return KNOWN_SET_NAMES[set_val]
    year, minor, rev = decode_packed_version(set_val)
    if minor == 0 and rev == 0:
        return f"fall_{year}"
    if 1 <= minor <= 25:
        letter = chr(ord("A") + minor)
        return f"{year}_SU_{letter}" if rev == 0 else f"{year}_SU_{letter}_{rev}"
    return f"{year}_{minor}_{rev}"


def http_get_json(url: str, github_token: str | None = None) -> Any:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if github_token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {github_token}"
        headers["Accept"] = "application/vnd.github+json"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def git_ls_remote_tags(repo_url: str, pattern: str | None = None) -> list[str]:
    cmd = ["git", "ls-remote", "--tags", repo_url]
    if pattern:
        cmd.append(pattern)
    out = subprocess.check_output(cmd, text=True)
    tags: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        ref = parts[1]
        if ref.endswith("^{}"):
            continue
        if ref.startswith("refs/tags/"):
            tags.append(ref[len("refs/tags/"):])
    return tags


def git_ls_remote_heads(repo_url: str, pattern: str | None = None) -> set[str]:
    cmd = ["git", "ls-remote", "--heads", repo_url]
    if pattern:
        cmd.append(pattern)
    out = subprocess.check_output(cmd, text=True)
    heads: set[str] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        ref = parts[1]
        if ref.startswith("refs/heads/"):
            heads.add(ref[len("refs/heads/"):])
    return heads


def fetch_distribution_release_json(tag: str, github_token: str | None) -> dict[str, Any]:
    api_url = (
        f"https://api.github.com/repos/{UPSTREAM_DIST_REPO}"
        f"/contents/release.json?ref={tag}"
    )
    try:
        payload = http_get_json(api_url, github_token=github_token)
        content = base64.b64decode(payload["content"]).decode("utf-8")
        return json.loads(content)
    except urllib.error.URLError:
        raw_url = (
            f"https://raw.githubusercontent.com/{UPSTREAM_DIST_REPO}/{tag}/release.json"
        )
        return http_get_json(raw_url)


def is_modern_macos_dist_tag(tag: str) -> bool:
    """Filter distribution-macOS tags to macOS 15.0+ (avoids fetching legacy 10.x-14.x)."""
    m = re.fullmatch(r"macos-(\d+)", tag)
    if not m:
        return False
    digits = m.group(1)
    # Historical macOS 10.x..14.x tags look like macos-10156, macos-1101, macos-120, macos-130, macos-145.
    if digits.startswith(("10", "11", "12", "13", "14")):
        return False
    return len(digits) >= 3


def normalize_release_version(release_str: str) -> str:
    m = re.search(r"(\d+(?:\.\d+)+)", release_str)
    if not m:
        raise ValueError(f"Unable to parse macOS version from release string: {release_str!r}")
    return m.group(1)


def fetch_ipsw_catalog(use_appledb_fallback: bool = True) -> list[dict[str, Any]]:
    """Return macOS IPSW entries: [{version, build, url, release_date}, ...]."""
    entries: list[dict[str, Any]] = []
    try:
        data = http_get_json(IPSW_ME_URL)
        for fw in data.get("firmwares", []):
            url = fw.get("url")
            ver = fw.get("version")
            build = fw.get("buildid")
            if url and ver and build:
                entries.append(
                    {
                        "version": str(ver),
                        "build": str(build),
                        "url": str(url),
                        "release_date": str(fw.get("releasedate") or ""),
                        "source": "ipsw.me",
                    }
                )
    except Exception as exc:  # noqa: BLE001
        print(f"warning: failed to query ipsw.me: {exc}", file=sys.stderr)

    if entries or not use_appledb_fallback:
        return entries

    # Fallback: query AppleDB via ipsw CLI if available.
    ipsw_bin = shutil.which("ipsw")
    if not ipsw_bin:
        return entries
    try:
        raw = subprocess.check_output(
            [ipsw_bin, "download", "appledb", "--os", "macOS", "--release", "--json"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        data = json.loads(raw)
        for rel in data.get("releases", []):
            ver = rel.get("version")
            build = rel.get("build")
            urls = [
                a.get("active_url")
                for a in rel.get("artifacts", [])
                if a.get("source_type") == "ipsw" and a.get("active_url")
            ]
            if ver and build and urls:
                entries.append(
                    {
                        "version": str(ver),
                        "build": str(build),
                        "url": str(urls[0]),
                        "release_date": str(rel.get("release_date") or ""),
                        "source": "appledb",
                    }
                )
    except Exception as exc:  # noqa: BLE001
        print(f"warning: failed to query AppleDB via ipsw: {exc}", file=sys.stderr)
    return entries


def resolve_ipsw_for_macos_version(
    macos_version: str,
    catalog: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Find the best matching IPSW for a target macOS version (exact or latest patch X.Y.*)."""
    target_parts = parse_version_tuple(macos_version)
    exact_matches: list[dict[str, Any]] = []
    train_matches: list[dict[str, Any]] = []

    for item in catalog:
        ver_parts = parse_version_tuple(item["version"])
        if ver_parts == target_parts:
            exact_matches.append(item)
        elif len(target_parts) == 2 and len(ver_parts) >= 2 and ver_parts[:2] == target_parts:
            train_matches.append(item)

    def sort_key(item: dict[str, Any]) -> tuple[tuple[int, ...], str, str]:
        return (
            parse_version_tuple(item["version"]),
            item.get("release_date", ""),
            item.get("build", ""),
        )

    # Prefer latest patch release on the same X.Y train (e.g., 26.5.2 for 26.5),
    # or exact match if a 3-part version (e.g., 26.5.1) was explicitly requested.
    if len(target_parts) >= 3 and exact_matches:
        return max(exact_matches, key=sort_key)
    candidates = train_matches or exact_matches
    if not candidates:
        return None
    return max(candidates, key=sort_key)


def get_remote_branch_latest_macos(repo_dir: Path, remote: str, branch: str) -> tuple[int, int] | None:
    """Return the latest (major, minor) macOS version in availability.dsl on remote/branch."""
    try:
        dsl = subprocess.check_output(
            ["git", "-C", str(repo_dir), "show", f"{remote}/{branch}:availability.dsl"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except subprocess.CalledProcessError:
        # Ensure the remote tracking ref is fetched locally before retrying.
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_dir),
                "fetch",
                "--no-tags",
                remote,
                f"refs/heads/{branch}:refs/remotes/{remote}/{branch}",
            ],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            check=False,
        )
        try:
            dsl = subprocess.check_output(
                ["git", "-C", str(repo_dir), "show", f"{remote}/{branch}:availability.dsl"],
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except subprocess.CalledProcessError:
            return None

    latest: tuple[int, int] | None = None
    for line in dsl.splitlines():
        stripped = line.split("#", 1)[0].strip()
        parts = stripped.split()
        if len(parts) >= 3 and parts[0] == "version" and parts[1] == "macos":
            vt = parse_version_tuple(parts[2])
            if len(vt) >= 2:
                # Treat 16.0 as 26.0 so macOS 26.0 (fall_2025) compares cleanly against 26.x.
                cand = (26, 0) if (vt[0], vt[1]) == (16, 0) else (vt[0], vt[1])
                if latest is None or cand > latest:
                    latest = cand
            for opt in parts[3:]:
                if opt.startswith("alias_version="):
                    av = parse_version_tuple(opt.split("=", 1)[1])
                    if len(av) >= 2 and (latest is None or (av[0], av[1]) > latest):
                        latest = (av[0], av[1])
    return latest


def extract_macho_slices(blob: bytes) -> list[tuple[str, bytes]]:
    """Extract candidate 64-bit Mach-O slices from a Fat or Thin Mach-O binary."""
    if len(blob) < 32:
        raise ValueError("Input file is too small to be a Mach-O binary")

    magic_be = struct.unpack(">I", blob[:4])[0]
    magic_le = struct.unpack("<I", blob[:4])[0]

    # Thin 64-bit Mach-O
    if magic_le == 0xFEEDFACF or magic_be == 0xFEEDFACF:
        cputype = struct.unpack("<I", blob[4:8])[0]
        arch = "arm64" if cputype == 0x0100000C else f"cpu_{hex(cputype)}"
        return [(arch, blob)]

    # Fat Mach-O (32-bit offsets)
    if magic_be == 0xCAFEBABE:
        nfat = struct.unpack(">I", blob[4:8])[0]
        slices: list[tuple[str, bytes]] = []
        for i in range(nfat):
            cputype, cpusubtype, off, size, _align = struct.unpack(
                ">IIIII", blob[8 + i * 20 : 28 + i * 20]
            )
            if cputype == 0x0100000C:
                name = "arm64e" if (cpusubtype & 0xFF) == 2 else "arm64"
            elif cputype == 0x01000007:
                name = "x86_64"
            else:
                name = f"cpu_{hex(cputype)}"
            slices.append((name, blob[off : off + size]))
        # Prefer arm64e / arm64 first.
        slices.sort(key=lambda s: 0 if s[0].startswith("arm64") else 1)
        return slices

    # Fat64 Mach-O
    if magic_be == 0xCAFEBABF:
        nfat = struct.unpack(">I", blob[4:8])[0]
        slices = []
        for i in range(nfat):
            cputype, cpusubtype, off, size, _align, _res = struct.unpack(
                ">IIQQII", blob[8 + i * 32 : 40 + i * 32]
            )
            name = "arm64e" if cputype == 0x0100000C else f"cpu_{hex(cputype)}"
            slices.append((name, blob[off : off + size]))
        slices.sort(key=lambda s: 0 if s[0].startswith("arm64") else 1)
        return slices

    raise ValueError(f"Unrecognized Mach-O magic: 0x{magic_be:08x}")


def find_symtab_sversionmap_offsets(macho: bytes) -> list[int]:
    """Return file offsets of __ZN5dyld3L11sVersionMapE symbols from LC_SYMTAB (if unstripped)."""
    if len(macho) < 32 or struct.unpack("<I", macho[:4])[0] != 0xFEEDFACF:
        return []

    ncmds = struct.unpack("<I", macho[16:20])[0]
    offset = 32
    segments: list[tuple[int, int, int]] = []  # (vmaddr, vmsize, fileoff)
    symtab: tuple[int, int, int, int] | None = None

    for _ in range(ncmds):
        if offset + 8 > len(macho):
            break
        cmd, cmdsize = struct.unpack("<II", macho[offset : offset + 8])
        if cmd == 0x19:  # LC_SEGMENT_64
            vmaddr, vmsize, fileoff = struct.unpack("<QQQ", macho[offset + 24 : offset + 48])
            segments.append((vmaddr, vmsize, fileoff))
        elif cmd == 0x2:  # LC_SYMTAB
            symoff, nsyms, stroff, strsize = struct.unpack("<IIII", macho[offset + 8 : offset + 24])
            symtab = (symoff, nsyms, stroff, strsize)
        offset += cmdsize

    if not symtab:
        return []

    symoff, nsyms, stroff, strsize = symtab
    strtab = macho[stroff : stroff + strsize]
    file_offsets: list[int] = []

    for i in range(nsyms):
        entry_off = symoff + i * 16
        if entry_off + 16 > len(macho):
            break
        n_strx, _n_type, _n_sect, _n_desc, n_value = struct.unpack(
            "<IBBHQ", macho[entry_off : entry_off + 16]
        )
        if n_strx >= len(strtab):
            continue
        end = strtab.find(b"\x00", n_strx)
        if end == -1:
            continue
        name = strtab[n_strx:end]
        if name == b"__ZN5dyld3L11sVersionMapE":
            for vmaddr, vmsize, fileoff in segments:
                if vmaddr <= n_value < vmaddr + vmsize:
                    file_offsets.append(fileoff + (n_value - vmaddr))
                    break

    return file_offsets


def parse_sversionmap_from_dyld(dyld_path: Path) -> dict[str, Any]:
    """Parse dyld3::sVersionMap entries from a /usr/lib/dyld Mach-O binary."""
    blob = dyld_path.read_bytes()
    slices = extract_macho_slices(blob)

    for arch, macho in slices:
        matches: list[tuple[int, int]] = []
        pos = 0
        while True:
            idx0 = macho.find(SIG_FALL_2011, pos)
            if idx0 == -1:
                break
            idx1 = macho.find(SIG_FALL_2012, idx0 + 12, idx0 + 128)
            if idx1 != -1 and (idx1 - idx0) % 4 == 0:
                stride = (idx1 - idx0) // 4
                if stride >= 8:
                    matches.append((idx0, stride))
            pos = idx0 + 4

        if not matches:
            continue

        def read_table(start_off: int, stride: int) -> list[tuple[int, ...]]:
            rows: list[tuple[int, ...]] = []
            cur = start_off
            prev_set = 0
            row_bytes = stride * 4
            while cur + row_bytes <= len(macho):
                vals = struct.unpack(f"<{stride}I", macho[cur : cur + row_bytes])
                set_val = vals[0]
                year = (set_val >> 16) & 0xFFFF
                macos_val = vals[1]
                if not (2011 <= year <= 2099 and set_val > prev_set and macos_val != 0):
                    break
                rows.append(vals)
                prev_set = set_val
                cur += row_bytes
            return rows

        primary_off, primary_stride = matches[0]
        primary_rows = read_table(primary_off, primary_stride)
        if len(primary_rows) < 40:
            raise RuntimeError(
                f"Parsed unexpectedly few sVersionMap rows ({len(primary_rows)}) in {arch}"
            )

        # Verify all duplicate static copies match identically.
        for dup_off, dup_stride in matches[1:]:
            if dup_stride != primary_stride:
                raise RuntimeError(
                    f"Inconsistent sVersionMap stride across copies: {primary_stride} vs {dup_stride}"
                )
            dup_rows = read_table(dup_off, dup_stride)
            if dup_rows != primary_rows:
                raise RuntimeError("Mismatch between duplicate sVersionMap copies in dyld")

        sym_offsets = find_symtab_sversionmap_offsets(macho)
        sym_verified = bool(sym_offsets) and all(
            any(m_off == s_off for m_off, _ in matches) for s_off in sym_offsets
        )
        if sym_offsets and not sym_verified:
            raise RuntimeError(
                f"LC_SYMTAB __ZN5dyld3L11sVersionMapE offsets {sym_offsets} do not match signature offsets {[m[0] for m in matches]}"
            )

        entries = [
            {
                **{field: row[idx] for idx, field in enumerate(VERSION_SET_FIELDS)},
                "extra": list(row[len(VERSION_SET_FIELDS) :]),
            }
            for row in primary_rows
        ]
        return {
            "arch": arch,
            "stride_u32": primary_stride,
            "entry_bytes": primary_stride * 4,
            "copies_found": len(matches),
            "symtab_verified": sym_verified,
            "entries": entries,
        }

    raise RuntimeError(f"Could not locate dyld3::sVersionMap in {dyld_path}")


def parse_version_map_header(header_text: str) -> list[dict[str, int]]:
    """Parse generated VersionMap.h into a list of VersionSetEntry dicts."""
    entries: list[dict[str, int]] = []
    for line in header_text.splitlines():
        if ".set =" not in line:
            continue
        pairs = re.findall(r"\.(\w+)\s*=\s*(0x[0-9a-fA-F]+)", line)
        if not pairs:
            continue
        entry = {field: 0 for field in VERSION_SET_FIELDS}
        for k, v in pairs:
            if k in entry:
                entry[k] = int(v, 16)
        entries.append(entry)
    return entries


def preprocess_and_read_version_map(repo_dir: Path, dsl_text: str) -> list[dict[str, int]]:
    """Run repo_dir/availability against a temporary copy of dsl_text and parse VersionMap.h."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="av_verify_"))
    try:
        shutil.copy2(repo_dir / "availability", tmp_dir / "availability")
        (tmp_dir / "availability.dsl").write_text(dsl_text, encoding="utf-8")
        out_vm = tmp_dir / "VersionMap.h"
        subprocess.check_call(
            [
                sys.executable,
                str(tmp_dir / "availability"),
                "--preprocess",
                str(repo_dir / "templates" / "VersionMap.h"),
                str(out_vm),
            ]
        )
        return parse_version_map_header(out_vm.read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def verify_all_templates(repo_dir: Path) -> int:
    """Run ./availability --sets and preprocess every template in repo_dir/templates/."""
    availability_script = repo_dir / "availability"
    templates = sorted(Path(p) for p in glob.glob(str(repo_dir / "templates" / "*")) if Path(p).is_file())
    if not templates:
        raise RuntimeError(f"No template files found under {repo_dir / 'templates'}")

    subprocess.check_call(
        [sys.executable, str(availability_script), "--sets"],
        stdout=subprocess.DEVNULL,
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="av_tpl_verify_"))
    try:
        for tpl in templates:
            out_file = tmp_dir / tpl.name
            subprocess.check_call(
                [
                    sys.executable,
                    str(availability_script),
                    "--preprocess",
                    str(tpl),
                    str(out_file),
                ]
            )
        return len(templates)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_discover(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    github_token = args.github_token or os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    min_ver = parse_version_tuple(args.min_version)

    # 1. Upstream AvailabilityVersions tags
    upstream_tags = git_ls_remote_tags(
        f"https://github.com/{UPSTREAM_AV_REPO}.git",
        "refs/tags/AvailabilityVersions-*",
    )
    av_tags = [
        t
        for t in upstream_tags
        if re.fullmatch(r"AvailabilityVersions-\d+(?:\.\d+)*", t)
        and parse_version_tuple(t.removeprefix("AvailabilityVersions-")) >= min_ver
    ]
    av_tags.sort(key=lambda t: parse_version_tuple(t.removeprefix("AvailabilityVersions-")))

    if (args.macos_version or args.ipsw_url) and not args.av_tag:
        raise RuntimeError("--macos-version and --ipsw-url require --av-tag to be specified")

    if args.av_tag:
        if args.av_tag not in upstream_tags:
            raise RuntimeError(f"Requested tag {args.av_tag} not found in {UPSTREAM_AV_REPO}")
        av_tags = [args.av_tag]

    # 2. Upstream distribution-macOS mapping: AvailabilityVersions-<VER> -> macOS releases
    dist_tags = git_ls_remote_tags(
        f"https://github.com/{UPSTREAM_DIST_REPO}.git",
        "refs/tags/macos-*",
    )
    modern_dist_tags = sorted(
        (t for t in dist_tags if is_modern_macos_dist_tag(t)),
        key=parse_version_tuple,
    )

    av_to_macos: dict[str, list[dict[str, str]]] = {}
    for dtag in modern_dist_tags:
        rel_json = fetch_distribution_release_json(dtag, github_token=github_token)
        av_proj = next(
            (p for p in rel_json.get("projects", []) if p.get("project") == "AvailabilityVersions"),
            None,
        )
        if not av_proj or not av_proj.get("tag"):
            continue
        dyld_proj = next(
            (p for p in rel_json.get("projects", []) if p.get("project") == "dyld"),
            None,
        )
        macos_ver = normalize_release_version(str(rel_json.get("release", "")))
        av_to_macos.setdefault(av_proj["tag"], []).append(
            {
                "dist_tag": dtag,
                "macos_version": macos_ver,
                "dyld_tag": str(dyld_proj.get("tag", "")) if dyld_proj else "",
            }
        )

    # 3. Inspect existing origin branches & IPSW catalog
    origin_url = subprocess.check_output(
        ["git", "-C", str(repo_dir), "remote", "get-url", args.remote],
        text=True,
    ).strip()
    origin_heads = git_ls_remote_heads(origin_url)
    ipsw_catalog = fetch_ipsw_catalog(use_appledb_fallback=not args.no_appledb_fallback)

    targets: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for av_tag in av_tags:
        patch_branch = f"rel/patch/{av_tag}"
        branch_exists = patch_branch in origin_heads
        mapped = av_to_macos.get(av_tag, [])

        if args.macos_version:
            target_macos = args.macos_version
            mapped_releases = [m["macos_version"] for m in mapped]
            dyld_tag = mapped[-1]["dyld_tag"] if mapped else ""
        elif mapped:
            best_map = max(mapped, key=lambda m: parse_version_tuple(m["macos_version"]))
            target_macos = best_map["macos_version"]
            mapped_releases = [m["macos_version"] for m in mapped]
            dyld_tag = best_map["dyld_tag"]
        else:
            skipped.append({"av_tag": av_tag, "reason": "not yet referenced in distribution-macOS"})
            continue

        if args.ipsw_url:
            ipsw_info = {
                "version": target_macos,
                "build": "",
                "url": args.ipsw_url,
                "release_date": "",
                "source": "override",
            }
        else:
            ipsw_info = resolve_ipsw_for_macos_version(target_macos, ipsw_catalog)
            if not ipsw_info:
                skipped.append(
                    {
                        "av_tag": av_tag,
                        "macos_version": target_macos,
                        "reason": f"no IPSW found for macOS {target_macos}",
                    }
                )
                continue

        current_dsl_macos = (
            get_remote_branch_latest_macos(repo_dir, args.remote, patch_branch)
            if branch_exists
            else None
        )
        target_mm = parse_version_tuple(target_macos)[:2]
        if (
            not args.force
            and branch_exists
            and current_dsl_macos is not None
            and current_dsl_macos >= target_mm
        ):
            skipped.append(
                {
                    "av_tag": av_tag,
                    "patch_branch": patch_branch,
                    "macos_version": target_macos,
                    "current_dsl_macos": f"{current_dsl_macos[0]}.{current_dsl_macos[1]}",
                    "reason": "already up to date",
                }
            )
            continue

        targets.append(
            {
                "av_tag": av_tag,
                "patch_branch": patch_branch,
                "patch_tag": f"{av_tag}-patch",
                "branch_exists": branch_exists,
                "mapped_macos_releases": mapped_releases,
                "target_macos_train": target_macos,
                "dyld_tag": dyld_tag,
                "ipsw_macos_version": ipsw_info["version"],
                "ipsw_build": ipsw_info["build"],
                "ipsw_url": ipsw_info["url"],
                "ipsw_source": ipsw_info["source"],
                "current_dsl_macos": (
                    f"{current_dsl_macos[0]}.{current_dsl_macos[1]}"
                    if current_dsl_macos
                    else None
                ),
            }
        )

    result = {"targets": targets, "skipped": skipped}
    print(json.dumps(result, indent=2))
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    ipsw_bin = shutil.which("ipsw")
    if not ipsw_bin:
        raise RuntimeError("`ipsw` CLI not found in PATH")

    out_dir = Path(args.output).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    pattern = r"^(/usr/lib/dyld|/System/Library/CoreServices/SystemVersion\.plist)$"
    dmg_candidates = [args.ranged_dmg] if args.ranged_dmg else ["fs", "sys"]

    dyld_file: Path | None = None
    sysver_file: Path | None = None
    last_err: str | None = None

    for dmg_kind in dmg_candidates:
        cmd = [
            ipsw_bin,
            "extract",
            "--remote",
            "--files",
            "--ranged",
            "--ranged-dmg",
            dmg_kind,
            "--device",
            args.device,
            "--pattern",
            pattern,
            "--output",
            str(out_dir),
            args.ipsw_url,
        ]
        print(f"Running: {' '.join(cmd)}", file=sys.stderr)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.stdout:
            print(proc.stdout, file=sys.stderr)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr)

        found_dyld = list(out_dir.rglob("usr/lib/dyld"))
        found_sysver = list(out_dir.rglob("System/Library/CoreServices/SystemVersion.plist"))
        if found_sysver and not sysver_file:
            sysver_file = found_sysver[0]
        if found_dyld:
            dyld_file = found_dyld[0]
            break
        last_err = proc.stderr or proc.stdout or f"exit code {proc.returncode}"

    if not dyld_file:
        raise RuntimeError(f"Failed to extract /usr/lib/dyld from {args.ipsw_url}: {last_err}")

    sysver_info: dict[str, Any] = {}
    if sysver_file and sysver_file.is_file():
        with sysver_file.open("rb") as f:
            plist_data = plistlib.load(f)
        sysver_info = {
            "ProductName": plist_data.get("ProductName", ""),
            "ProductVersion": plist_data.get("ProductVersion", ""),
            "ProductBuildVersion": plist_data.get("ProductBuildVersion", ""),
        }

    print(
        json.dumps(
            {
                "dyld_path": str(dyld_file),
                "system_version_plist": str(sysver_file) if sysver_file else None,
                "system_version": sysver_info,
            },
            indent=2,
        )
    )
    return 0


def cmd_update_dsl(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).resolve()
    dyld_path = Path(args.dyld).resolve()
    dsl_path = repo_dir / "availability.dsl"

    parsed = parse_sversionmap_from_dyld(dyld_path)
    dyld_entries: list[dict[str, Any]] = parsed["entries"]

    original_dsl = dsl_path.read_text(encoding="utf-8")
    existing_vm = preprocess_and_read_version_map(repo_dir, original_dsl)

    if len(existing_vm) > len(dyld_entries):
        raise RuntimeError(
            f"Existing availability.dsl has more sets ({len(existing_vm)}) "
            f"than extracted dyld ({len(dyld_entries)})"
        )

    # Verify every existing set in availability.dsl matches dyld's prefix byte-for-byte.
    for idx, existing in enumerate(existing_vm):
        actual = dyld_entries[idx]
        for field in VERSION_SET_FIELDS:
            if existing[field] != actual[field]:
                raise RuntimeError(
                    f"Existing VersionSetEntry[{idx}].{field} mismatch: "
                    f"dsl={hex(existing[field])} vs dyld={hex(actual[field])}"
                )

    new_entries = dyld_entries[len(existing_vm) :]
    if not new_entries:
        result = {
            "changed": False,
            "existing_count": len(existing_vm),
            "total_count": len(dyld_entries),
            "added_sets": [],
            "dyld_meta": {
                k: parsed[k]
                for k in ("arch", "stride_u32", "entry_bytes", "copies_found", "symtab_verified")
            },
        }
        print(json.dumps(result, indent=2))
        return 0

    prev_entry = dyld_entries[len(existing_vm) - 1]
    added_lines: list[str] = []
    added_summary: list[dict[str, Any]] = []

    for entry in new_entries:
        set_hex = entry["set"]
        set_name = format_set_name(set_hex)
        for pname, _idx in DSL_PLATFORM_ORDER:
            val = entry[pname]
            if val != 0 and val != prev_entry[pname]:
                line = f"version     {pname:<20s}{format_dsl_version(val)}"
                if (
                    args.with_fall_2025_alias
                    and set_hex == FALL_2025_SET_HEX
                    and pname in FALL_2025_ALIAS_PLATFORMS
                ):
                    line += "    alias_version=26.0"
                added_lines.append(line)

        uversion = format_version3(entry["driverkit"]) if entry["driverkit"] else "0.0"
        added_lines.append(
            f"set         {set_name:<20s}{format_version3(set_hex):<13s}{uversion}"
        )
        added_summary.append(
            {
                "name": set_name,
                "set": format_version3(set_hex),
                "set_hex": f"0x{set_hex:08x}",
                "uversion": uversion,
                "macos": format_dsl_version(entry["macos"]),
                "ios": format_dsl_version(entry["ios"]),
                "tvos": format_dsl_version(entry["tvos"]),
                "watchos": format_dsl_version(entry["watchos"]),
                "bridgeos": format_dsl_version(entry["bridgeos"]),
                "driverkit": format_dsl_version(entry["driverkit"]),
                "visionos": format_dsl_version(entry["visionos"]),
            }
        )
        prev_entry = entry

    updated_dsl = original_dsl.rstrip("\n") + "\n" + "\n".join(added_lines) + "\n"

    # Round-trip verification before writing permanently (or write and verify in place).
    verified_vm = preprocess_and_read_version_map(repo_dir, updated_dsl)
    if len(verified_vm) != len(dyld_entries):
        raise RuntimeError(
            f"Round-trip VersionMap count mismatch: generated={len(verified_vm)} vs dyld={len(dyld_entries)}"
        )
    for idx, gen in enumerate(verified_vm):
        actual = dyld_entries[idx]
        for field in VERSION_SET_FIELDS:
            if gen[field] != actual[field]:
                raise RuntimeError(
                    f"Round-trip VersionSetEntry[{idx}].{field} mismatch: "
                    f"generated={hex(gen[field])} vs dyld={hex(actual[field])}"
                )

    templates_checked = 0
    if not args.dry_run:
        dsl_path.write_text(updated_dsl, encoding="utf-8")
        try:
            templates_checked = verify_all_templates(repo_dir)
        except Exception:
            dsl_path.write_text(original_dsl, encoding="utf-8")
            raise
    else:
        # Validate templates in a temp copy without modifying repo_dir.
        tmp_repo = Path(tempfile.mkdtemp(prefix="av_dryrun_"))
        try:
            shutil.copy2(repo_dir / "availability", tmp_repo / "availability")
            shutil.copytree(repo_dir / "templates", tmp_repo / "templates")
            (tmp_repo / "availability.dsl").write_text(updated_dsl, encoding="utf-8")
            templates_checked = verify_all_templates(tmp_repo)
        finally:
            shutil.rmtree(tmp_repo, ignore_errors=True)

    result = {
        "changed": True,
        "dry_run": bool(args.dry_run),
        "existing_count": len(existing_vm),
        "total_count": len(dyld_entries),
        "added_count": len(new_entries),
        "templates_verified": templates_checked,
        "added_sets": added_summary,
        "added_lines": added_lines,
        "dyld_meta": {
            k: parsed[k]
            for k in ("arch", "stride_u32", "entry_bytes", "copies_found", "symtab_verified")
        },
    }
    print(json.dumps(result, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync AvailabilityVersions availability.dsl from macOS dyld binaries."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_disc = sub.add_parser("discover", help="Discover pending upstream AvailabilityVersions updates")
    p_disc.add_argument("--repo", default=".", help="Path to local AvailabilityVersions git repo")
    p_disc.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    p_disc.add_argument(
        "--min-version",
        default="151",
        help="Minimum upstream AvailabilityVersions version to track (default: 151)",
    )
    p_disc.add_argument("--av-tag", default="", help="Only inspect a specific upstream AvailabilityVersions tag")
    p_disc.add_argument("--macos-version", default="", help="Override macOS version for --av-tag")
    p_disc.add_argument("--ipsw-url", default="", help="Override IPSW URL directly")
    p_disc.add_argument("--force", action="store_true", help="Emit target even if branch appears up to date")
    p_disc.add_argument("--github-token", default="", help="GitHub token for API requests")
    p_disc.add_argument(
        "--no-appledb-fallback",
        action="store_true",
        help="Disable AppleDB fallback if ipsw.me is unavailable",
    )
    p_disc.set_defaults(func=cmd_discover)

    p_ext = sub.add_parser("extract", help="Extract /usr/lib/dyld from a remote macOS IPSW via ipsw --ranged")
    p_ext.add_argument("--ipsw-url", required=True, help="Remote IPSW URL")
    p_ext.add_argument("--output", required=True, help="Output directory")
    p_ext.add_argument("--device", default=IPSW_ME_DEVICE, help=f"Device selector (default: {IPSW_ME_DEVICE})")
    p_ext.add_argument("--ranged-dmg", default="", help="Force a specific DMG (fs/sys); defaults to fs with sys fallback")
    p_ext.set_defaults(func=cmd_extract)

    p_upd = sub.add_parser("update-dsl", help="Parse /usr/lib/dyld and update availability.dsl")
    p_upd.add_argument("--repo", default=".", help="Path to checked-out AvailabilityVersions branch")
    p_upd.add_argument("--dyld", required=True, help="Path to extracted /usr/lib/dyld binary")
    p_upd.add_argument(
        "--with-fall-2025-alias",
        action="store_true",
        help="Emit alias_version=26.0 when newly generating fall_2025",
    )
    p_upd.add_argument("--dry-run", action="store_true", help="Verify without modifying availability.dsl")
    p_upd.set_defaults(func=cmd_update_dsl)

    p_sum = sub.add_parser("render-summary", help="Render Markdown run summary from discover/extract/update JSON files")
    p_sum.add_argument("--target-json", required=True, help="JSON file for one target from discover")
    p_sum.add_argument("--extract-json", required=True, help="JSON file output from extract")
    p_sum.add_argument("--update-json", required=True, help="JSON file output from update-dsl")
    p_sum.add_argument("--dry-run", action="store_true", help="Indicate dry-run status in summary")
    p_sum.set_defaults(func=cmd_render_summary)

    return parser


def cmd_render_summary(args: argparse.Namespace) -> int:
    target = json.loads(Path(args.target_json).read_text(encoding="utf-8"))
    extract = json.loads(Path(args.extract_json).read_text(encoding="utf-8"))
    update = json.loads(Path(args.update_json).read_text(encoding="utf-8"))

    sysver = extract.get("system_version") or {}
    macos_ver = sysver.get("ProductVersion") or target.get("ipsw_macos_version") or target["target_macos_train"]
    macos_build = sysver.get("ProductBuildVersion") or target.get("ipsw_build") or "unknown"
    av_tag = target["av_tag"]
    patch_branch = target["patch_branch"]
    patch_tag = target.get("patch_tag", f"{av_tag}-patch")
    mapped = ", ".join(f"`macOS {v}`" for v in target.get("mapped_macos_releases", [])) or f"`macOS {target['target_macos_train']}`"
    meta = update.get("dyld_meta", {})
    mode = "Dry Run" if args.dry_run else "Synced"

    lines = [
        f"## {mode}: `{av_tag}` (`{patch_branch}` / `{patch_tag}`)",
        "",
        f"Updated `availability.dsl` from **macOS {macos_ver} ({macos_build})** `/usr/lib/dyld`.",
        "",
        "### Source",
        "",
        f"- Upstream tag: [`{av_tag}`](https://github.com/{UPSTREAM_AV_REPO}/tree/{av_tag})",
        f"- Mapped `distribution-macOS` release(s): {mapped}",
    ]
    if target.get("dyld_tag"):
        lines.append(f"- Corresponding OSS `dyld` tag: `{target['dyld_tag']}`")
    lines.extend(
        [
            f"- IPSW source: `{Path(target['ipsw_url']).name}` ({target.get('ipsw_source', 'ipsw')})",
            f"- Binary table metadata: arch=`{meta.get('arch')}`, stride=`{meta.get('stride_u32')}` uint32 (`{meta.get('entry_bytes')}` bytes), symtab_verified=`{meta.get('symtab_verified')}`",
            "",
            f"### Added Version Sets ({update.get('added_count', 0)})",
            "",
            "| Set Name | Version | Hex | Darwin | macOS | iOS | tvOS | watchOS | bridgeOS | DriverKit | visionOS |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for row in update.get("added_sets", []):
        lines.append(
            f"| `{row['name']}` | `{row['set']}` | `{row['set_hex']}` | `{row['uversion']}` "
            f"| `{row['macos']}` | `{row['ios']}` | `{row['tvos']}` | `{row['watchos']}` "
            f"| `{row['bridgeos']}` | `{row['driverkit']}` | `{row['visionos']}` |"
        )

    lines.extend(
        [
            "",
            "### Verification",
            "",
            f"- Verified all `{update.get('existing_count', 0)}` pre-existing entries match `/usr/lib/dyld` identically.",
            f"- Verified all `{update.get('total_count', 0)}` generated `VersionMap.h` entries round-trip identically against `/usr/lib/dyld`.",
            f"- Preprocessed all `{update.get('templates_verified', 0)}` template files via `./availability` without errors.",
        ]
    )
    print("\n".join(lines))
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
