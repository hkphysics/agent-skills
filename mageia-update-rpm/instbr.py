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


def dedupe_with_constraints(entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Dedupe (capability, constraint) tuples keeping first occurrence."""
    seen: dict[str, str] = {}
    result: list[tuple[str, str]] = []
    for cap, constraint in entries:
        key = cap.lower()
        if key not in seen:
            seen[key] = constraint
            result.append((cap, constraint))
    return result


def is_installed(cap: str, constraint: str = "") -> bool:
    """True if a package already provides the requirement *cap* with version constraint.
    
    If constraint is provided (e.g., ">= 3.9.1"), also checks version.
    """
    res = subprocess.run(
        ["rpm", "-q", "--whatprovides", cap],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False
    
    # If no constraint, capability existence is enough
    if not constraint:
        return True
    
    # Check version constraint
    # Parse constraint like ">= 3.9.1" or "3.9.1"
    import re as re_module
    version_match = re_module.search(r"([<>]=?|=)?\s*([\d][\d.]*[\w]*)", constraint)
    if not version_match:
        return True  # No parseable constraint, assume OK
    
    op = version_match.group(1) or "="
    required_version = version_match.group(2)
    
    # Get installed version from the provides output
    # Output is like: python3-asgiref-3.8.1-3.mga10
    installed_pkg = res.stdout.strip().split("\n")[0]
    version_match = re_module.search(r"-(\d[\d.]*[\w]*)-", installed_pkg)
    if not version_match:
        return False  # Can't parse version, assume not OK
    
    installed_version = version_match.group(1)
    
    # Compare versions (simplified - just numeric comparison)
    # This is a simplified check; proper version comparison would use rpm vercmp
    try:
        req_parts = [int(x) for x in required_version.split(".") if x.isdigit()]
        inst_parts = [int(x) for x in installed_version.split(".") if x.isdigit()]
        
        # Pad to same length
        max_len = max(len(req_parts), len(inst_parts))
        req_parts.extend([0] * (max_len - len(req_parts)))
        inst_parts.extend([0] * (max_len - len(inst_parts)))
        
        if op == ">=" or op == ">":
            return inst_parts >= req_parts if op == ">=" else inst_parts > req_parts
        elif op == "<=" or op == "<":
            return inst_parts <= req_parts if op == "<=" else inst_parts < req_parts
        elif op == "=":
            return inst_parts == req_parts
    except Exception:
        return False  # Can't compare, assume not OK
    
    return False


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


def parse_log_for_deps(log_path: str) -> list[tuple[str, str]]:
    """Parse build log for missing dependencies when SRPM creation fails.
    
    Returns list of (capability, version_constraint) tuples.
    
    Looks for lines like:
        python3dist(asgiref) >= 3.9.1 被 python-django-6.1.4-1.mga11.noarch 需要
        crate(pyo3/default) < 0.29.0~ 被 python-fastbencode-0.3.10-1.mga11.x86_64 需要
    """
    deps: list[tuple[str, str]] = []
    try:
        with open(log_path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                # Match python3dist, crate, pkgconfig patterns with Chinese error text
                if "依賴關係建置失敗" in line or ("被" in line and "需要" in line):
                    # Extract the capability tag with version constraint
                    # Pattern: python3dist(name) >= version or python3dist(name) version
                    pattern = r"(python3dist|crate|pkgconfig|pkgconfig64)\(([^)]+)\)\s*([<>]=?|=)?\s*([\d][\d.]*[\w]*)?"
                    matches = re.findall(pattern, line)
                    for prefix, cap, op, version in matches:
                        capability = f"{prefix}({cap})"
                        constraint = f"{op} {version}" if op and version else version or ""
                        deps.append((capability, constraint))
    except Exception:
        pass
    return dedupe_with_constraints(deps)


def read_buildrequires_file(path: str) -> list[tuple[str, str]]:
    """Read the generated pyproject-buildrequires file.
    
    Returns list of (capability, version_constraint) tuples.
    """
    from pathlib import Path
    
    # Find the BUILD directory
    build_dir = Path(path) / "BUILD"
    if not build_dir.exists():
        return []
    
    # Find the buildrequires file (pattern: *-pyproject-buildrequires)
    buildrequires_files = list(build_dir.glob("*/*-pyproject-buildrequires"))
    if not buildrequires_files:
        return []
    
    deps: list[tuple[str, str]] = []
    try:
        content = buildrequires_files[0].read_text(encoding="utf-8", errors="ignore")
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            # Parse lines like: python3dist(asgiref) >= 3.9.1
            pattern = r"(python3dist|crate|pkgconfig|pkgconfig64)\(([^)]+)\)\s*([<>]=?|=)?\s*([\d][\d.]*[\w]*)?"
            match = re.search(pattern, line)
            if match:
                prefix, cap, op, version = match.groups()
                capability = f"{prefix}({cap})"
                constraint = f"{op} {version}" if op and version else version or ""
                deps.append((capability, constraint))
    except Exception:
        pass
    
    return deps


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
    bm_result = subprocess.run(
        ["bm", "-r", "--move-srpm", ".", spec],
        capture_output=True,
        text=True,
        cwd=path,
        env=env,
    )
    
    # Try to find the SRPM
    srpm = (
        glob(os.path.join(path, "SRPMS", f"{os.path.splitext(os.path.basename(spec))[0]}-*.src.rpm"))
        or glob(os.path.join(path, "SRPMS", "*buildreqs.nosrc.rpm"))
        or glob(os.path.join(path, f"{os.path.splitext(os.path.basename(spec))[0]}-*.src.rpm"))
        or glob(os.path.join(path, "*buildreqs.nosrc.rpm"))
    )
    srpm = srpm[0] if srpm else None
    
    implicit: list[str] = []
    implicit_constraints: dict[str, str] = {}  # capability -> version constraint
    
    # First, try to read the generated buildrequires file from BUILD directory
    dep_tuples = read_buildrequires_file(path)
    if dep_tuples:
        implicit = [cap for cap, _ in dep_tuples]
        implicit_constraints = {cap: constraint for cap, constraint in dep_tuples}
        print(f"  {name}: Found {len(implicit)} implicit dep(s) from BUILD/*-pyproject-buildrequires")
    elif srpm:
        # Extract implicit deps from SRPM
        res = subprocess.run(
            ["rpm", "-q", "--requires", "-p", srpm],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            implicit = convert_implicit(res.stdout)
        subprocess.run(["rm", "-f", srpm], check=False)
    else:
        # SRPM not created and no BUILD file - parse the build log for missing deps
        log_path = os.path.join(path, "SPECS", f"log.{name}")
        if os.path.exists(log_path):
            dep_tuples = parse_log_for_deps(log_path)
            implicit = [cap for cap, _ in dep_tuples]
            implicit_constraints = {cap: constraint for cap, constraint in dep_tuples}
            if implicit:
                print(f"  {name}: Found {len(implicit)} implicit dep(s) from log")

    pkg_entries = dedupe(explicit + implicit)
    if not pkg_entries:
        print(f"  SKIP (no buildrequires): {name}")
        return None

    print(f"  {name}: {len(pkg_entries)} unique buildrequire(s)")

    unresolved = [
        dep
        for dep in pkg_entries
        if dep not in ("python", "python3")
        and not is_installed(_normalize_dep(dep), implicit_constraints.get(dep, ""))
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
