#!/usr/bin/env python3
"""Runs every shell block the review skills contain, in every shell that is present.

The gates are the part of each skill that may not depend on the reviewer's honesty, so
each one is driven with a good case that must pass and with the shortcuts it exists to
stop, which must fail. Everything runs offline in throwaway git repositories, with small
stand-ins for `gh` and `af`.

Usage: python3 tests/run.py [shell ...]    (default: bash, /bin/bash, zsh where present)
"""
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS = os.path.join(os.path.dirname(HERE), "skills")
ANGLES = "intent correctness failure ripple tests security design compat operations merge performance fixes".split()
REPO = "acme/shop"
PR = "7"

# `gh` answers for one open pull request whose head is $STUB_HEAD and which closes issue 3.
GH_STUB = r"""#!/bin/sh
jq_arg=; prev=
for a in "$@"; do [ "$prev" = --jq ] && jq_arg=$a; prev=$a; done
case "$1 $2" in
"repo view") echo acme/shop ;;
"pr view")
	if [ "$jq_arg" = .headRefOid ]; then echo "$STUB_HEAD"; exit 0; fi
	printf '{"state":"OPEN","title":"Add a thing","body":"desc","url":"u","headRefName":"feat","headRefOid":"%s","baseRefName":"main","mergeable":"MERGEABLE","closingIssuesReferences":[{"number":3}],"comments":[],"reviews":[]}\n' "$STUB_HEAD" ;;
"issue view") printf 'Issue 3\nThe thing must be added.\n' ;;
"pr list") echo '[]' ;;
*) echo "gh stub: unexpected $*" >&2; exit 1 ;;
esac
"""

AF_STUB = """#!/bin/sh
case "$1" in
agents) echo '[{"name":"review-intent","running":true},{"name":"manager","running":true}]' ;;
mail) echo '[{"id":"m1","from":"review-intent","subject":"WORK_DONE: x","body":"b"},{"id":"m2","from":"manager","subject":"hi"}]' ;;
esac
"""


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def blocks(skill):
    """The first bash block of each phase and gate, keyed 'Phase 0', 'GATE 3' and so on."""
    text = read(os.path.join(SKILLS, skill, "SKILL.md"))
    found = {}
    for m in re.finditer(r"^### (Phase \d|GATE \d)[^\n]*\n(.*?)(?=^### |\Z)", text, re.S | re.M):
        code = re.findall(r"```bash\n(.*?)```", m.group(2), re.S)
        if code:
            found[m.group(1)] = re.sub(r"^   ", "", code[0], flags=re.M)
    return found


class Suite:
    def __init__(self, shell, label):
        self.shell, self.label = shell, label
        self.checks, self.failures = 0, []
        self.base = tempfile.mkdtemp(prefix="swarm-tests-")
        self.bin = os.path.join(self.base, "bin")
        for name, body in (("gh", GH_STUB), ("af", AF_STUB)):
            write(os.path.join(self.bin, name), body)
            os.chmod(os.path.join(self.bin, name), 0o755)
        self.root = self.make_repos()
        self.head = self.git("rev-parse", "origin/feat")
        self.env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], STUB_HEAD=self.head)

    def git(self, *args, cwd=None):
        return subprocess.run(("git",) + args, cwd=cwd or self.root, check=True, capture_output=True, text=True).stdout.strip()

    def make_repos(self):
        origin, root = os.path.join(self.base, "origin"), os.path.join(self.base, "work")
        def sh(cmd, cwd):
            subprocess.run(cmd, shell=True, cwd=cwd, check=True, capture_output=True)
        os.makedirs(origin)
        sh('git init -q -b main . && git config user.email t@example.com && git config user.name t'
           ' && mkdir -p src docs/img "sp ace" && echo 1 > src/a.py && echo x > docs/img/p.txt'
           ' && git add . && git commit -qm base && git checkout -qb feat && echo 2 > src/a.py'
           ' && echo y > docs/img/p.txt && echo z > docs/img/q.txt && echo s > "sp ace/f.txt"'
           ' && git add . && git commit -qm "Add a thing (#3)" && git update-ref refs/pull/7/head HEAD'
           ' && git checkout -q main', origin)
        sh("git clone -q origin work && git -C work remote set-head origin main", self.base)
        return root

    def run(self, code):
        p = subprocess.run([self.shell, "-c", code], cwd=self.root, capture_output=True, text=True, env=self.env)
        return p.returncode, (p.stdout + p.stderr).strip()

    def expect(self, name, result, should_pass):
        self.checks += 1
        if (result[0] == 0) != should_pass:
            self.failures.append("%s: %s: expected %s, got exit %d: %s" % (
                self.label, name, "pass" if should_pass else "fail", result[0], result[1][-300:]))

    def env_value(self, skill, key):
        return self.run('. todos/%s/target.env; printf %%s "$%s"' % (skill, key))[1]

    def freeze(self, skill, target):
        return self.run(blocks(skill)["Phase 0"].replace("<target>", target))


def freezing(s):
    """Phase 0 resolves every target form, and Gate 0 refuses until the request is known."""
    for skill in ("review-ripple", "rapid-review"):
        gate = blocks(skill)["GATE 0"]
        for target in (PR, "acme/shop#7", "https://github.com/acme/shop/pull/7/files"):
            s.freeze(skill, target)
            s.expect("%s freezes pull request %s" % (skill, target), (0 if s.env_value(skill, "HEAD_SHA") == s.head and s.env_value(skill, "REPO") == REPO else 1, target), True)
            s.expect("%s gate 0 for pull request %s" % (skill, target), s.run(gate), True)
            if skill == "review-ripple":
                saved = read(os.path.join(s.root, "todos", skill, "request.md"))
                s.expect("the linked issue becomes the request: " + target, (0 if "The thing must be added." in saved else 1, saved), True)
        s.freeze(skill, "feat")
        s.expect(skill + " freezes a branch", (0 if s.env_value(skill, "HEAD_SHA") == s.head else 1, ""), True)
        s.freeze(skill, "no-such-branch")
        s.expect(skill + " gate 0 for a branch that does not exist", s.run(gate), False)
    skill = "review-ripple"
    w = os.path.join(s.root, "todos", skill)
    for attempt in range(3):
        write(w + "/judge-1.md", "Score: 9/10\n")
        write(w + "/request.md", "an old request")
        s.freeze(skill, "feat")
        leftover = [f for f in ("judge-1.md", "request.md") if os.path.exists(os.path.join(w, f))]
        s.expect("a restart in the same second leaves nothing behind, try %d" % (attempt + 1), (1 if leftover else 0, str(leftover)), True)
    s.expect("a branch has no request yet", s.run(blocks(skill)["GATE 0"]), False)
    moved = blocks(skill)["Phase 6"]
    for target in (PR, "feat"):
        s.freeze(skill, target)
        s.expect("target unchanged: " + target, (0 if "target unchanged" in s.run(moved)[1] else 1, ""), True)
    s.git("--git-dir", os.path.join(s.base, "origin", ".git"), "update-ref", "refs/heads/feat", s.git("rev-parse", "origin/main"))
    s.expect("target moved: feat", (0 if "target is now" in s.run(moved)[1] else 1, ""), True)


def review_gates(s, skill):
    b = blocks(skill)
    w = os.path.join(s.root, "todos", skill)
    gate = lambda i: s.run(b["GATE %d" % i])
    name = lambda text: "%s %s" % (skill, text)
    s.freeze(skill, "feat")
    s.expect(name("gate 0 without a request"), gate(0), False)
    write(w + "/request.md", "Add the thing.")
    s.expect(name("gate 0"), gate(0), True)
    s.expect(name("gate 1 without expectations"), gate(1), False)
    write(w + "/expect.md", "- x\n")
    s.expect(name("gate 1"), gate(1), True)

    s.expect(name("gate 2 without a list"), gate(2), False)
    write(w + "/list.md", "| a | `src/a.py:1` | OPEN | |\n| b | `docs/img/p.txt` | OPEN | |\n| c | `sp ace/f.txt` | OPEN | |\n")
    s.expect(name("gate 2 misses a file beside a listed one"), gate(2), False)
    write(w + "/list.md", "| a | `src/a.py:1` | OPEN | |\n| d | `docs/img/` | NONE | images |\n| c | `sp ace/f.txt` | OPEN | |\n")
    s.expect(name("gate 2 with a folder row"), gate(2), True)

    s.expect(name("gate 3 without hunts"), gate(3), False)
    for h in ("a", "b", "self"):
        write("%s/hunt-%s.md" % (w, h), "x")
    write(w + "/findings.md", "F1 | OPEN | src/a.py:1 | bad | \n")
    s.expect(name("gate 3 with open rows"), gate(3), False)
    write(w + "/list.md", read(w + "/list.md").replace("OPEN", "OK"))
    s.expect(name("gate 3"), gate(3), True)

    s.expect(name("gate 4 with an open finding"), gate(4), False)
    os.rename(w + "/findings.md", w + "/findings.moved")
    s.expect(name("gate 4 without findings.md"), gate(4), False)
    os.rename(w + "/findings.moved", w + "/findings.md")
    write(w + "/findings.md", "F1 | REPRODUCED | src/a.py:1 | bad | proof/F1.log\n\nF2 | TRACED | x | y | nothing to run\n")
    s.expect(name("gate 4 without a proof log"), gate(4), False)
    write(w + "/proof/F1.log", "HEAD\nboom\n")
    s.expect(name("gate 4 without a control"), gate(4), False)
    write(w + "/proof/F1.log", "HEAD\nboom\nCONTROL on base\nfine\n")
    s.expect(name("gate 4"), gate(4), True)
    for bad in ("F1 | DROPPED | x | y | \n", "F1 | PROVED | x | y | z\n"):
        write(w + "/findings.md", bad)
        s.expect(name("gate 4 refuses " + bad.strip()), gate(4), False)
    write(w + "/findings.md", "NONE\n")
    s.expect(name("gate 4 with nothing found"), gate(4), True)
    settled = "F1 | REPRODUCED | a | b | proof/F1.log\nF12 | TRACED | a | b | read\nF3 | DROPPED | a | b | same before\n"
    write(w + "/findings.md", "- " + settled)
    s.expect(name("gate 4 with a finding in the wrong format"), gate(4), False)
    write(w + "/findings.md", settled + "F4 | OUTSIDE | a | b | another question\n")
    s.expect(name("gate 4 with every status"), gate(4), True)

    table = "\n\n| # | Severity | Finding | Where | Proof |\n|---|---|---|---|---|\n"
    report = lambda verdict, rows: write(w + "/report.md", "Verdict: " + verdict + table + rows)
    def judge(n, score):
        stamp = s.run("grep -E '^(Verdict:|[|])' %s/report.md | cksum" % w)[1]
        write("%s/judge-%d.md" % (w, n), "Missing: x\nStrongest objection: y\nJudged: %s\nScore: %d/10\n" % (stamp, score))
    good = "| F1 | Should fix | x | y | z |\n| F12 | Consider | x | y | z |\n"
    cases = [
        ("gate 5 without a judge", "Approve", good, None, False),
        ("gate 5 with a 9", "Approve", good, (1, 9), True),
        ("gate 5 approving a Blocker", "Approve", good.replace("Should fix", "Blocker"), (1, 9), False),
        ("gate 5 approving a bold Blocker", "Approve", good.replace("Should fix", "**Blocker**"), (1, 9), False),
        ("gate 5 with a Blocker and Request changes", "Request changes", good.replace("Should fix", "Blocker"), (1, 9), True),
        ("gate 5 with F1 left out and F12 present", "Approve", "| F12 | Consider | x | y | z |\n", (1, 9), False),
        ("gate 5 with findings sharing a row", "Approve", "| F1, F12 | Should fix | x | y | z |\n", (1, 9), True),
        ("gate 5 with two verdict lines", "Approve", good + "\nVerdict: Request changes\n", (1, 9), False),
        ("gate 5 with a 7", "Approve", good, (1, 7), False),
        ("gate 5 giving up after one round", "Incomplete", good, (1, 7), False),
        ("gate 5 with a 10 in round 2", "Approve", good, (2, 10), True),
        ("gate 5 approving after three rounds below 8", "Approve", good, (3, 6), False),
        ("gate 5 Incomplete after three rounds below 8", "Incomplete", good, None, True),
        ("gate 5 with a made-up verdict", "Looks fine", good, (3, 9), False),
    ]
    for label, verdict, rows, judging, should_pass in cases:
        report(verdict, rows)
        if judging:
            judge(*judging)
        s.expect(name(label), gate(5), should_pass)
    first_column = "| Blocker | Wipes data | a.py:1 | Reproduced |\n"
    write(w + "/report.md", "Verdict: Approve\n\n| Severity | Finding | Where | Proof |\n|---|---|---|---|\n" + first_column)
    write(w + "/findings.md", "NONE\n")
    judge(3, 9)
    s.expect(name("gate 5 approving a Blocker in the first column"), gate(5), False)
    write(w + "/findings.md", settled)
    report("Request changes", good)
    judge(3, 9)
    s.expect(name("gate 5 before a rewrite"), gate(5), True)
    report("Approve", good)
    s.expect(name("gate 5 after the judged verdict was rewritten"), gate(5), False)
    report("Approve", good)
    judge(3, 9)
    s.expect(name("gate 5 final"), gate(5), True)
    with open(w + "/report.md", "a") as f:
        f.write("\nwording fixed\n")
    s.expect(name("gate 5 after a wording fix"), gate(5), True)

    s.expect(name("gate 6 with copies left"), gate(6), False)
    shutil.rmtree(w + "/copies")
    report("Approve", "| None | | | | |\n")
    s.expect(name("gate 6 after the report changed past gate 5"), gate(6), False)
    report("Approve", good)
    with open(w + "/report.md", "a") as f:
        f.write("\nwording fixed\n")
    s.expect(name("gate 6"), gate(6), True)
    s.git("checkout", "-q", "--detach", "origin/feat")
    s.expect(name("gate 6 after the checkout moved"), gate(6), False)
    s.git("checkout", "-q", "main")
    status = s.git("status", "--porcelain")
    s.expect(name("leaves the project clean"), (1 if status else 0, status), True)


def rapid_review_gates(s):
    skill = "rapid-review"
    b = blocks(skill)
    w = os.path.join(s.root, "todos", skill)
    gate = lambda i: s.run(b["GATE %d" % i])
    s.freeze(skill, "feat")
    s.expect("rapid-review gate 0", gate(0), True)
    plan = lambda send, drop=None: "".join(
        "| review-%s | %s | why |\n" % (a, "SEND" if a in send else "SKIP") for a in ANGLES if a != drop)
    s.expect("rapid-review gate 1 without plans", gate(1), False)
    write(w + "/plan-a.md", plan({"intent", "tests"}))
    s.expect("rapid-review gate 1 with one chooser", gate(1), False)
    write(w + "/plan-b.md", plan({"intent", "merge"}, "security"))
    s.expect("rapid-review gate 1 with an angle unanswered", gate(1), False)
    write(w + "/plan-b.md", plan({"intent", "merge"}).replace("| review-fixes | SKIP | why |", "| review-fixes | SKIP |  |"))
    s.expect("rapid-review gate 1 with a skip without evidence", gate(1), False)
    write(w + "/plan-b.md", plan({"intent", "merge"}))
    s.expect("rapid-review gate 1", gate(1), True)

    s.expect("rapid-review gate 2 with nothing written", gate(2), False)
    write(w + "/report.md", "review-intent review-tests")
    s.expect("rapid-review gate 2, plan missing an angle", gate(2), False)
    write(w + "/report.md", "review-intent review-tests review-merge")
    s.expect("rapid-review gate 2, plan", gate(2), True)
    write(w + "/sent.md", "| review-intent | SENT | |\n| review-tests | SENT | |\n")
    s.expect("rapid-review gate 2 ignoring the second chooser", gate(2), False)
    write(w + "/sent.md", "| review-intent | SENT | |\n| review-tests | SENT | |\n| review-merge | MISSING | |\n")
    s.expect("rapid-review gate 2", gate(2), True)

    s.expect("rapid-review gate 3 with reviewers still out", gate(3), False)
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | MISSING | |\n")
    s.expect("rapid-review gate 3 without reports", gate(3), False)
    child = lambda angle, verdict, rows="| None | | |\n": write(
        "%s/reports/review-%s.md" % (w, angle), "Verdict: %s\n\n| # | Severity | Finding |\n|---|---|---|\n%s" % (verdict, rows))
    child("intent", "Approve")
    child("tests", "Request changes", "| F1, F2 | Blocker | x |\n| F12 | Consider | x |\n")
    s.expect("rapid-review gate 3", gate(3), True)

    combined = lambda verdict, lines: write(w + "/report.md", "Verdict: %s\nreview-intent review-tests\n%s" % (verdict, lines))
    every = "review-tests F1\nreview-tests F2\nreview-tests F12\n"
    combined("Incomplete", every)
    s.expect("rapid-review gate 4 softening Request changes", gate(4), False)
    write(w + "/report.md", "Verdict: Request changes\n" + every)
    s.expect("rapid-review gate 4 leaving a reviewer out", gate(4), False)
    combined("Request changes", "review-tests F2\nreview-tests F12\n")
    s.expect("rapid-review gate 4 leaving a finding out", gate(4), False)
    combined("Request changes", every)
    s.expect("rapid-review gate 4", gate(4), True)
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n")
    child("tests", "Approve", "| F1 | Blocker | x |\n")
    combined("Approve", "review-tests F1")
    s.expect("rapid-review gate 4 approving a Blocker", gate(4), False)
    write(w + "/reports/review-tests.md", "Verdict: Approve\n\n| Severity | Finding |\n|---|---|\n| Blocker | x |\n")
    s.expect("rapid-review gate 4 approving a Blocker in the first column", gate(4), False)
    child("tests", "Approve", "| F1 | Blocker | x |\n")
    combined("Request changes", "review-tests F1")
    s.expect("rapid-review gate 4, a Blocker outweighs Approve", gate(4), True)
    child("tests", "Approve", "| F1 | Consider | x |\n")
    combined("Approve", "review-tests F1")
    s.expect("rapid-review gate 4 clean approval", gate(4), True)
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | MISSING | |\n")
    s.expect("rapid-review gate 4 approving with an angle missing", gate(4), False)

    text = read(os.path.join(SKILLS, skill, "SKILL.md"))
    roster = re.search(r"Run `(af agents list.*?)` and save", text).group(1)
    out = s.run(roster)
    s.expect("rapid-review roster one-liner", (0 if out[1] == "review-intent running=true" else 1, out[1]), True)
    out = s.run(b["Phase 3"])
    s.expect("rapid-review wake block", (0 if out[1] == "m1 review-intent WORK_DONE: x\nreview-intent running=true" else 1, out[1]), True)


def job(shell, part):
    s = Suite(shell, "[%s] %s" % (shell, part))
    try:
        if part == "freeze":
            freezing(s)
        elif part == "rapid-review":
            rapid_review_gates(s)
        else:
            review_gates(s, part)
    except Exception as e:
        s.checks += 1
        s.failures.append("%s: crashed: %r" % (s.label, e))
    if not s.failures:
        shutil.rmtree(s.base, ignore_errors=True)
    return s


def main():
    shells = sys.argv[1:] or [sh for sh in ("bash", "/bin/bash", "zsh") if shutil.which(sh)]
    seen, unique = set(), []
    for sh in shells:
        real = os.path.realpath(shutil.which(sh) or sh)
        if real not in seen:
            seen.add(real)
            unique.append(sh)
    parts = ["freeze", "rapid-review"] + ["review-" + a for a in ANGLES]
    jobs = [(sh, p) for sh in unique for p in parts]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2)) as pool:
        results = list(pool.map(lambda j: job(*j), jobs))
    failed = 0
    for sh in unique:
        mine = [r for r in results if r.shell == sh]
        checks = sum(r.checks for r in mine)
        failures = [f for r in mine for f in r.failures]
        failed += len(failures)
        print("%s: %d checks, %d failed" % (sh, checks, len(failures)))
        for f in failures:
            print("  " + f)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
