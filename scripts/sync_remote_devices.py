#!/usr/bin/env python3
"""Mirror generated configs to the OnePlus-Remote-Action-Build `devices` branch.

Usage (from this repo's root, after regenerating configs):
  python3 scripts/sync_remote_devices.py --remote-devices /path/to/remote-clone
  python3 scripts/sync_remote_devices.py --remote-devices /path/to/remote-clone --dry-run

The remote clone must be checked out on its `devices` branch (configs only;
manifests/actions always come from Wild main at build time). This script
copies configs/**/*.json byte-for-byte and reports added/removed/changed
files. It does not update the remote README device table - if you added or
removed a device, update that table manually before committing there.
"""

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def collect(configs_dir):
    return {p.relative_to(configs_dir): p.read_bytes()
            for p in sorted(configs_dir.glob("*/*.json"))}


def show(title, paths):
    print(f"{title} ({len(paths)}):")
    for path in paths[:50]:
        print(f"  {path}")
    if len(paths) > 50:
        print(f"  ... and {len(paths) - 50} more")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remote-devices", type=Path, required=True,
                        help="path to a clone of OnePlus-Remote-Action-Build on its devices branch")
    parser.add_argument("--dry-run", action="store_true", help="report differences without writing")
    args = parser.parse_args()

    src_dir = REPO_ROOT / "configs"
    dst_dir = args.remote_devices.resolve() / "configs"
    if not dst_dir.is_dir():
        sys.exit(f"error: {dst_dir} not found - is --remote-devices pointing at a devices-branch clone?")
    if dst_dir.resolve() == src_dir.resolve():
        sys.exit("error: --remote-devices points at this repo; nothing to sync")

    src = collect(src_dir)
    dst = collect(dst_dir)
    added = sorted(set(src) - set(dst))
    removed = sorted(set(dst) - set(src))
    changed = sorted(p for p in set(src) & set(dst) if src[p] != dst[p])

    show("added", added)
    show("removed", removed)
    show("changed", changed)
    if not (added or removed or changed):
        print("already in sync: no differences")
        return

    if args.dry_run:
        print("dry-run: no files written")
        return

    for rel in added + changed:
        target = dst_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(src[rel])
    for rel in removed:
        (dst_dir / rel).unlink()
    print(f"synced {len(added)} added, {len(changed)} changed, {len(removed)} removed")
    print("next: review, commit and push in the remote clone; update its README device table if devices were added/removed")


if __name__ == "__main__":
    main()
