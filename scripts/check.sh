#!/bin/sh
# Checks this repository against the agentfactory formula-plugin contract and
# keeps the review skills consistent. Exits non-zero on the first run with any
# problem, and names every problem it finds.
#
# Formula files are not parsed here: `af plugin list` reports parse errors, and
# collisions with agents a factory already has, before anything is installed.
set -u
cd "$(dirname "$0")/.." || exit 2
fail=0
problem() { echo "FAIL: $*"; fail=1; }

# A formula below the top level is ignored by `af plugin install`, so it would
# never ship. Only the top level counts.
for f in $(find . -mindepth 2 -name '*.formula.toml' -not -path './.git/*'); do
	problem "$f is below the top level, where af plugin install never looks"
done

for f in $(find . -maxdepth 1 -name '*.formula.toml' | sort); do
	f=${f#./}
	name=${f%.formula.toml}
	printf '%s' "$name" | grep -Eq '^[a-zA-Z][a-zA-Z0-9_-]*$' || problem "$f: \"$name\" is not a valid agent name"
	case "$name" in manager|supervisor|autonomous) problem "$f: \"$name\" is a built-in agentfactory identity" ;; esac
	declared=$(sed -nE 's/^formula[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$f" | head -n 1)
	[ "$declared" = "$name" ] || problem "$f: formula = \"$declared\", but it must equal the file name, \"$name\""
	# A formula plugin cannot install skills, so a formula that needs one is
	# refused in any factory that lacks it. Formulas here carry their own steps.
	if grep -Eq '^skills[[:space:]]*=[[:space:]]*\[[[:space:]]*"' "$f"; then
		problem "$f declares skills; formula plugins cannot install them"
	fi
done

# Each skill's name must match its directory, or Claude Code lists it under a
# name nobody typed.
for d in $(find skills -mindepth 1 -maxdepth 1 -type d | sort); do
	n=$(basename "$d")
	[ -f "$d/SKILL.md" ] || { problem "$d has no SKILL.md"; continue; }
	got=$(sed -nE 's/^name:[[:space:]]*(.*)$/\1/p' "$d/SKILL.md" | head -n 1)
	[ "$got" = "$n" ] || problem "skills/$n/SKILL.md says name: $got"
done

# Every review skill must share the same checklist mechanics: Phase 0 and the
# seven gates. Only the angle may differ, so a fix to one gate must reach all.
reference=
for d in $(find skills -mindepth 1 -maxdepth 1 -type d -name 'review-*' | sort); do
	n=$(basename "$d")
	sum=$(awk '/^### (Phase 0|GATE [0-9])/ { on = 1; fences = 0 }
		on && /^```/ { fences++; print; if (fences == 2) on = 0; next }
		on' "$d/SKILL.md" | sed "s/$n/review-NAME/g" | cksum)
	if [ -z "$reference" ]; then
		reference=$sum first=$n
	elif [ "$sum" != "$reference" ]; then
		problem "$n: its Phase 0 or gates differ from $first"
	fi
done

[ "$fail" = 0 ] && echo "check passed" || exit 1
