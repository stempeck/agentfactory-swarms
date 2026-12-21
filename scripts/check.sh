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

# What ships is what git tracks, so formulas are listed by git, not found on
# disk. Outside a checkout there is no such list, and nothing can pass.
if [ "$(git rev-parse --show-toplevel 2>/dev/null)" != "$(pwd -P)" ]; then
	echo "FAIL: $(pwd -P) is not the top of a git checkout"
	exit 1
fi
formulas=$(git -c core.quotePath=false ls-files -- '*.formula.toml') || problem "git ls-files could not list the formulas"

while IFS= read -r f; do
	case "$f" in
	'') ;;
	# A formula below the top level is ignored by `af plugin install`, so it
	# would never ship. Only the top level counts.
	*/*) problem "$f is below the top level, where af plugin install never looks" ;;
	*)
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
	;;
	esac
done <<EOF
$formulas
EOF

# Each skill's name must match its directory, or Claude Code lists it under a
# name nobody typed.
for d in $(find skills -mindepth 1 -maxdepth 1 -type d | sort); do
	n=$(basename "$d")
	[ -f "$d/SKILL.md" ] || { problem "$d has no SKILL.md"; continue; }
	got=$(sed -nE 's/^name:[[:space:]]*(.*)$/\1/p' "$d/SKILL.md" | head -n 1)
	[ "$got" = "$n" ] || problem "skills/$n/SKILL.md says name: $got"
done

# Every review skill must share the same checklist mechanics: Phase 0, the
# seven gates and Phase 6's check. Only the angle may differ, so a fix to one
# gate must reach all. Phase 6's block is indented inside a list item.
reference='' first=''
for d in $(find skills -mindepth 1 -maxdepth 1 -type d -name 'review-*' | sort); do
	n=$(basename "$d")
	sum=$(awk '/^### (Phase 0|Phase 6|GATE [0-9])/ { on = 1; fences = 0 }
		on && /^ *```/ { fences++; print; if (fences == 2) on = 0; next }
		on' "$d/SKILL.md" | sed "s/$n/review-NAME/g" | cksum)
	if [ -z "$reference" ]; then
		reference=$sum first=$n
	elif [ "$sum" != "$reference" ]; then
		problem "$n: its Phase 0, Phase 6 or gates differ from $first"
	fi
done

# swarm-review weighs every angle, so its Gate 1 list and its Phase 1 table
# must name exactly the review skills there are.
swarm=skills/swarm-review/SKILL.md
angles=$(find skills -mindepth 1 -maxdepth 1 -type d -name 'review-*' | sed 's@^skills/@@' | sort)
listed=$(sed -nE 's/^for A in ([a-z ]+); do$/\1/p' "$swarm" | head -n 1 | tr ' ' '\n' | sed '/^$/d; s/^/review-/' | sort)
table=$(sed -nE 's/^\| (review-[a-z]+) \|.*/\1/p' "$swarm" | sort -u)
for a in $(printf '%s\n' "$angles"); do
	printf '%s\n' "$listed" | grep -qx "$a" || problem "$a is not in swarm-review's Gate 1 list"
	printf '%s\n' "$table" | grep -qx "$a" || problem "$a is not in swarm-review's Phase 1 table"
done
for a in $(printf '%s\n' "$listed"); do
	printf '%s\n' "$angles" | grep -qx "$a" || problem "swarm-review's Gate 1 list names $a, which has no skill"
done
for a in $(printf '%s\n' "$table"); do
	printf '%s\n' "$angles" | grep -qx "$a" || problem "swarm-review's Phase 1 table names $a, which has no skill"
done

# swarm-review repeats the review skills' target parser and branch resolver.
# The lines between its "shared with swarm-review" markers must stay identical.
shared() { awk '/# shared with swarm-review: begin/ { on = 1 } on; /# shared with swarm-review: end/ { on = 0 }' "$1"; }
ours=$(shared "$swarm")
{ [ -n "$ours" ] && [ -n "$first" ] && [ "$ours" = "$(shared "skills/$first/SKILL.md")" ]; } || problem "swarm-review: its shared Phase 0 lines differ from ${first:-the review skills}"

[ "$fail" = 0 ] && echo "check passed" || exit 1
