#!/usr/bin/env python3
"""Generate device configs (configs/*.json) from devices.yml.

devices.yml is the single source of truth for configs only.
Manifests (manifests/*.xml) are NOT generated - keep editing them directly.

Modes:
  python3 scripts/generate_devices.py            # devices.yml -> configs/*.json
  python3 scripts/generate_devices.py --check    # verify configs/ matches devices.yml
  python3 scripts/generate_devices.py --import   # rebuild devices.yml from configs/ (use --force to overwrite)

Requires PyYAML (pip install pyyaml). Build workflows do not run this script;
generated JSON files are committed and consumed by CI exactly as before.
"""

import argparse
import collections
import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required: pip install pyyaml")

REPO_ROOT = Path(__file__).resolve().parent.parent

# Field schema: ONE entry per config JSON key, in emission order.
# To add a new feature flag: add ONE line here (position = JSON key order,
# type "bool" for boolean flags) + its default value in devices.yml. Done.
#   identity=True  -> per-device field, not layered from defaults
#   type="bool"    -> coerced to a real boolean in generated JSON
#   type="blacklist" -> special: resolved from blacklist_profiles (see render_config)
SCHEMA = {
    "model": {"identity": True},
    "soc": {"identity": True},
    "branch": {"identity": True},
    "manifest": {"identity": True},
    "android_version": {"identity": True},
    "kernel_version": {"identity": True},
    "os_version": {"identity": True},
    "lto": {},
    "zyc_compiler": {},
    "c_compiler": {},
    "rust_compiler": {},
    "bindgen": {},
    "rust_build": {"type": "bool"},
    "disk_cleanup": {"type": "bool"},
    "hmbird": {"type": "bool"},
    "susfs": {"type": "bool"},
    "opt": {"type": "optgroup"},
    "ds": {"type": "bool"},
    "bbg": {"type": "bool"},
    "bbr": {"type": "bool"},
    "bbr3": {"type": "bool"},
    "ttl": {"type": "bool"},
    "ip_set": {"type": "bool"},
    "unicode": {"type": "bool"},
    "ntsync": {"type": "bool"},
    "sdp900ma": {"type": "bool"},
    "plc": {"type": "bool"},
    "usbadb_gate": {"type": "bool"},
    "adios": {"type": "bool"},
    "usba": {"type": "bool"},
    "blacklist_modules": {"type": "blacklist"},
    "uname": {},
}
CONFIG_ORDER = list(SCHEMA)
IDENTITY_FIELDS = [n for n, sp in SCHEMA.items() if sp.get("identity")]
CONFIGURED_FIELDS = [n for n, sp in SCHEMA.items()
                     if not sp.get("identity") and sp.get("type") != "blacklist"]
BOOL_FIELDS = {n for n, sp in SCHEMA.items() if sp.get("type") == "bool"}

# opt (type "optgroup"): optimisation patch groups in the workflow OP_OPT
# step, each independently toggleable. A plain bool at any layer means
# "all groups on/off"; an object deep-merges over lower layers per subkey.
# Uniform results collapse back to a bool in generated JSON, so devices
# that never use the object form keep "opt": true/false unchanged.
# Groups are listed in first-appearance order in the OP_OPT step; patches
# are grouped by category there and applied in OPT_FIELDS order (Sultan
# groups last, as before). Within a group the original relative order is
# kept: the cpufreq patches share drivers/cpufreq/cpufreq.c, so their
# order matters; every other patch touches a file no other patch touches.
OPT_FIELDS = [
    "lib",              # optimized_mem_operations, memcmp, clear_page, int_sqrt ...
    "vm",               # cache pressure, wakeup/gc/freeze timeouts, wakelocks, hot buddy
    "net",              # force_tcp_nodelay, increase_sk_mem_packets
    "fs",               # f2fs congestion/fsync blocks, ext4 commit age
    "cpufreq",          # min-freq scaling limits, cpu scan order, s2idle, unlikely-wrap
    "misc",             # reduce_pci_pme_wakeups (leftovers)
    "silence",          # silence_*_logspam
    "schedutil",        # Sultan schedutil
    "fair",             # Sultan fair (+ PELT)
    "force_schedutil",  # cpufreq force-schedutil
    "rcu_unbound",      # Sultan RCU unbound workqueues
    "kernfs_stackbuf",  # Sultan kernfs on-stack write buffer
]

HEADER = """\
# devices.yml - SINGLE SOURCE OF TRUTH for device configs (configs/*.json).
#
# Workflow: edit this file, then run:  python3 scripts/generate_devices.py
# Generated outputs (committed; CI reads these exactly as before):
#   configs/{a14,a15,a16,a17}/*.json
#
# Manifests are NOT generated. Edit manifests/*.xml directly as before;
# each device entry's `manifest:` field is just the filename to reference.
#
# Layering for config fields (later layers win):
#   defaults -> kmi_defaults[<android>-<kernel>] -> branch_defaults[<branch>]
#     -> device blacklist_profile -> device overrides
##
# opt: a boolean (all optimisation groups on/off) or an object with
# per-group booleans, e.g.  opt: {fair: false, kernfs_stackbuf: false}
# Valid subkeys: lib, vm, net, fs, cpufreq, misc, silence, schedutil,
# fair, force_schedutil, rcu_unbound, kernfs_stackbuf. Objects
# deep-merge over lower layers
# (missing subkeys inherit); a uniform result is emitted as true/false.
#
# Emergency hand-edit of a generated JSON still builds fine (CI reads JSON),
# but the next generation overwrites it. After such an edit, resync this file
# with:  python3 scripts/generate_devices.py --import --force
#
# Remote builds (OnePlus-Remote-Action-Build): configs are mirrored to its
# `devices` branch whenever this file changes generated output.
"""


def majority(values):
    """Most common value; ties broken by smallest JSON rendering (deterministic)."""
    counts = collections.Counter(json.dumps(v, sort_keys=True) for v in values)
    best_key = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    for v in values:
        if json.dumps(v, sort_keys=True) == best_key:
            return v
    return None


def s(value):
    return value if isinstance(value, str) else str(value)


def as_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


def validate_opt_value(value, where):
    """opt must be a bool or an object over OPT_FIELDS; fail loudly otherwise"""
    if isinstance(value, bool):
        return
    if isinstance(value, dict):
        unknown = sorted(set(value) - set(OPT_FIELDS))
        if unknown:
            sys.exit(f"{where}: opt uses unknown subkey(s) {unknown}; valid subkeys: {OPT_FIELDS}")
        return
    sys.exit(f"{where}: opt must be a boolean or an object, got {type(value).__name__}: {value!r}")


def opt_config(layers):
    """Effective opt value from layer dicts (later wins, objects deep-merge)."""
    cur = {}
    for layer in layers:
        if not layer or "opt" not in layer:
            continue
        value = layer["opt"]
        if isinstance(value, bool):
            cur = {f: value for f in OPT_FIELDS}
        elif isinstance(value, dict):
            for key in OPT_FIELDS:
                if key in value:
                    cur[key] = as_bool(value[key])
        else:
            validate_opt_value(value, "opt")  # exits with a message
    for f in OPT_FIELDS:
        cur.setdefault(f, True)
    if all(cur.values()):
        return True
    if not any(cur.values()):
        return False
    return {f: cur[f] for f in OPT_FIELDS}


def kmi_key(android_version, kernel_version):
    return f"{s(android_version)}-{s(kernel_version)}"


def load_configs(root):
    return [(p, json.loads(p.read_text())) for p in sorted(root.glob("configs/*/*.json"))]


def blacklist_profile_name(count, max_count, socs):
    if count == max_count:
        return "common"
    if len(socs) == 1:
        return next(iter(socs))
    if all(x.startswith("dimensity") for x in socs):
        return "dimensity" + "-".join(x[len("dimensity"):] for x in sorted(socs))
    return "-".join(sorted(socs))


def build_devices_data(root):
    configs = load_configs(root)
    if not configs:
        sys.exit("no configs found under configs/")
    for path, cfg in configs:
        extra, missing = set(cfg) - set(CONFIG_ORDER), set(CONFIG_ORDER) - set(cfg)
        if extra or missing:
            sys.exit(f"{path}: fields do not match SCHEMA (extra={sorted(extra)}, missing={sorted(missing)}); "
                     "add/remove the field in SCHEMA in this script first")

    # Blacklist module lists shared by many devices become named profiles.
    bl_counts = collections.Counter(c["blacklist_modules"] for _, c in configs)
    max_bl = max(bl_counts.values())
    bl_profiles = {}
    blacklist_profiles = {}
    # Deterministic order (count desc, then the string itself) so that the
    # profile that keeps a contested base name does not depend on the order
    # configs happen to be scanned in.
    for string, count in sorted(bl_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if count < 2:
            continue
        socs = {c["soc"] for _, c in configs if c["blacklist_modules"] == string}
        base_name = blacklist_profile_name(count, max_bl, socs)
        # Base names are NOT guaranteed unique: every list tied for the
        # highest count derives "common", and distinct lists used by the
        # same SoC set derive the same SoC-based name. Suffix collisions
        # ("common-2", "canoe-2", ...) instead of overwriting, so every
        # list stays reachable under its own profile name.
        name = base_name
        suffix = 2
        while name in blacklist_profiles:
            name = f"{base_name}-{suffix}"
            suffix += 1
        bl_profiles[string] = name
        blacklist_profiles[name] = string

    # Layer 1: global defaults (uniform, or >=75% majority across all devices).
    defaults = {}
    for field in CONFIGURED_FIELDS:
        values = [c[field] for _, c in configs]
        maj = majority(values)
        if values.count(maj) / len(values) >= 0.75:
            defaults[field] = maj
    defaults["blacklist_profile"] = "common"

    # Layer 2: per-KMI defaults (majority within each android-kernel group).
    kmi_groups = collections.defaultdict(list)
    for _, c in configs:
        kmi_groups[kmi_key(c["android_version"], c["kernel_version"])].append(c)
    kmi_defaults = {}
    for key in sorted(kmi_groups):
        layer = {}
        for field in CONFIGURED_FIELDS:
            maj = majority([c[field] for c in kmi_groups[key]])
            if field not in defaults or defaults[field] != maj:
                layer[field] = maj
        if layer:
            kmi_defaults[key] = layer

    def inherited(cfg, branch_layer=None):
        merged = dict(defaults)
        merged.update(kmi_defaults.get(kmi_key(cfg["android_version"], cfg["kernel_version"]), {}))
        if branch_layer:
            merged.update(branch_layer)
        return merged

    # Layer 3: per-branch defaults (branch groups of >=2, majority within branch).
    branch_groups = collections.defaultdict(list)
    for _, c in configs:
        branch_groups[c["branch"]].append(c)
    branch_defaults = {}
    for branch in sorted(branch_groups):
        group = branch_groups[branch]
        if len(group) < 2:
            continue
        layer = {}
        for field in CONFIGURED_FIELDS:
            maj = majority([c[field] for c in group])
            inh_maj = majority([inherited(c).get(field) for c in group])
            if maj != inh_maj:
                layer[field] = maj
        bl_values = {c["blacklist_modules"] for c in group}
        if len(bl_values) == 1:
            pname = bl_profiles.get(next(iter(bl_values)))
            if pname and pname != "common":
                layer["blacklist_profile"] = pname
        if layer:
            branch_defaults[branch] = layer

    # Device entries: identity fields + device-level blacklist profile + overrides.
    devices = []
    for _, cfg in sorted(configs, key=lambda pc: (pc[1]["os_version"], pc[1]["model"])):
        entry = {f: cfg[f] for f in IDENTITY_FIELDS}
        layer = branch_defaults.get(cfg["branch"], {})
        bl_name = bl_profiles.get(cfg["blacklist_modules"])
        if bl_name and "blacklist_profile" not in layer and bl_name != "common":
            entry["blacklist_profile"] = bl_name
        merged = inherited(cfg, branch_layer=layer)
        overrides = {}
        for field in CONFIGURED_FIELDS:
            if cfg[field] != merged.get(field):
                overrides[field] = cfg[field]
        if not bl_name:
            overrides["blacklist_modules"] = cfg["blacklist_modules"]
        if overrides:
            entry["overrides"] = overrides
        devices.append(entry)

    data = {
        "defaults": defaults,
        "kmi_defaults": kmi_defaults,
        "branch_defaults": branch_defaults,
        "blacklist_profiles": blacklist_profiles,
        "devices": devices,
    }

    # Round-trip guard: --import must be lossless for blacklist_modules.
    # The layering above can in principle point a device at the wrong
    # profile (e.g. a losing name collision), which would silently
    # regenerate that device with another list's modules. Resolve every
    # device through render_config here and fail BEFORE devices.yml is
    # written if any device would come back with a different list.
    # Keyed by the full identity tuple: model alone is not unique (the
    # same model can appear in several OS dirs with different lists).
    originals = {tuple(c[f] for f in IDENTITY_FIELDS): c["blacklist_modules"]
                 for _, c in configs}
    mismatches = []
    for entry in devices:
        expected = originals[tuple(entry[f] for f in IDENTITY_FIELDS)]
        try:
            resolved = render_config(entry, data)["blacklist_modules"]
        except KeyError as exc:
            resolved = f"<missing blacklist profile: {exc}>"
        if resolved != expected:
            mismatches.append(
                f"{entry['os_version']}/{entry['model']}: expected {expected!r}, "
                f"import would resolve to {resolved!r}")
    if mismatches:
        sys.exit("--import would be lossy for blacklist_modules; "
                 "refusing to overwrite devices.yml:\n  " + "\n  ".join(mismatches))
    return data


def dump_devices_yml(root, data):
    text = yaml.dump(data, sort_keys=False, width=10 ** 6,
                     allow_unicode=False, default_flow_style=False)
    (root / "devices.yml").write_bytes((HEADER + "\n" + text).encode("utf-8"))  # bytes: LF guaranteed on every OS


def render_config(entry, data):
    layers = [data.get("defaults") or {}]
    layers.append((data.get("kmi_defaults") or {}).get(
        kmi_key(entry["android_version"], entry["kernel_version"]), {}))
    layers.append((data.get("branch_defaults") or {}).get(s(entry["branch"]), {}))
    layers.append(entry.get("overrides") or {})
    merged = dict(layers[0])
    for layer in layers[1:]:
        merged.update(layer)
    if entry.get("blacklist_profile"):
        merged["blacklist_profile"] = entry["blacklist_profile"]
    opt_value = opt_config(layers)

    profiles = data.get("blacklist_profiles") or {}
    cfg = {}
    for field in CONFIG_ORDER:
        if field in IDENTITY_FIELDS:
            cfg[field] = s(entry[field])
        elif field == "blacklist_modules":
            cfg[field] = merged.get("blacklist_modules") or profiles[merged.get("blacklist_profile", "common")]
        elif field == "opt":
            cfg[field] = opt_value
        elif field in BOOL_FIELDS:
            cfg[field] = as_bool(merged[field])
        else:
            cfg[field] = s(merged[field])
    return cfg


def generate(root, data, check=False):
    problems = []
    for entry in data["devices"]:
        cfg_text = json.dumps(render_config(entry, data), indent=2) + "\n"
        cfg_path = root / "configs" / s(entry["os_version"]).lower() / f"{s(entry['model'])}.json"
        if check:
            if not cfg_path.exists() or cfg_path.read_text() != cfg_text:
                problems.append(f"config differs: {cfg_path.relative_to(root)}")
        else:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_bytes(cfg_text.encode("utf-8"))  # bytes: LF guaranteed on every OS
    return problems


def main():
    parser = argparse.ArgumentParser(description="Generate configs/*.json from devices.yml")
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--import", action="store_true", dest="do_import",
                        help="rebuild devices.yml from existing configs/")
    parser.add_argument("--force", action="store_true", help="allow --import to overwrite devices.yml")
    parser.add_argument("--check", action="store_true", help="verify configs/ matches devices.yml")
    args = parser.parse_args()
    root = args.root.resolve()

    if args.do_import:
        target = root / "devices.yml"
        if target.exists() and not args.force:
            sys.exit("devices.yml already exists; use --force to overwrite")
        dump_devices_yml(root, build_devices_data(root))
        print(f"wrote {target}")
        return

    devices_path = root / "devices.yml"
    if not devices_path.exists():
        sys.exit(f"{devices_path} not found; run with --import first")
    data = yaml.safe_load(devices_path.read_text())
    unknown = set()
    layers = [data.get("defaults") or {}]
    layers += list((data.get("kmi_defaults") or {}).values())
    layers += list((data.get("branch_defaults") or {}).values())
    layers += [e.get("overrides") or {} for e in data.get("devices", [])]
    for layer in layers:
        unknown |= set(layer) - set(CONFIG_ORDER) - {"blacklist_profile"}
    if unknown:
        sys.exit(f"devices.yml uses field(s) not in SCHEMA: {sorted(unknown)}; "
                 "add them to SCHEMA in this script first")
    for layer in layers:
        if "opt" in layer:
            validate_opt_value(layer["opt"], "devices.yml")
    for entry in data.get("devices", []):
        available = set(data.get("defaults") or {})
        available |= set((data.get("kmi_defaults") or {}).get(
            kmi_key(entry["android_version"], entry["kernel_version"]), {}))
        available |= set((data.get("branch_defaults") or {}).get(s(entry["branch"]), {}))
        available |= set(entry.get("overrides") or {})
        missing = [f for f in CONFIGURED_FIELDS if f not in available]
        if missing:
            sys.exit(f"device {entry.get('model')}: no value for field(s) {missing} in devices.yml; "
                     "add to defaults/kmi_defaults/branch_defaults/overrides")
    problems = generate(root, data, check=args.check)
    if args.check:
        if problems:
            print(f"CHECK FAILED ({len(problems)}):")
            for problem in problems[:20]:
                print("  " + problem)
            sys.exit(1)
        print(f"check OK: {len(data['devices'])} configs match devices.yml")
    else:
        print(f"generated configs for {len(data['devices'])} devices")


if __name__ == "__main__":
    main()
