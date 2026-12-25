#!/usr/bin/env python3
"""Warn-only ABI CRC checker for kernel builds.

Compares a build's exported-symbol CRCs (Module.symvers, or
vmlinux.symvers on Image-only builds) against:

  * the GKI ABI reference shipped in the kernel source itself
    (gki/aarch64/abi.stg or android/abi_gki_aarch64.* depending on KMI),
    with symbols listed in the sibling *.allowed_breaks file downgraded
    to notes instead of warnings, and
  * the previous release's CRC map for the same device entry.

Every other difference (CRC changed, symbol missing, symbol added vs the
previous release) is emitted as a GitHub Actions ::warning:: and written
in full to the report file. This script never fails `check` mode: a
broken vendor module should be visible in CI, not pass silently, but a
checker problem must never break a kernel build either.

Usage:
  check_abi.py convert <raw.xml|raw.stg> <out.tsv>
  check_abi.py check --label MODEL_OS --report REPORT.txt
                     [--candidate-symvers F] [--candidate-scope full|vmlinux]
                     [--gki-raw F [--gki-allowed-breaks F]
                      [--gki-filter-list F]...]
                     [--prev-symvers F]
                     [--save-candidate F]
"""

import argparse
import re
import sys
from pathlib import Path

WARN_CAP = 50


def parse_crc(token):
    try:
        return int(token, 0)
    except ValueError:
        return None


def parse_symvers(path):
    """Module.symvers: CRC <ws> symbol <ws> [namespace] <ws> module <ws> export."""
    crcs = {}
    for line in Path(path).read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\s+", line)
        if len(parts) < 2:
            continue
        crc = parse_crc(parts[0])
        if crc is not None and crc <= 0xFFFFFFFF:
            crcs[parts[1]] = crc
    return crcs



def parse_gki_raw(path):
    """Parse an upstream GKI ABI representation into {symbol: crc}.

    Handles both published formats:
      * libabigail XML (android12-5.10 / android13-5.15 and OnePlus ships):
        <elf-symbol name='X' ... is-defined='yes' crc='0x...'/>
      * STG text (android14-6.1 / android15-6.6 / android16-6.12):
        elf_symbol { name: "X" ... crc: 0x... }
    """
    text = Path(path).read_text(errors="replace")
    crcs = {}
    if "<elf-symbol" in text:
        for attrs in re.findall(r"<elf-symbol\s+([^>]*?)/?>", text):
            if "is-defined='no'" in attrs or 'is-defined="no"' in attrs:
                continue
            name = re.search(r"name='([^']+)'", attrs)
            crc = re.search(r"crc='(0x[0-9a-fA-F]+)'", attrs)
            if name and crc:
                crcs[name.group(1)] = int(crc.group(1), 16)
    elif "elf_symbol {" in text:
        for block in re.findall(r"elf_symbol \{([^}]*)\}", text, flags=re.S):
            name = re.search(r'name:\s*"([^"]+)"', block)
            crc = re.search(r"^\s*crc:\s*(0x[0-9a-fA-F]+)", block, flags=re.M)
            if name and crc:
                crcs[name.group(1)] = int(crc.group(1), 16)
    else:
        raise ValueError(f"unrecognized GKI ABI format in {path}")
    if not crcs:
        raise ValueError(f"no symbol CRCs found in {path}")
    return crcs


def parse_allowed_breaks(path):
    """Extract symbol names from a *.allowed_breaks file.

    These files are free-text stgdiff reports, e.g.:
        2 function symbol(s) removed
          'int __traceiter_foo(void*, struct bar*)'
    We pull the identifier out of every quoted span; type-change prose
    without a quoted symbol simply yields nothing for that entry.
    """
    text = Path(path).read_text(errors="replace")
    symbols = set()
    for span in re.findall(r"'([^']+)'", text):
        m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", span)
        if m:
            symbols.add(m.group(1))
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", span.strip()):
            symbols.add(span.strip())
    return symbols


def parse_symbol_list(path):
    """Parse an abi symbol-list file into a set of symbol names."""
    symbols = set()
    for line in Path(path).read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        for tok in line.split():
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tok):
                symbols.add(tok)
    return symbols


def convert_gki(raw_path, out_path):
    try:
        crcs = parse_gki_raw(raw_path)
    except ValueError as e:
        print(f"convert: {e}", file=sys.stderr)
        return 2
    lines = [f"{name}\t0x{crc:08x}" for name, crc in sorted(crcs.items())]
    Path(out_path).write_text("\n".join(lines) + "\n")
    print(f"convert: {len(crcs)} symbols -> {out_path}")
    return 0


def warn_diff(label, category, symbols, report, collector=None):
    """Detail lines for the log/report; the single ::warning:: annotation
    is emitted once by the caller (see summary in run_check)."""
    report.append(f"{category} ({len(symbols)}):")
    for sym in symbols:
        report.append(f"  {sym}")
    for sym in symbols[:WARN_CAP]:
        print(f"ABI[{label}] {category}: {sym}")
    if len(symbols) > WARN_CAP:
        print(f"ABI[{label}] {category}: ... and {len(symbols) - WARN_CAP} more (see abi-check report)")
    if collector is not None:
        collector.append((category, symbols))


def run_check(args):
    report = []
    candidate = {}
    source = "none"
    if args.candidate_symvers and Path(args.candidate_symvers).is_file():
        candidate = parse_symvers(args.candidate_symvers)
        source = "symvers"

    report.append(f"ABI check for {args.label}")
    report.append(f"candidate source: {source}, symbols: {len(candidate)}")
    if not candidate:
        msg = "no candidate symbol CRCs found (looked for Module.symvers / vmlinux.symvers)"
        report.append(f"GKI: skipped ({msg})")
        report.append("PREV: skipped (no candidate)")
        print(f"::warning::ABI[{args.label}] {msg}")
    else:
        if args.save_candidate:
            saved = [f"0x{crc:08x}\t{name}" for name, crc in sorted(candidate.items())]
            Path(args.save_candidate).write_text("\n".join(saved) + "\n")

        total_issues = 0
        compared = []
        gki_note = ""
        prev_note = ""
        issue_detail = []
        # --- vs kernel-source GKI ABI reference (changed/missing only) ---
        if args.gki_raw and Path(args.gki_raw).is_file():
            try:
                ref = parse_gki_raw(args.gki_raw)
                compared.append("GKI")
            except ValueError as e:
                report.append(f"GKI: skipped (reference unusable: {e})")
                gki_note = "GKI comparison skipped (reference unusable)"
                ref = {}
            # Filter lists (base/generic + oplus) scope checks
            # against the generic AOSP reference (gki/aarch64/abi.stg): those
            # CRCs describe the AOSP GKI config build, so a vendor-config
            # build legitimately differs on most symbols outside the lists
            # (thousands of false "changed"). Against a vendor-generated
            # reference (android/abi_gki_aarch64.*) the CRCs describe the
            # vendor build itself, so CRC-changed is checked against the
            # FULL reference there (issue #323: stock modules import those
            # CRCs even for symbols missing from the vendor lists).
            full_ref = ref
            filt_ref = ref
            if args.gki_filter_list:
                wanted = set()
                for lp in args.gki_filter_list:
                    if Path(lp).is_file():
                        wanted |= parse_symbol_list(lp)
                if wanted:
                    before = len(ref)
                    filt_ref = {s: c for s, c in ref.items() if s in wanted}
                    report.append(f"GKI filter lists restricted reference {before} -> {len(filt_ref)} symbols (crc-changed scope: {args.gki_changed_scope})")
            allowed = set()
            if args.gki_allowed_breaks and Path(args.gki_allowed_breaks).is_file():
                allowed = parse_allowed_breaks(args.gki_allowed_breaks)
            if args.gki_changed_scope == "full":
                changed_ref = full_ref
            elif args.gki_changed_scope == "filtered":
                changed_ref = filt_ref
            else:  # "none": reference CRCs are not normative for this tree
                changed_ref = {}
                gki_note = "GKI crc-changed skipped (generic reference not normative for this tree)"
                report.append(f"GKI crc-changed: skipped ({gki_note})")
            changed = sorted(s for s in changed_ref if s in candidate and candidate[s] != changed_ref[s])
            missing = sorted(s for s in filt_ref if s not in candidate)
            sup_changed = [s for s in changed if s in allowed]
            sup_missing = [s for s in missing if s in allowed]
            warn_changed = [s for s in changed if s not in allowed]
            warn_missing = [s for s in missing if s not in allowed]
            if args.candidate_scope == "vmlinux":
                # Candidate contains vmlinux exports only: symbols exported
                # by modules are legitimately absent, so missing is not a
                # breakage signal. Keep it in the report, don't warn.
                sup_missing = sorted(set(sup_missing) | set(warn_missing))
                warn_missing = []
            report.append(
                f"GKI ref: {Path(args.gki_raw).name}, symbols: {len(full_ref)} (filtered: {len(filt_ref)}), scope={args.candidate_scope}, crc-changed-scope={args.gki_changed_scope}, "
                f"missing: {len(missing)} (not warned: {len(sup_missing)}), "
                f"crc-changed: {len(changed)} (allowed-breaks: {len(sup_changed)})"
            )
            if sup_missing or sup_changed:
                report.append(f"GKI allowed-breaks suppressed ({len(sup_missing) + len(sup_changed)}):")
                for sym in sorted(sup_missing + sup_changed):
                    report.append(f"  {sym}")
            if warn_missing:
                warn_diff(args.label, "GKI missing", warn_missing, report, issue_detail)
            if warn_changed:
                warn_diff(args.label, "GKI crc-changed", warn_changed, report, issue_detail)
            total_issues += len(warn_missing) + len(warn_changed)
        else:
            report.append("GKI: skipped (no abi.stg/abi_gki_aarch64.* found in kernel source)")
            gki_note = "GKI comparison skipped (no reference)"

        # --- vs previous release (warn on ALL changes) ---
        if args.prev_symvers and Path(args.prev_symvers).is_file():
            prev = parse_symvers(args.prev_symvers)
            if not prev:
                msg = "previous-release baseline contained no valid 32-bit CRCs (pre-fix nm-address artifact); skipping prev comparison (self-heals next release)"
                report.append(f"PREV: skipped ({msg})")
                prev_note = "previous-release comparison skipped (invalid pre-fix baseline)"
            else:
                compared.append("previous release")
                changed = sorted(s for s in prev if s in candidate and candidate[s] != prev[s])
                missing = sorted(s for s in prev if s not in candidate)
                added = sorted(s for s in candidate if s not in prev)
                report.append(f"PREV release: symbols: {len(prev)}, crc-changed: {len(changed)}, missing: {len(missing)}, added: {len(added)}")
                if changed:
                    warn_diff(args.label, "PREV crc-changed", changed, report, issue_detail)
                if missing:
                    warn_diff(args.label, "PREV missing", missing, report, issue_detail)
                if added:
                    warn_diff(args.label, "PREV added", added, report, issue_detail)
                total_issues += len(changed) + len(missing) + len(added)
        else:
            report.append("PREV: skipped (no previous-release symvers for this entry)")
            prev_note = "previous-release comparison skipped (no baseline)"

        # Single summary annotation per leg: what was compared, plus any
        # skipped comparisons folded in, so logs stay trackable.
        vs = "/".join(compared)
        notes = "; ".join(n for n in (gki_note, prev_note) if n)
        tail = f"; {notes}" if notes else ""
        if total_issues:
            detail = ""
            if issue_detail:
                parts = []
                for cat, syms in issue_detail:
                    shown = ", ".join(syms[:10])
                    if len(syms) > 10:
                        shown += f", ... (+{len(syms) - 10} more)"
                    parts.append(f"{cat}: {shown}")
                detail = " (" + "; ".join(parts) + ")"
            print(f"::warning::ABI[{args.label}] {total_issues} ABI change(s)" + (f" vs {vs}" if vs else "") + f" - see abi-check report{detail}{tail}")
        else:
            print(f"::notice::ABI[{args.label}] clean" + (f" vs {vs}" if vs else "") + f" ({len(candidate)} symbols checked){tail}")

    if args.report:
        Path(args.report).write_text("\n".join(report) + "\n")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)

    p_conv = sub.add_parser("convert", help="convert upstream GKI ABI xml/stg to symbol-CRC TSV")
    p_conv.add_argument("raw")
    p_conv.add_argument("out")

    p_check = sub.add_parser("check", help="warn-only CRC comparison (always exits 0)")
    p_check.add_argument("--label", required=True)
    p_check.add_argument("--report")
    p_check.add_argument("--candidate-symvers")
    p_check.add_argument("--candidate-scope", choices=["full", "vmlinux"], default="full",
                         help="full = candidate includes module exports; vmlinux = vmlinux exports only (GKI missing not warned)")
    p_check.add_argument("--gki-raw")
    p_check.add_argument("--gki-allowed-breaks")
    p_check.add_argument("--gki-filter-list", action="append", default=[],
                         help="symbol-list file(s); restrict GKI reference to listed symbols (repeatable)")
    p_check.add_argument("--gki-changed-scope", choices=["full", "filtered", "none"], default="full",
                         help="full = CRC-changed vs full reference (vendor-generated android/abi_gki_aarch64.*); filtered = CRC-changed vs filter-list union only; none = skip CRC-changed (generic gki/aarch64/abi.stg on trees whose stock CRCs do not follow the generic ABI, e.g. MTK BSP)")
    p_check.add_argument("--prev-symvers")
    p_check.add_argument("--save-candidate")

    args = parser.parse_args()
    if args.mode == "convert":
        return convert_gki(args.raw, args.out)
    return run_check(args)


if __name__ == "__main__":
    sys.exit(main())
