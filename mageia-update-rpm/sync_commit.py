#!/usr/bin/env python3
"""
Sync and commit built Mageia RPM packages.

For each package:
1. Check if RPMs were built successfully
2. Run 'svn diff' to show changes
3. Ask user whether to sync and commit
4. If yes: run 'mgarepo sync' then 'mgarepo commit' with message "updated to <version>"
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PKGSUBMIT_URL = "https://pkgsubmit.mageia.org/?q={pkg_name}"
SPEC_VERSION_RE = re.compile(r"^Version:\s+(\S+)", re.MULTILINE)
SPEC_RELEASE_RE = re.compile(r"^Release:\s+(\S+)", re.MULTILINE)
PKGSUBMIT_LINK_RE = re.compile(r'class="package">[^<]+')
DEBUG_MARKERS = ("-debuginfo-", "-debugsource-", "debuginfo", "debugsource")


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def run_cmd(cmd: str | list[str], cwd: str | Path | None = None, capture: bool = True) -> tuple[str, str, int]:
    """Run a shell command, return (stdout, stderr, returncode).
    
    If capture=False, output goes directly to the terminal (for interactive commands like urpmi).
    """
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            shell=isinstance(cmd, str),
            capture_output=capture,
            text=True,
            check=False,
        )
        stdout = result.stdout.strip() if capture else ""
        stderr = result.stderr.strip() if capture else ""
        return stdout, stderr, result.returncode
    except Exception as exc:
        return "", str(exc), 1


def ask(prompt: str, default: str = "n") -> str:
    """Prompt the user, returning a lowercased stripped response (default on EOF)."""
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return default


def confirm(prompt: str, default_yes: bool = False) -> bool:
    """Return True/False based on a yes/no confirmation prompt."""
    resp = ask(prompt, default="y" if default_yes else "n")
    if default_yes:
        return resp in ("", "y", "yes")
    return resp in ("y", "yes")



# ---------------------------------------------------------------------------
# Package inspection
# ---------------------------------------------------------------------------

def get_spec_path(pkg_dir: str | Path) -> Path | None:
    """Find the spec file in the package directory."""
    spec_dir = Path(pkg_dir) / "SPECS"
    if not spec_dir.exists():
        return None
    return next(iter(spec_dir.glob("*.spec")), None)


def get_spec_version(spec_path: str | Path) -> tuple[str, str]:
    """Extract Version: and Release: from spec file."""
    content = Path(spec_path).read_text()
    version = (SPEC_VERSION_RE.search(content) or [None, "unknown"])[1]
    release = (SPEC_RELEASE_RE.search(content) or [None, "unknown"])[1]
    if "%" in release:
        release = release.replace("%mkrel", "1")
    return version, release


def has_built_rpms(pkg_dir: str | Path) -> bool:
    """Check if package has successfully built binary RPMs."""
    rpms_dir = Path(pkg_dir) / "RPMS"
    return rpms_dir.exists() and any(rpms_dir.rglob("*.rpm"))


def is_debug_package(rpm_path: str | Path) -> bool:
    """Return True if the RPM is a debug/debuginfo/debugsource package."""
    name = Path(rpm_path).name.lower()
    return any(marker in name for marker in DEBUG_MARKERS)


def is_rpm_installed(rpm_path: str | Path) -> bool:
    """Check if an RPM is already installed by querying the rpm database."""
    try:
        out, _, rc = run_cmd(
            ["rpm", "-q", "-p", str(rpm_path), "--qf", "%{NAME}-%{VERSION}-%{RELEASE}"]
        )
        if rc != 0 or not out:
            return False
        _, _, rc2 = run_cmd(["rpm", "-q", out])
        return rc2 == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# mgarepo operations
# ---------------------------------------------------------------------------

def svn_diff(pkg_dir: str | Path) -> str:
    """Run svn diff in the package directory."""
    stdout, stderr, rc = run_cmd("svn diff", cwd=pkg_dir)
    if rc != 0:
        return f"svn diff failed (rc={rc}): {stderr}"
    return stdout or "(no changes)"


def mgarepo_sync(pkg_dir: str | Path) -> tuple[bool, str]:
    """Run mgarepo sync (before commit), removing stale sha1.lst first."""
    pkg_dir = Path(pkg_dir)
    sha1 = pkg_dir / "SOURCES" / "sha1.lst"
    if sha1.exists():
        try:
            sha1.unlink()
            print("  Removed sha1.lst from SOURCES/", file=sys.stderr)
        except Exception as exc:
            print(f"  Warning: could not remove sha1.lst: {exc}", file=sys.stderr)

    print("  Running: mgarepo sync", file=sys.stderr)
    out, err, rc = run_cmd("mgarepo sync", cwd=pkg_dir)
    if rc != 0:
        return False, f"mgarepo sync failed (rc={rc}): {err}"
    return True, out


def mgarepo_submit(pkg_dir: str | Path) -> tuple[bool, str]:
    """Run mgarepo submit in the package directory."""
    print("  Running: mgarepo submit", file=sys.stderr)
    out, err, rc = run_cmd("mgarepo submit", cwd=pkg_dir, capture=False)
    if rc != 0:
        return False, f"mgarepo submit failed (rc={rc})"
    return True, ""


def mgarepo_commit(pkg_dir: str | Path, message: str) -> tuple[bool, str]:
    """Run mgarepo ci with the given message in the package directory."""
    print(f"  Running: mgarepo ci -m '{message}'", file=sys.stderr)
    out, err, rc = run_cmd(f"mgarepo ci -m '{message}'", cwd=pkg_dir)
    if rc != 0:
        return False, f"mgarepo ci failed (rc={rc}): {err}"
    return True, out


# ---------------------------------------------------------------------------
# pkgsubmit.mageia.org lookup
# ---------------------------------------------------------------------------

@lru_cache(maxsize=128)
def is_already_submitted(pkg_name: str) -> bool | None:
    """Check if package is already submitted on pkgsubmit.mageia.org.

    Returns True/False, or None on network error.
    """
    url = PKGSUBMIT_URL.format(pkg_name=pkg_name)
    out, _, rc = run_cmd(["curl", "-sL", "--max-time", "10", url])
    if rc != 0:
        return None
    for link in PKGSUBMIT_LINK_RE.findall(out):
        if link.replace('class="package">', "").startswith(f"{pkg_name}-"):
            return True
    return False


# ---------------------------------------------------------------------------
# submitted/ directory management
# ---------------------------------------------------------------------------

def is_locally_submitted(pkg_dir: str | Path, mgarepo_root: str | Path) -> bool:
    """Return True if the package already exists in mgarepo_root/submitted/."""
    submitted_dir = Path(mgarepo_root) / "submitted"
    pkg_name = Path(pkg_dir).name
    if not submitted_dir.exists():
        return False
    if (submitted_dir / pkg_name).exists():
        return True
    # Handle renamed versions with counter suffix like -1, -2
    prefix = pkg_name + "-"
    return any(
        item.is_dir()
        and item.name.startswith(prefix)
        and item.name[len(prefix):].isdigit()
        for item in submitted_dir.iterdir()
    )


def move_to_submitted(pkg_dir: str | Path, mgarepo_root: str | Path, ask_user: bool = True) -> bool:
    """Move the package directory into submitted/.

    Returns True if moved (or already present), False otherwise.
    """
    submitted_dir = Path(mgarepo_root) / "submitted"
    pkg_dir = Path(pkg_dir)
    pkg_name = pkg_dir.name

    if pkg_dir.resolve().parent == submitted_dir.resolve():
        print(f"  {pkg_name} is already in {submitted_dir}")
        return True

    if ask_user and not confirm(f"\nMove {pkg_name} into {submitted_dir}/ ? [Y/n]: ", default_yes=True):
        print(f"  Not moving {pkg_name}.")
        return False

    try:
        submitted_dir.mkdir(parents=True, exist_ok=True)
        dest = submitted_dir / pkg_name
        if dest.exists():
            counter = 1
            while (submitted_dir / f"{pkg_name}-{counter}").exists():
                counter += 1
            dest = submitted_dir / f"{pkg_name}-{counter}"
        pkg_dir.rename(dest)
        print(f"  Moved {dest.parent.name}/{dest.name}", file=sys.stderr)
        return True
    except Exception as exc:
        print(f"  Warning: could not move package to submitted directory: {exc}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

Status = Literal["error", "skip", "skipped", "committed", "submitted", "already_submitted", "quit"]


@dataclass
class Result:
    package: str
    status: Status
    version: str = ""
    release: str = ""
    commit_message: str = ""
    reason: str = ""
    error: str = ""
    submitted: bool = False
    already_submitted: bool = False
    moved: bool = False

    @classmethod
    def error_result(
        cls, pkg: str, msg: str, version: str = "", release: str = ""
    ) -> Result:
        return cls(pkg, "error", version=version, release=release, error=msg)


# ---------------------------------------------------------------------------
# Submit flow (shared by both entry points)
# ---------------------------------------------------------------------------

def offer_submit(
    pkg_dir: str | Path,
    pkg_name: str,
    version: str,
    release: str,
    commit_msg: str,
    mgarepo_root: str | Path,
    check_online: bool = True,
) -> Result:
    """Prompt the user to run mgarepo submit and optionally move to submitted/.

    When *check_online* is True the pkgsubmit.mageia.org status is consulted first.
    Returns a Result.
    """
    if check_online:
        already = is_already_submitted(pkg_name)
        if already is True:
            print(
                f"  {pkg_name} {version}-{release} already appears submitted "
                f"on pkgsubmit.mageia.org — skipping submit."
            )
            moved = move_to_submitted(pkg_dir, mgarepo_root, ask_user=True)
            return Result(
                pkg_name, "already_submitted",
                version, release, commit_msg,
                submitted=True, already_submitted=True, moved=moved,
            )
        if already is None:
            print("  Could not check pkgsubmit.mageia.org (network error) — proceeding to prompt.")

    resp = ask(f"\nRun mgarepo submit for {pkg_name} {version}-{release} now? [y/N/q]: ")
    if resp in ("q", "quit"):
        return Result(pkg_name, "quit")

    submitted = False
    if resp in ("y", "yes"):
        ok, out = mgarepo_submit(pkg_dir)
        if not ok:
            return Result.error_result(pkg_name, out, version, release)
        print("  mgarepo submit: OK")
        submitted = True
        move_to_submitted(pkg_dir, mgarepo_root, ask_user=False)
    else:
        move_to_submitted(pkg_dir, mgarepo_root, ask_user=True)

    return Result(
        pkg_name,
        "submitted" if submitted else "committed",
        version, release, commit_msg,
        submitted=submitted,
    )


# ---------------------------------------------------------------------------
# Per-package processing
# ---------------------------------------------------------------------------

def handle_missing_rpms(pkg_dir: str | Path, pkg_name: str) -> None:
    """Check built RPMs against the rpm database; offer to install any missing ones."""
    rpms_dir = Path(pkg_dir) / "RPMS"
    if not rpms_dir.exists():
        return

    missing = [
        rpm
        for rpm in rpms_dir.rglob("*.rpm")
        if not is_debug_package(rpm) and not is_rpm_installed(rpm)
    ]

    if not missing:
        print("  All RPMs are already installed.")
        return

    print(f"\nMissing RPMs for {pkg_name} ({len(missing)}):")
    for rpm in missing:
        print(f"  {rpm}")

    if not confirm("\nInstall missing RPMs via 'sudo urpmi'? [y/N]: "):
        print("  Skipping RPM installation. Note: sync/commit may fail without dependencies.")
        return

    rpm_args = " ".join(str(r) for r in missing)
    print(f"  Running: sudo urpmi {rpm_args}")
    _, err, rc = run_cmd(f"sudo urpmi {rpm_args}", cwd=pkg_dir, capture=False)
    if rc == 0:
        print(f"  ✓ Installed all missing RPMs for {pkg_name}")
    else:
        print(f"  ✗ Failed (rc={rc})")


def process_package(pkg_name: str, mgarepo_root: str | Path) -> Result:
    """Process a single package: check build, show diff, prompt for sync/commit."""
    pkg_dir = Path(mgarepo_root) / pkg_name
    if not pkg_dir.exists():
        return Result.error_result(pkg_name, f"Package directory not found: {pkg_dir}")

    spec_path = get_spec_path(pkg_dir)
    if not spec_path:
        return Result.error_result(pkg_name, f"No spec file found in {pkg_dir}/SPECS/")

    version, release = get_spec_version(spec_path)

    if not has_built_rpms(pkg_dir):
        return Result(
            pkg_name, "skip",
            version, release,
            reason="No built RPMs found (RPMS/ empty)",
        )

    print(f"\n{'=' * 60}")
    print(f"Package: {pkg_name}")
    print(f"Version: {version}-{release}")
    print(f"Directory: {pkg_dir}")
    print(f"{'=' * 60}")

    # Show svn diff
    diff = svn_diff(pkg_dir)
    print("\n--- svn diff ---")
    print(diff)

    # Offer to install any missing RPMs
    handle_missing_rpms(pkg_dir, pkg_name)

    commit_msg = f"updated to {version}"

    # If there are no changes, skip sync/commit and go straight to submit
    if diff.strip() in ("", "(no changes)"):
        print(f"\nNo changes for {pkg_name} {version}-{release} — skipping sync and commit.")
        return offer_submit(
            pkg_dir, pkg_name, version, release, commit_msg, mgarepo_root,
            check_online=True,
        )

    # Prompt user for sync + commit
    while True:
        resp = ask(f"\nSync and commit {pkg_name} {version}-{release}? [y/N/q]: ")
        if resp in ("y", "yes"):
            ok, out = mgarepo_sync(pkg_dir)
            if not ok:
                return Result.error_result(pkg_name, out, version, release)
            print("  mgarepo sync: OK")

            ok, out = mgarepo_commit(pkg_dir, commit_msg)
            if not ok:
                return Result.error_result(pkg_name, out, version, release)
            print(f"  mgarepo ci: OK (message: '{commit_msg}')")

            return offer_submit(
                pkg_dir, pkg_name, version, release, commit_msg, mgarepo_root,
                check_online=False,
            )
        if resp in ("n", "no", ""):
            return Result(pkg_name, "skipped", version, release, reason="User declined")
        if resp in ("q", "quit"):
            return Result(pkg_name, "quit")
        print("Please enter 'y', 'n', or 'q'")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def discover_packages(mgarepo_root: str | Path, only_built: bool = False) -> list[str]:
    """Return package names found under mgarepo_root."""
    pkgs = [
        d.name
        for d in Path(mgarepo_root).iterdir()
        if d.is_dir() and (d / "SPECS").exists()
    ]
    if only_built:
        pkgs = [p for p in pkgs if has_built_rpms(Path(mgarepo_root) / p)]
    return pkgs


def print_summary(results: list[Result]) -> None:
    """Print the summary table for all processed packages."""
    print(f"\n{'=' * 60}")
    print("SUMMARY")
    print(f"{'=' * 60}")
    for r in results:
        pkg_ver = f"{r.version}-{r.release}"
        if r.status == "committed":
            print(f"  ✓ {r.package} {pkg_ver} -> committed")
        elif r.status == "submitted":
            print(f"  ✓ {r.package} {pkg_ver} -> committed (submitted)")
        elif r.status == "already_submitted":
            tag = "moved" if r.moved else "not moved"
            print(f"  - {r.package} {pkg_ver} -> already submitted ({tag})")
        elif r.status == "skipped":
            print(f"  ⊘ {r.package} {pkg_ver} -> skipped ({r.reason})")
        elif r.status == "skip":
            print(f"  - {r.package} {pkg_ver} -> {r.reason}")
        elif r.status == "error":
            print(f"  ✗ {r.package} -> ERROR: {r.error}")
        elif r.status == "quit":
            print(f"  ⏹ {r.package} -> quit requested")

    committed = sum(1 for r in results if r.status in ("committed", "submitted"))
    print(f"\nTotal committed: {committed}/{len(results)}")


def main():
    parser = argparse.ArgumentParser(
        description="Sync and commit built Mageia RPM packages",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s python-stdnum rust-fd-find libpqxx
  %(prog)s --all
  %(prog)s --file packages.txt
        """,
    )
    parser.add_argument("packages", nargs="*", help="Package names to process")
    parser.add_argument("--all", action="store_true", help="Process all packages with built RPMs")
    parser.add_argument("--file", "-f", help="Read package list from file (one per line)")
    parser.add_argument(
        "--root",
        default="/home/joe/bench/git/agent-skills/mgarepo",
        help="Root directory containing package subdirectories",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without committing",
    )
    args = parser.parse_args()

    mgarepo_root = Path(args.root)
    if not mgarepo_root.exists():
        print(f"Error: mgarepo root not found: {mgarepo_root}", file=sys.stderr)
        sys.exit(1)

    # Determine package list
    if args.file:
        pkg_names = [
            line.strip()
            for line in Path(args.file).read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]

    elif args.packages:
        pkg_names = args.packages
    else:
        print("No packages specified. Auto-discovering packages with built RPMs...")
        pkg_names = discover_packages(mgarepo_root, only_built=True)
        if not pkg_names:
            print("No packages with built RPMs found.")
            sys.exit(0)
        print(f"Found {len(pkg_names)} package(s) with built RPMs: {', '.join(pkg_names)}")

    print(f"Processing {len(pkg_names)} package(s) from {mgarepo_root}")
    print(f"Mode: {'dry-run' if args.dry_run else 'interactive'}")

    if args.dry_run:
        for i, pkg_name in enumerate(pkg_names, 1):
            pkg_dir = mgarepo_root / pkg_name
            spec_path = get_spec_path(pkg_dir)
            if not spec_path:
                print(f"[{i}/{len(pkg_names)}] {pkg_name}: no spec file")
                continue
            version, release = get_spec_version(spec_path)
            if not has_built_rpms(pkg_dir):
                print(f"[{i}/{len(pkg_names)}] {pkg_name}: no built RPMs")
                continue
            diff = svn_diff(pkg_dir)
            if diff.strip() in ("", "(no changes)"):
                print(f"[{i}/{len(pkg_names)}] {pkg_name} {version}-{release}: no changes — would submit")
            else:
                print(f"[{i}/{len(pkg_names)}] {pkg_name} {version}-{release}: would sync+commit+submit")
        return

    results: list[Result] = []
    for i, pkg_name in enumerate(pkg_names, 1):
        print(f"\n[{i}/{len(pkg_names)}] Checking {pkg_name}...")
        result = process_package(pkg_name, mgarepo_root)
        results.append(result)

        if result.status == "quit":
            print("\nUser requested quit. Stopping.")
            break

    print_summary(results)


if __name__ == "__main__":
    main()
