#!/bin/bash
# Pre-6.12 Kbuild preprocesses every exporting source a second time for genksyms,
# which ccache cannot cache. This replays the stored CRC output when the command,
# the source, every header in the object's .cmd deps and autoconf.h are unchanged.
#   eval "$(gkcache.sh enable <.config>)"   in the kernel source root, before make
#   gkcache.sh <object> <source> <genksyms command>
# Ported from Bouteillepleine/OnePlus-BakaSu_NMS .github/scripts/gkcache.sh.
# Wild tweak: count no-key bypasses as 'b' (vs cold-cache misses 'm').
set -u

if [ "$1" = enable ]; then
  mk=scripts/Makefile.build
  grep -q '^CONFIG_MODVERSIONS=y' "$2" && ! grep -q '^CONFIG_GENDWARFKSYMS=y' "$2" || exit 0
  [ "$(grep -c '^cmd_gensymtypes_c[[:space:]]*=' "$mk")" = 1 ] || exit 0
  sed -i 's/^cmd_gensymtypes_c\([[:space:]]*\)=/nms_gk_orig_c\1=/' "$mk"
  cat >> "$mk" <<'EOF'

ifneq ($(NMS_GKCACHE),)
cmd_gensymtypes_c = $(if $(1),$(call nms_gk_orig_c,$(1),$(2)),$(NMS_GKCACHE) $@ $< '$(call escsq,$(call nms_gk_orig_c,$(1),$(2)))')
else
cmd_gensymtypes_c = $(call nms_gk_orig_c,$(1),$(2))
endif
EOF
  dir=$CCACHE_DIR/nms-gk stats=$RUNNER_TEMP/gk-stats
  salt=$( { clang --version; find scripts/genksyms -type f | sort | xargs cat; } | sha256sum | cut -c1-16)
  : > "$stats"
  echo "genksyms cache: on, $(find "$dir" -type f 2>/dev/null | wc -l) entries restored" >&2
  printf 'export NMS_GKCACHE=%q NMS_GK_DIR=%q NMS_GK_STATS=%q NMS_GK_SALT=%q\n' "$(realpath "$0")" "$dir" "$stats" "$salt"
  exit 0
fi

obj=$1 src=$2 cmd=$3
dir=${NMS_GK_DIR:?}
stats=${NMS_GK_STATS:-/dev/null}
cmdf="$(dirname "$obj")/.$(basename "$obj").cmd"

deps=$(sed -n '/^deps_/,/^$/{/^deps_/d;/wildcard/d;s/^[[:space:]]*//;s/[[:space:]]*\\$//;/^$/d;p}' "$cmdf" 2>/dev/null)
key=
if [ -n "$deps" ]; then
  # shellcheck disable=SC2086
  key=$(set -o pipefail
        { printf '%s\n' "${NMS_GK_SALT:-}" "$cmd"
          sha256sum -- "$src" include/generated/autoconf.h $deps; } 2>/dev/null | sha256sum) || key=
  key=${key%% *}
fi

f=$dir/${key:0:2}/$key
if [ -n "$key" ] && [ -f "$f" ]; then
  touch "$f"
  printf h >> "$stats"
  exec cat "$f"
fi

if [ -z "$key" ]; then
  printf b >> "$stats"
  exec sh -c "$cmd"
fi
printf m >> "$stats"
mkdir -p "${f%/*}"
tmp=$(mktemp "$f.XXXXXX")
# genksyms succeeds on the cut input of a killed clang: store the output only when both passed.
bash -c "$cmd"'
st=("${PIPESTATUS[@]}"); [[ "${st[*]}" =~ ^0(\ 0)*$ ]] && : > "$0"; exit "${st[-1]}"' "$tmp.ok" > "$tmp"
rc=$?
cat "$tmp"
if [ "$rc" -eq 0 ] && [ -e "$tmp.ok" ]; then mv -f "$tmp" "$f"; else rm -f "$tmp"; fi
rm -f "$tmp.ok"
exit "$rc"
