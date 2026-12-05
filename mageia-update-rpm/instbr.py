#!/usr/bin/env python3
"""instbr.py — Resolve buildrequires for Mageia packages and install them.

Each package is processed one at a time: explicit BuildRequires are read from
the spec, implicit ones are captured from the generated SRPM (via bm -r), the
package's deps are deduped, checked against the installed rpm database, and
the unresolved ones are installed with sudo urpmi immediately — before moving
on to the next package. This way the script finds and installs deps as it goes
rather than deferring everything to the end.

Buildrequires come in two kinds:
  * explicit  — the static BuildRequires: lines in the spec. Kept as-is.
  * implicit  — capabilities emitted at build time by
                %generate_buildrequires / %pyproject_buildrequires. These are
                turned into an RPM capability requirement, preferring a
                pkgconfig(...) form (e.g. pkgconfig(udev)), a
                python3dist(...) form (e.g. python3dist(cloudpickle)),
                or a crate(...) form (e.g. crate(foo)) for Rust crates.

For each buildrequire the script asks the local rpm database whether something
already provides it. Satisfied deps are skipped; the rest are installed with
sudo urpmi. By default each package's unresolved deps are installed on their
own; with --chunk N, groups of N packages have their deps combined and
installed together.

Discovery:
    Packages are the subdirectories of the package root (mgarepo/). A directory
    counts as a package when it contains a SPECS/*.spec file.

Usage:
    ./instbr.py                # install buildrequires for every package here
    ./instbr.py pkg1 pkg2      # only those packages (by directory name)
    ./instbr.py --chunk 10     # install deps for 10 packages at a time
    ./instbr.py --dry-run      # check everything, print the plan, don't install

The package root is mgarepo/. The script looks for mgarepo/ by walking up from
the script's location, then from the current working directory.

Requires root/sudo for the urpmi install step.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from glob import glob

# A buildrequire line: "BuildRequires: name, version" (one logical line may
# list several comma-separated capabilities).
BUILDREQUIRE_RE = re.compile(r"^BuildRequires:\s*(.+)$")
# Strip a version constraint, e.g. "pkg >= 1" -> "pkg".
VERSION_RE = re.compile(r"\s*(>=|<=|==|>|<)[^ ]*$")
# Capability emitted by %generate_buildrequires, with an optional version
# that may sit inside the parens (pkgconfig(libicu) >= 1.0) or after it
# (pkgconfig(libicu) 1.0). The whole tag is captured so the version never
# becomes a stray token.
CAPABILITY_RE = re.compile(
    r"(python3dist|python3-|perl|cmake|pkgconfig|pkgconfig64|xlib|crate)"
    r"\(([^)]+)\)\s*(?:>=|<=|==|>|<)?\s*[\d][\d.]*"
)
# Same capability form but with a bare version following the parens
# (rust >= 1.85 or crate(chrono/default) 0.10.0), no operator.
CAPABILITY2_RE = re.compile(
    r"(python3dist|python3-|perl|cmake|pkgconfig|pkgconfig64|xlib|crate)"
    r"\(([^)]+)\)\s*\d(?:[\d.]*)?"
)
# Pull each name out of an explicit BuildRequires part. A capability like
# pkgconfig(name) >= 1.0 is captured whole (version never becomes a stray
# token); bare names ending in a symbol (gcc-c++) are kept too.
NAME_RE = re.compile(
    r"([a-z0-9][a-z0-9.+_-]*\((?:[^)]+?\s*(?:>=|<=|==|>|<)?[\d\w.\s-]+?)\))"
    r"|([a-z0-9][a-z0-9.+_-]*[\d\w.+-]*)"
)
# A bare numeric version fragment such as the "68" in "name >= 68".
VERSION_ONLY_RE = re.compile(r"^\d+(\.\d+)*$")


def discover_packages(start: str, names: list[str] | None = None) -> list[str]:
    """Return package dirs under *start*, each containing a SPECS/*.spec.

    If *names* is given, only those package directory names are returned.
    """
    wanted = set(names) if names else None
    pkgs: list[str] = []
    for name in sorted(os.listdir(start)):
        if wanted is not None and name not in wanted:
            continue
        path = os.path.join(start, name)
        if os.path.isdir(path) and glob(os.path.join(path, "SPECS", "*.spec")):
            pkgs.append(name)
    return pkgs


def parse_explicit(spec: str) -> list[str]:
    """Every explicit BuildRequires entry from the spec, as RPM requirements."""
    entries: list[str] = []
    with open(spec, encoding="utf-8") as fh:
        for line in fh:
            m = BUILDREQUIRE_RE.match(line)
            if not m:
                continue
            value = m.group(1).rstrip("\n")
            if value.startswith("%"):
                continue
            for part in value.split(","):
                for dep in _split_part(part):
                    norm = _normalize_dep(dep)
                    if norm:
                        entries.append(norm)
    return entries


def _split_part(part: str) -> list[str]:
    """Split one comma-part into one or more valid require strings."""
    part = part.strip()
    if not part or part.startswith("%") or part.startswith("/"):
        return []
    part = part.rstrip("}").strip()
    if not part:
        return []
    deps: list[str] = []
    for m in NAME_RE.findall(part):
        token = m[0] or m[1]
        if not token or VERSION_ONLY_RE.match(token):
            continue
        deps.append(token)
    return deps


def convert_implicit(out: str) -> list[str]:
    """Turn each capability emitted by %generate_buildrequires into a requirement."""
    deps: list[str] = []
    for line in out.splitlines():
        for prefix, cap in CAPABILITY_RE.findall(line):
            dep = _normalize_cap(prefix, cap)
            if dep:
                deps.append(dep)
        for prefix, cap in CAPABILITY2_RE.findall(line):
            dep = _normalize_cap(prefix, cap)
            if dep:
                deps.append(dep)
    return deps


def _normalize_cap(prefix: str, cap: str) -> str:
    """Normalise one generated capability (drop version, strip -devel)."""
    cap = cap.strip()
    if not cap or cap.startswith("/"):
        return ""
    if prefix in ("pkgconfig", "pkgconfig64"):
        name = cap.split()[0]
        if name.endswith("-devel"):
            name = name[: -len("-devel")]
        return f"{prefix}({name})"
    return f"{prefix}({cap})"


def _normalize_dep(dep: str) -> str:
    """Normalize a buildrequire: strip version constraints and macros."""
    if not dep or dep.startswith("%"):
        return ""
    dep = dep.split("%")[0].strip()
    dep = VERSION_RE.sub("", dep).strip()
    if not dep:
        return ""
    return dep


def dedupe(entries: list[str]) -> list[str]:
    """Dedupe while keeping the first occurrence of each normalized form."""
    seen: dict[str, str] = {}
    for dep in entries:
        key = _normalize_dep(dep).lower()
        if key and key not in seen:
            seen[key] = dep
    return list(seen.values())


def is_installed(cap: str) -> bool:
    """True if a package already provides the requirement *cap*."""
    res = subprocess.run(
        ["rpm", "-q", "--whatprovides", cap],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def resolve_package_root(explicit: str | None) -> str:
    """Return the mgarepo/ directory that holds the packages."""
    if explicit:
        return os.path.abspath(explicit)

    cwd = os.getcwd()
    candidate = os.path.join(cwd, "mgarepo")
    if os.path.isdir(candidate):
        return candidate

    here = os.path.dirname(os.path.abspath(__file__))
    while True:
        pkg = os.path.join(here, "mgarepo")
        if os.path.isdir(pkg):
            return pkg
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    raise SystemExit(
        "Could not find mgarepo/. Pass it with --root PATH or run from "
        "a directory that has mgarepo/ as a child."
    )


def process_one(
    start: str, name: str
) -> list[str] | None:
    """Process one package; return its unresolved deps (or [] / None)."""
    path = os.path.join(start, name)
    spec = next(iter(glob(os.path.join(path, "SPECS", "*.spec"))))

    # Read explicit BuildRequires from the spec.
    explicit = parse_explicit(spec)

    # Run bm -r to trigger %generate_buildrequires and capture implicit ones.
    env = {**os.environ, "RPMTOPDIR": tempfile.mkdtemp()}
    subprocess.run(
        ["bm", "-r", "--move-srpm", ".", spec],
        capture_output=True,
        text=True,
        cwd=path,
        env=env,
    )
    srpm = (
        glob(os.path.join(path, "SRPMS", f"{os.path.splitext(os.path.basename(spec))[0]}-*.src.rpm"))
        or glob(os.path.join(path, "SRPMS", "*buildreqs.nosrc.rpm"))
        or glob(os.path.join(path, f"{os.path.splitext(os.path.basename(spec))[0]}-*.src.rpm"))
        or glob(os.path.join(path, "*buildreqs.nosrc.rpm"))
    )
    srpm = srpm[0] if srpm else None
    implicit: list[str] = []
    if srpm:
        res = subprocess.run(
            ["rpm", "-q", "--requires", "-p", srpm],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            implicit = convert_implicit(res.stdout)
        subprocess.run(["rm", "-f", srpm], check=False)

    pkg_entries = dedupe(explicit + implicit)
    if not pkg_entries:
        print(f"  SKIP (no buildrequires): {name}")
        return None

    print(f"  {name}: {len(pkg_entries)} unique buildrequire(s)")

    unresolved = [
        dep
        for dep in pkg_entries
        if dep not in ("python", "python3")
        and not is_installed(_normalize_dep(dep))
    ]

    if not unresolved:
        print(f"  All deps already satisfied for {name}")
        return []

    print(f"  Unresolved for {name}: {len(unresolved)}")
    with open(os.path.join(path, "BR.captured"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(pkg_entries) + "\n")

    return unresolved


def shell_quote(deps: list[str]) -> str:
    """Join deps into a shell-safe command fragment."""
    return " ".join(f"'{d}'" if "(" in d or ")" in d else d for d in deps)


def run_install(deps: list[str], label: str, dry_run: bool) -> None:
    """Install *deps* with sudo urpmi (or just print the command)."""
    if not deps:
        return
    cmd = f"sudo urpmi --auto {shell_quote(deps)}"
    if dry_run:
        print(f"  DRY RUN [{label}]: {cmd}")
        return
    print(f"\n  == Installing {len(deps)} deps for {label} ==")
    print(f"    $ {cmd}")
    res = subprocess.run(["sudo", "urpmi", "--auto", *deps])
    if res.returncode != 0:
        print(f"    urpmi exited {res.returncode}; continuing.", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="don't install")
    parser.add_argument("--root", default=None,
                        help="mgarepo/ directory to scan (defaults to discovery)")
    parser.add_argument("--chunk", type=int, default=0,
                        help="install all unresolved deps across packages in chunks of N (0=per-package)")
    parser.add_argument("pkgs", nargs="*", help="package directory names")
    args = parser.parse_args()

    start = resolve_package_root(args.root)
    pkgs = discover_packages(start, args.pkgs or None)
    print(f"Discovered {len(pkgs)} package(s) under: {start}")

    if args.chunk > 0:
        print(f"Mode: chunked install ({args.chunk} packages per chunk)")
        for n, start_i in enumerate(range(0, len(pkgs), args.chunk), start=1):
            pool: list[str] = []
            for name in pkgs[start_i : start_i + args.chunk]:
                pool.extend(process_one(start, name) or [])
            run_install(dedupe(pool), f"chunk {n}", args.dry_run)
    else:
        print("Mode: per-package sequential install")
        for name in pkgs:
            run_install(process_one(start, name) or [], name, args.dry_run)

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
