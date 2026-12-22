#!/usr/bin/env python3
"""Runs each skill's Phase 0 and gates, the first shell block under each heading, in every shell that is present,
and the in-place and post commands written inline in its prose. Later blocks under a heading, such as Phase 6's
process cleanup, are not run.

The gates are the part of each skill that may not depend on the reviewer's honesty, so
each one is driven with a good case that must pass and with the shortcuts it exists to
stop, which must fail. A case that must fail also names the message that proves it failed
for its own reason. Everything runs offline in throwaway git repositories, with small
stand-ins for `gh` and `af`.

Usage: python3 tests/run.py [shell ...]    (default: bash, /bin/bash, zsh where present)
"""
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TOP = os.path.dirname(HERE)
SKILLS = os.path.join(TOP, "skills")
REPO = "acme/shop"
PR = "7"

# `gh` knows one repository, acme/shop, with one open pull request, 7, whose head is $STUB_HEAD
# and which closes the issue at $STUB_ISSUE_URL. Any other repository is unknown, as on GitHub.
# `repo view` answers $STUB_CURRENT, `pr list` prints $STUB_OPEN_PRS cut to --limit, and every
# call is appended to $STUB_LOG. `api` with `--input` is a post: it adds one to the count in
# $STUB_POSTS and answers as GitHub does, or with $STUB_API_FAIL as an HTTP 422, or, with
# $STUB_API_LOST, with nothing at all (accepted, but the answer never arrived), or, with
# $STUB_API_ODD, with that text and success. Any other `api` call lists $STUB_REVIEWS.
GH_STUB = r"""#!/bin/sh
[ -n "$STUB_LOG" ] && echo "gh $*" >> "$STUB_LOG"
jq_arg=; repo=; limit=30; prev=
for a in "$@"; do
	case "$prev" in --jq|-q) jq_arg=$a ;; --repo|-R) repo=$a ;; --limit|-L) limit=$a ;; esac
	case "$a" in --repo=*) repo=${a#--repo=} ;; --limit=*) limit=${a#--limit=} ;; esac
	prev=$a
done
cur=${STUB_CURRENT:-acme/shop}
known() { [ "${repo:-$cur}" = acme/shop ] || { echo "GraphQL: Could not resolve to a Repository with the name '${repo:-$cur}'." >&2; exit 1; }; }
issue=${STUB_ISSUE_URL:-https://github.com/acme/shop/issues/3}
case "$1 $2" in
"repo view") echo "$cur" ;;
"pr view")
	known; [ "$3" = 7 ] || { echo "no pull requests found for branch \"$3\"" >&2; exit 1; }
	if [ "$jq_arg" = .headRefOid ]; then echo "$STUB_HEAD"; exit 0; fi
	printf '{"state":"OPEN","title":"Add a thing","body":"desc","url":"https://github.com/acme/shop/pull/7","headRefName":"feat","headRefOid":"%s","baseRefName":"main","mergeable":"MERGEABLE","closingIssuesReferences":[{"number":3,"url":"%s"}],"comments":[],"reviews":[]}\n' "$STUB_HEAD" "$issue" ;;
"issue view")
	case "$3" in
	https://github.com/*/issues/[0-9]*) printf 'Issue %s\nThe thing must be added.\n' "$3" ;;
	*) known; printf 'Issue %s of %s\nThe thing must be added.\n' "$3" "${repo:-$cur}" ;;
	esac ;;
"pr list") known; printf '%s\n' "${STUB_OPEN_PRS:-[]}" | jq -c ".[:$limit]" ;;
"api "*)
	case " $* " in
	*" --input "*)
		n=$(( $(cat "$STUB_POSTS" 2>/dev/null || echo 0) + 1 )); [ -n "$STUB_POSTS" ] && echo "$n" > "$STUB_POSTS"
		[ -n "$STUB_API_LOST" ] && exit 1
		if [ -n "$STUB_API_FAIL" ]; then printf '%s\n' "$STUB_API_FAIL"; echo "gh: Validation Failed (HTTP 422)" >&2; exit 1; fi
		if [ -n "$STUB_API_ODD" ]; then printf '%s\n' "$STUB_API_ODD"; exit 0; fi
		printf '{"html_url":"https://github.com/acme/shop/pull/7#pullrequestreview-%s","id":%s,"commit_id":"%s"}\n' "$n" "$n" "$STUB_HEAD" ;;
	*) if [ -n "$jq_arg" ]; then printf '%s\n' "${STUB_REVIEWS:-[]}" | jq -r "$jq_arg"; else printf '%s\n' "${STUB_REVIEWS:-[]}"; fi ;;
	esac ;;
*) echo "gh stub: unexpected $*" >&2; exit 1 ;;
esac
"""

AF_STUB = """#!/bin/sh
case "$1" in
agents) echo '[{"name":"review-intent","running":true},{"name":"manager","running":true}]' ;;
mail) echo '[{"id":"m1","from":"review-intent","subject":"WORK_DONE: x","body":"b"},{"id":"m2","from":"manager","subject":"hi"}]' ;;
esac
"""

# One row per file the fixture's pull request changes, as a reviewer would list them.
ROWS = {
    "src/a.py": "`src/a.py:1`", "docs/img/p.txt": "`docs/img/p.txt`", "docs/img/q.txt": "`docs/img/q.txt:1`",
    "sp ace/f.txt": "`sp ace/f.txt`", "Dockerfile": "`Dockerfile:1`", "Dockerfile.dev": "`Dockerfile.dev:1`",
    "pkg/mod.py": "`pkg/mod.py:1`", "pkg/mod.pyi": "`pkg/mod.pyi`", "docs/café.md": "`docs/café.md`",
}
SKIP_REASON = "`git grep -n Widget` found nothing; `git grep -n main` found src/a.py"

# What the blocks, the stubs, the fixture and check.sh run, linked into a directory of the suite's own,
# so the blocks' PATH holds nothing of the contributor's. A tool missing here fails loudly. Never gh or af.
TOOLS = ("git jq sh awk sed grep cut sort uniq wc tail head cat mv cp rm ln mkdir rmdir date dirname basename "
         "find cksum tr ls touch chmod env xargs expr sleep tee printf").split()
# Variables that could let a stray call authenticate, reach the factory, or run the contributor's startup files.
DROPPED = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_CONFIG_DIR",
           "BASH_ENV", "ENV", "ZDOTDIR"}


def angles(skills=SKILLS):
    """Every review angle, from the skill directories, so a new angle is tested without being listed here."""
    return sorted(d[len("review-"):] for d in os.listdir(skills)
                  if d.startswith("review-") and os.path.isdir(os.path.join(skills, d)))


ANGLES = angles()


def noexec_preflight():
    """None if files in the temp dir can run, else the message to stop with: the stubs live there."""
    d = tempfile.mkdtemp(prefix="swarm-preflight-")
    try:
        probe = os.path.join(d, "probe")
        write(probe, "#!/bin/sh\nexit 0\n")
        os.chmod(probe, 0o755)
        try:
            subprocess.run([probe], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            return "temp dir is noexec: set TMPDIR to a directory that allows running files (now %s)" % tempfile.gettempdir()
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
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


def open_prs(n, files=0, changed=None):
    """`gh pr list --json number,headRefName,files,changedFiles` output for n open pull requests."""
    return json.dumps([{"number": 100 + i, "headRefName": "b%d" % i, "files": [{"path": "f%d" % j} for j in range(files)],
                        "changedFiles": files if changed is None else changed} for i in range(n)])


class Checks:
    def __init__(self, shell, label):
        self.shell, self.label = shell, label
        self.checks, self.failures = 0, []

    def expect(self, name, result, should_pass, says=()):
        """A must-fail case passes only with every `says` text in its output, so it cannot pass for another reason."""
        self.checks += 1
        says = (says,) if isinstance(says, str) else says
        out = result[1] + "\n"
        missing = [m for m in says if m not in out]
        if (result[0] == 0) != should_pass or missing:
            self.failures.append("%s: %s: expected %s%s, got exit %d: %s" % (
                self.label, name, "pass" if should_pass else "fail",
                " saying %r" % missing[0].strip() if missing else "", result[0], result[1][-300:]))


class Suite(Checks):
    def __init__(self, shell, label):
        Checks.__init__(self, shell, label)
        self.base = tempfile.mkdtemp(prefix="swarm-tests-")

    def setup(self):
        """Stubs, tools, one environment for the fixture, the harness's git and the blocks, then the fixture."""
        self.bin, self.tools = os.path.join(self.base, "bin"), os.path.join(self.base, "tools")
        self.log = os.path.join(self.base, "gh.log")
        for name, body in (("gh", GH_STUB), ("af", AF_STUB)):
            write(os.path.join(self.bin, name), body)
            os.chmod(os.path.join(self.bin, name), 0o755)
        os.makedirs(self.tools)
        for tool in TOOLS:
            found = shutil.which(tool)
            if found:
                os.symlink(found, os.path.join(self.tools, tool))
        self.exe = shutil.which(self.shell) or self.shell
        home = os.path.join(self.base, "home")
        os.makedirs(os.path.join(home, "gh-config"))
        self.env = {k: v for k, v in os.environ.items() if not (k in DROPPED or k.startswith(("GIT_", "AF_")))}
        self.env.update(PATH=self.bin + os.pathsep + self.tools, HOME=home, GH_CONFIG_DIR=os.path.join(home, "gh-config"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", STUB_LOG=self.log)
        stubs = [os.path.join(self.bin, "gh"), os.path.join(self.bin, "af")]
        found = subprocess.run([self.exe, "-c", "command -v gh; command -v af"], cwd=self.base, capture_output=True,
                               text=True, env=self.env).stdout.split()
        if found != stubs or not all(os.access(p, os.X_OK) for p in stubs):
            raise RuntimeError("%s: gh and af resolve to %s, not the stubs %s" % (self.shell, found, stubs))
        self.root = self.make_repos()
        self.head = self.git("rev-parse", "origin/feat")
        self.env["STUB_HEAD"] = self.head

    def git(self, *args, cwd=None):
        return subprocess.run(("git",) + args, cwd=cwd or self.root, check=True, capture_output=True, text=True,
                              env=self.env).stdout.strip()

    def sh(self, cmd, cwd):
        subprocess.run(cmd, shell=True, cwd=cwd, check=True, capture_output=True, env=self.env)

    def make_repos(self):
        origin, root = os.path.join(self.base, "origin"), os.path.join(self.base, "work")
        os.makedirs(origin)
        self.sh('git init -q -b main . && git config user.email t@example.com && git config user.name t'
                ' && mkdir -p src docs/img "sp ace" && echo 1 > src/a.py && echo x > docs/img/p.txt'
                ' && git add . && git commit -qm base'
                ' && git checkout -qb side && echo s > side.txt && git add . && git commit -qm side && git checkout -q main'
                ' && git checkout -qb feat && echo 2 > src/a.py && echo y > docs/img/p.txt && echo z > docs/img/q.txt'
                ' && echo s > "sp ace/f.txt" && echo d > Dockerfile && echo e > Dockerfile.dev && mkdir pkg'
                ' && echo m > pkg/mod.py && echo i > pkg/mod.pyi && echo c > "docs/café.md"'
                ' && git add . && git commit -qm "Add a thing (#3)" && git update-ref refs/pull/7/head HEAD'
                ' && git checkout -q main', origin)
        # In work: a local `side` with one commit that was never pushed, a local-only `topic`, and
        # https://github.com/acme/shop pointing at origin, so a fetch from the PR's URL stays offline.
        self.sh("git clone -q origin work && git -C work remote set-head origin main", self.base)
        self.sh('git config user.email t@example.com && git config user.name t'
                ' && git config "url.%s.insteadOf" https://github.com/acme/shop'
                ' && git checkout -qb side origin/side && echo unpushed >> side.txt && git commit -qam unpushed'
                ' && git checkout -qb topic main && echo t > topic.txt && git add . && git commit -qm topic'
                ' && git checkout -q main' % origin, root)
        return root

    def fork_layout(self):
        """upstream is acme/shop: its main moved on after the fork, and it holds pull/7/head. origin is a
        fork with a stale main. The checkout reaches upstream only through the PR's own URL."""
        up, fork, work = (os.path.join(self.base, n) for n in ("upstream", "fork", "work-fork"))
        os.makedirs(up)
        self.sh("git init -q -b main . && git config user.email t@example.com && git config user.name t"
                " && mkdir src && echo 1 > src/a.py && git add . && git commit -qm base", up)
        self.sh("git clone -q --bare upstream fork", self.base)
        self.sh("echo up > UP.txt && git add . && git commit -qm other && git checkout -qb pr && echo 2 > src/a.py"
                " && git commit -qam pr && git update-ref refs/pull/7/head HEAD && git checkout -q main", up)
        self.sh("git clone -q fork work-fork && git -C work-fork remote set-head origin main", self.base)
        self.sh('git config user.email t@example.com && git config user.name t'
                ' && git config "url.%s.insteadOf" https://github.com/acme/shop && git fetch -q ../upstream pr'
                ' && git push -q origin FETCH_HEAD:refs/heads/pr && rm -f .git/FETCH_HEAD' % up, work)
        return work, self.git("rev-parse", "pr", cwd=up), self.git("rev-parse", "main", cwd=up), up

    def run(self, code, cwd=None, **extra):
        p = subprocess.run([self.exe, "-c", code], cwd=cwd or self.root, capture_output=True,
                           encoding="utf-8", errors="replace", env=dict(self.env, **extra))
        return p.returncode, (p.stdout + p.stderr).strip()

    def env_value(self, skill, key, cwd=None):
        return self.run('. todos/%s/target.env; printf %%s "$%s"' % (skill, key), cwd=cwd)[1]

    def freeze(self, skill, target, cwd=None, **extra):
        """Phase 0 as the skill says: the target goes to todos/<skill>.target without the shell, then the block runs."""
        write(os.path.join(cwd or self.root, "todos", skill + ".target"), target)
        return self.run(blocks(skill)["Phase 0"], cwd=cwd, **extra)

    def calls(self):
        """The gh calls since the last look, and forget them."""
        text = read(self.log) if os.path.exists(self.log) else ""
        write(self.log, "")
        return text


def ok(condition, detail=""):
    return (0 if condition else 1, str(detail))


def review_skills():
    return ["review-" + a for a in ANGLES]


def freezing(s):
    """Phase 0 resolves every target form in all 13 skills, Gate 0 refuses until the request is known,
    and Phase 6 notices a moved target."""
    feat_sha = s.git("rev-parse", "origin/feat")
    base_tip = s.git("rev-parse", "origin/main")
    side_local, side_origin = s.git("rev-parse", "refs/heads/side"), s.git("rev-parse", "origin/side")
    topic = s.git("rev-parse", "refs/heads/topic")
    fetch_head = os.path.join(s.root, ".git", "FETCH_HEAD")
    for skill in ["swarm-review"] + review_skills():
        review = skill != "swarm-review"
        gate = blocks(skill)["GATE 0"]
        w = os.path.join(s.root, "todos", skill)
        name = lambda text: "%s %s" % (skill, text)
        keys = "T W ROOT BASE_REF BASE_SHA HEAD_SHA" + (" START" if review else "")
        for target in (PR, "acme/shop#7", "https://github.com/acme/shop/pull/7/files"):
            if os.path.exists(fetch_head):
                os.remove(fetch_head)
            refs = s.git("for-each-ref")
            # Only a bare number may ask gh which repository this is; the others name it.
            current = "acme/shop" if target == PR else "acme/fork"
            out = s.freeze(skill, target, STUB_CURRENT=current)
            got = [s.env_value(skill, k) for k in ("REPO", "HEAD_SHA")]
            s.expect(name("freezes pull request %s" % target), ok(got == [REPO, s.head], [got, out[1][-120:]]), True)
            s.expect(name("takes the base from the pull request's repository: %s" % target), ok(s.env_value(skill, "BASE_REF") == base_tip, s.env_value(skill, "BASE_REF")), True)
            s.expect(name("writes no refs and no FETCH_HEAD: %s" % target), ok(s.git("for-each-ref") == refs and not os.path.exists(fetch_head)), True)
            missing = [k for k in (keys + " PR REPO").split() if not s.env_value(skill, k)]
            s.expect(name("target.env keys for %s" % target), ok(not missing, missing), True)
            if review:
                saved = read(os.path.join(w, "request.md"))
                s.expect(name("the linked issue becomes the request: " + target), ok("The thing must be added." in saved, saved), True)
                s.expect(name("no change.diff before Gate 1: " + target), ok(not os.path.exists(os.path.join(w, "change.diff"))), True)
                listed = read(os.path.join(w, "files.txt")).splitlines()
                s.expect(name("files.txt names an accented file as it is: " + target), ok("docs/café.md" in listed, listed), True)
            else:
                s.expect(name("change.diff written in Phase 0: " + target), ok(os.path.getsize(os.path.join(w, "change.diff")) > 0), True)
                s.expect(name("counts base commits by branch name: " + target), out, True, says="commits on main since the branch started")
            s.expect(name("gate 0 for pull request %s" % target), s.run(gate), True)
        s.calls()
        s.freeze(skill, PR)
        s.expect(name("a bare number asks gh for the repository"), ok("gh repo view" in s.calls()), True)
        for target in ("http://github.com/acme/shop/pull/7", "https://www.github.com/acme/shop/pull/7", "github.com/acme/shop/pull/7"):
            out = s.freeze(skill, target, STUB_CURRENT="acme/fork")
            got = [s.env_value(skill, k) for k in ("REPO", "HEAD_SHA")]
            s.expect(name("freezes pull request %s" % target), ok(got == [REPO, s.head], [got, out[1][-120:]]), True)
        s.calls()
        out = s.freeze(skill, "https://gitlab.com/acme/shop/pull/7")
        s.expect(name("stops on a URL whose repository it cannot read"), out, False, says="give owner/repo#N or the number: stop")
        s.expect(name("does not fall back to the current repository"), ok("gh repo view" not in s.calls()), True)
        s.expect(name("stops when the pull request cannot be read"), s.freeze(skill, "acme/other#7"), False, says="cannot read the pull request: stop")
        # The head moved between `gh pr view` and the fetch: the fetch succeeds but never brought the recorded head.
        s.expect(name("stops when the fetch did not bring the pull request's head"), s.freeze(skill, PR, STUB_HEAD="1234567890abcdef1234567890abcdef12345678"), False, says="fetch failed: stop")
        if review:
            s.calls()
            s.freeze(skill, PR)
            s.expect(name("reads the closing issue by its URL"), ok("gh issue view https://github.com/acme/shop/issues/3 " in s.calls()), True)
            s.freeze(skill, PR, STUB_ISSUE_URL="https://github.com/acme/docs/issues/3")
            saved = read(os.path.join(w, "request.md"))
            s.expect(name("a closing issue in another repository becomes the request"), ok("https://github.com/acme/docs/issues/3" in saved, saved), True)
        else:
            out = s.freeze(skill, PR, STUB_OPEN_PRS=open_prs(150))
            cut = os.path.join(w, "open-prs.cut")
            s.expect(name("records that the open pull requests were cut at the limit"), ok(os.path.exists(cut) and "100 open pull requests" in read(cut), out[1]), True)
            s.freeze(skill, PR, STUB_OPEN_PRS=open_prs(3, files=100, changed=641))
            s.expect(name("records that one pull request's files were cut"), ok(os.path.exists(cut) and "file lists cut short for PR 100" in read(cut)), True)
            s.freeze(skill, "feat", STUB_CURRENT="acme/fork")
            s.expect(name("records that the open pull requests could not be listed"), ok(os.path.exists(cut) and "listing failed" in read(cut)), True)
            s.freeze(skill, PR, STUB_OPEN_PRS=open_prs(3, files=2))
            s.expect(name("a complete list of open pull requests is not marked cut"), ok(not os.path.exists(cut)), True)

        if os.path.exists(fetch_head):
            os.remove(fetch_head)
        refs = s.git("for-each-ref")
        out = s.freeze(skill, "feat")
        s.expect(name("freezes a branch"), ok(s.env_value(skill, "HEAD_SHA") == feat_sha), True)
        s.expect(name("a branch only on origin is frozen without a warning"), ok("reviewing the local branch" not in out[1], out[1]), True)
        s.expect(name("writes no refs and no FETCH_HEAD: feat"), ok(s.git("for-each-ref") == refs and not os.path.exists(fetch_head)), True)
        missing = [k for k in keys.split() if not s.env_value(skill, k)]
        s.expect(name("target.env keys for a branch"), ok(not missing, missing), True)
        out = s.freeze(skill, "side")
        got = [s.env_value(skill, k) for k in ("HEAD_SHA", "LOCAL_SHA", "ORIGIN_SHA")]
        s.expect(name("reviews a local branch with unpushed commits"), ok(got[0] == side_local, got), True)
        s.expect(name("records the local and the origin sha"), ok(got[1:] == [side_local, side_origin], got), True)
        s.expect(name("says the local branch differs from origin"), out, True, says="reviewing the local branch")
        out = s.freeze(skill, "main")
        s.expect(name("a local branch equal to origin is frozen without a warning"), ok(s.env_value(skill, "HEAD_SHA") == base_tip and "reviewing the local branch" not in out[1], out[1]), True)
        out = s.freeze(skill, "topic")
        s.expect(name("freezes a branch that was never pushed"), ok(s.env_value(skill, "HEAD_SHA") == topic), True)
        s.expect(name("a branch that was never pushed is frozen without a warning"), ok("reviewing the local branch" not in out[1], out[1]), True)
        if review:
            write(os.path.join(w, "request.md"), "Add the topic.")
        s.expect(name("gate 0 for a branch that was never pushed"), s.run(gate), True)
        s.freeze(skill, "no-such-branch")
        s.expect(name("gate 0 for a branch that does not exist"), s.run(gate), False, says="GATE 0 FAIL")
        if review:
            s.freeze(skill, "main")
            write(os.path.join(w, "request.md"), "Nothing.")
            s.expect(name("gate 0 with no change"), s.run(gate), False, says="GATE 0 FAIL")

        for attempt in range(3):
            write(w + "/judge-1.md", "Score: 9/10\n")
            write(w + "/request.md", "an old request")
            s.freeze(skill, "feat")
            leftover = [f for f in ("judge-1.md", "request.md") if os.path.exists(os.path.join(w, f))]
            s.expect(name("a restart in the same second leaves nothing behind, try %d" % (attempt + 1)), ok(not leftover, leftover), True)
        write(w + "/judge-1.md", "Score: 9/10\n")
        os.makedirs(w + "/scratch/judge-1", exist_ok=True)
        s.freeze(skill, "feat")
        aside = sorted((p for p in (os.path.join(os.path.dirname(w), d) for d in os.listdir(os.path.dirname(w))) if p.startswith(w + ".")), key=os.path.getmtime)
        aside = aside[-1] if aside else w + ".missing"
        s.expect(name("a restart keeps the earlier run's evidence"), ok(os.path.exists(aside + "/judge-1.md"), aside), True)
        if review:
            s.expect(name("a restart removes the earlier run's copies"), ok(not os.path.exists(aside + "/scratch"), aside), True)
            s.expect(name("a branch has no request yet"), s.run(gate), False, says="GATE 0 FAIL")
        # Every refused form stops with exit 1, before anything is moved aside (T06, T14).
        s.freeze(skill, "feat")
        kept = lambda: sorted(f for f in os.listdir(os.path.dirname(w)) if f != skill + ".target")
        before = kept()
        for target in ("a b", "a\tb", "x'y", 'x"y', "x`y", "$(id)", "a\\b", "https://github.com/acme/shop/issues/3", "", "-h", "--upload-pack=x"):
            out = s.freeze(skill, target)
            s.expect(name("refuses the target %r" % target), out, False, says=("the target must be one", ": stop"))
            s.expect(name("refuses the target %r with exit 1" % target), ok(out[0] == 1, out[0]), True)
        s.expect(name("a refused target moves nothing aside"), ok(kept() == before and os.path.exists(w + "/target.env"), [before, kept()]), True)
        if review:
            # OWNER is yes only when the owner file says true and a branch was recorded (T08).
            rt, bf = os.path.join(s.root, ".runtime"), os.path.join(s.root, "todos", skill + ".branch")
            for label, owner, branch, want in (
                    ("no owner file", None, "main\n", "no"),
                    ("an owner file and no branch file", "true\n", None, "no"),
                    ("an owner file and an empty branch file", "true\n", "", "no"),
                    ("an owner file that is not true", "false\n", "main\n", "no"),
                    ("an owner file and a recorded branch", "true\n", "main\n", "yes")):
                if owner is not None:
                    write(rt + "/worktree_owner", owner)
                if branch is not None:
                    write(bf, branch)
                s.freeze(skill, "feat")
                got = s.env_value(skill, "OWNER")
                shutil.rmtree(rt, ignore_errors=True)
                if os.path.exists(bf):
                    os.remove(bf)
                s.expect(name("OWNER with %s" % label), ok(got == want, got), True)

    work, pr_head, up_main, up = s.fork_layout()
    for skill in ["swarm-review"] + review_skills():
        name = lambda text: "%s %s" % (skill, text)
        refs = s.git("for-each-ref", cwd=work)
        out = s.freeze(skill, PR, cwd=work, STUB_HEAD=pr_head)
        base = s.env_value(skill, "BASE_SHA", cwd=work)
        changed = s.git("diff", "--name-only", base, pr_head, cwd=work).split("\n") if base else []
        s.expect(name("fork layout: the base is the pull request's base"), ok(base == up_main and changed == ["src/a.py"], "%s %s %s" % (base, changed, out[1][-200:])), True)
        s.expect(name("fork layout: writes no refs and no FETCH_HEAD"), ok(s.git("for-each-ref", cwd=work) == refs and not os.path.exists(os.path.join(work, ".git", "FETCH_HEAD"))), True)
        s.git("update-ref", "-d", "refs/pull/7/head", cwd=up)
        s.expect(name("stops when the pull request cannot be fetched"), s.freeze(skill, PR, cwd=work, STUB_HEAD=pr_head), False, says="fetch failed: stop")
        s.git("update-ref", "refs/pull/7/head", pr_head, cwd=up)

    for skill in review_skills():
        moved = blocks(skill)["Phase 6"]
        name = lambda text: "%s %s" % (skill, text)
        for target in (PR, "feat"):
            s.freeze(skill, target)
            out = s.run(moved)
            s.expect(name("target unchanged: " + target), out, True, says="target unchanged")
            s.expect(name("no origin sha to report: " + target), ok(" was at " not in out[1], out[1]), True)
        s.freeze(skill, "side")
        s.expect(name("target unchanged: side, and origin's sha is reported"), s.run(moved), True, says=("target unchanged", "origin/side was at %s" % side_origin))
        s.git("update-ref", "refs/heads/side", base_tip)
        s.expect(name("target moved: local side"), s.run(moved), True, says="target is now %s" % base_tip)
        s.git("update-ref", "refs/heads/side", side_local)
        s.freeze(skill, "feat")
    s.git("--git-dir", os.path.join(s.base, "origin", ".git"), "update-ref", "refs/heads/feat", base_tip)
    for skill in review_skills():
        s.expect("%s target moved: feat" % skill, s.run(blocks(skill)["Phase 6"]), True, says="target is now %s" % base_tip)


def review_gates(s, skill):
    b = blocks(skill)
    w = os.path.join(s.root, "todos", skill)
    gate = lambda i: s.run(b["GATE %d" % i])
    name = lambda text: "%s %s" % (skill, text)
    lst = lambda drop=(), extra="": write(w + "/list.md", "".join(
        "| x | %s | OPEN | |\n" % v for k, v in ROWS.items() if k not in drop) + extra)
    s.freeze(skill, "feat")
    head, base = s.env_value(skill, "HEAD_SHA"), s.env_value(skill, "BASE_SHA")
    s.expect(name("gate 0 without a request"), gate(0), False, says="GATE 0 FAIL")
    write(w + "/request.md", "Add the thing.")
    s.expect(name("gate 0"), gate(0), True)
    env = read(w + "/target.env")
    for key, sha in (("HEAD_SHA", head), ("BASE_SHA", base)):
        write(w + "/target.env", env.replace("%s=%s" % (key, sha), "%s=%s" % (key, "1234567890abcdef1234567890abcdef12345678")))
        s.expect(name("gate 0 with %s not in this repository" % key), gate(0), False, says="GATE 0 FAIL")
    write(w + "/target.env", env)
    listed = read(w + "/files.txt")
    write(w + "/files.txt", "")
    s.expect(name("gate 0 with an empty files.txt"), gate(0), False, says="GATE 0 FAIL")
    write(w + "/files.txt", listed)
    s.expect(name("gate 1 without expectations"), gate(1), False, says="GATE 1 FAIL")
    s.expect(name("no change.diff while gate 1 fails"), ok(not os.path.exists(w + "/change.diff")), True)
    write(w + "/expect.md", "- x\n")
    s.expect(name("gate 1"), gate(1), True)
    diff = s.git("diff", "-M", base, head)
    s.expect(name("gate 1 writes the change"), ok(os.path.exists(w + "/change.diff") and read(w + "/change.diff").strip() == diff), True)
    env = read(w + "/target.env")
    write(w + "/target.env", env.replace("BASE_SHA=%s" % base, "BASE_SHA=%s" % head))
    s.expect(name("gate 1 with no change"), gate(1), False, says="GATE 1 FAIL")
    write(w + "/target.env", env)
    s.expect(name("gate 1 again"), gate(1), True)

    s.expect(name("gate 2 without a list"), gate(2), False, says="not on the list: src/a.py\n")
    lst(("docs/img/q.txt",))
    s.expect(name("gate 2 misses a file beside a listed one"), gate(2), False, says="not on the list: docs/img/q.txt\n")
    lst(("Dockerfile",))
    s.expect(name("gate 2: Dockerfile.dev:1 does not cover Dockerfile"), gate(2), False, says="not on the list: Dockerfile\n")
    lst(("pkg/mod.py",))
    s.expect(name("gate 2: pkg/mod.pyi does not cover pkg/mod.py"), gate(2), False, says="not on the list: pkg/mod.py\n")
    lst(("Dockerfile.dev",))
    s.expect(name("gate 2: Dockerfile:1 does not cover Dockerfile.dev"), gate(2), False, says="not on the list: Dockerfile.dev\n")
    lst(("docs/café.md",))
    s.expect(name("gate 2 names a missing accented file as it is"), gate(2), False, says="not on the list: docs/café.md\n")
    lst()
    s.expect(name("gate 2 with every file listed"), gate(2), True)
    lst(("docs/café.md",), "| y | `docs/` | NONE | text only |\n")
    s.expect(name("gate 2 with a folder row over an accented file"), gate(2), True)
    lst(("docs/img/p.txt", "docs/img/q.txt"), "| d | `docs/img/` | NONE | images |\n")
    s.expect(name("gate 2 with a folder row"), gate(2), True)

    s.expect(name("gate 3 without hunts"), gate(3), False, says="GATE 3 FAIL")
    for h in ("a", "b", "self"):
        write("%s/hunt-%s.md" % (w, h), "x")
    write(w + "/findings.md", "F1 | OPEN | src/a.py:1 | bad | \n")
    s.expect(name("gate 3 with open rows"), gate(3), False, says="GATE 3 FAIL")
    write(w + "/list.md", read(w + "/list.md").replace("OPEN", "OK"))
    s.expect(name("gate 3 without launches.md"), gate(3), False, says="GATE 3 FAIL")
    write(w + "/launches.md", "hunter-a launch: RETURNED\nhunter-b launch: IN-FLIGHT (spawned 2026-01-01T00:00:00Z)\n")
    s.expect(name("gate 3 with a hunter still in flight"), gate(3), False, says="GATE 3 FAIL")
    write(w + "/launches.md", "hunter-a launch: IN-FLIGHT (spawned 2026-01-01T00:00:00Z)\nhunter-b launch: RETURNED\n")
    s.expect(name("gate 3 with hunter-a still in flight"), gate(3), False, says="GATE 3 FAIL")
    write(w + "/launches.md", "hunter-a launch: RETURNED\nhunter-b launch: NOT-LAUNCHED\n")
    s.expect(name("gate 3"), gate(3), True)
    for f in ("hunt-a", "hunt-b", "hunt-self", "findings"):
        p = "%s/%s.md" % (w, f)
        kept = read(p)
        os.remove(p)
        s.expect(name("gate 3 without %s.md" % f), gate(3), False, says="GATE 3 FAIL")
        write(p, "")
        s.expect(name("gate 3 with an empty %s.md" % f), gate(3), False, says="GATE 3 FAIL")
        write(p, kept)

    s.expect(name("gate 4 with an open finding"), gate(4), False, says="each line must be NONE or a settled finding")
    os.rename(w + "/findings.md", w + "/findings.moved")
    s.expect(name("gate 4 without findings.md"), gate(4), False, says="GATE 4 FAIL")
    os.rename(w + "/findings.moved", w + "/findings.md")
    write(w + "/findings.md", "F1 | REPRODUCED | src/a.py:1 | bad | proof/F1.log\n\nF2 | TRACED | x | y | nothing to run\n")
    s.expect(name("gate 4 without a proof log"), gate(4), False, says="no proof with a control: F1")
    write(w + "/proof/F1.log", "HEAD\nboom\n")
    s.expect(name("gate 4 without a control"), gate(4), False, says="no proof with a control: F1")
    write(w + "/proof/F1.log", "HEAD\nboom\nCONTROL on base\nfine\n")
    s.expect(name("gate 4"), gate(4), True)
    for bad in ("F1 | DROPPED | x | y | \n", "F1 | PROVED | x | y | z\n"):
        write(w + "/findings.md", bad)
        s.expect(name("gate 4 refuses " + bad.strip()), gate(4), False, says="each line must be NONE or a settled finding")
    write(w + "/findings.md", "NONE\n")
    s.expect(name("gate 4 with nothing found"), gate(4), True)
    settled = "F1 | REPRODUCED | a | b | proof/F1.log\nF12 | TRACED | a | b | read\nF3 | DROPPED | a | b | same before\n"
    write(w + "/findings.md", "- " + settled)
    s.expect(name("gate 4 with a finding in the wrong format"), gate(4), False, says="each line must be NONE or a settled finding")
    write(w + "/findings.md", settled + "F4 | OUTSIDE | a | b | another question\n")
    s.expect(name("gate 4 with every status"), gate(4), True)

    table = "\n\n| # | Severity | Finding | Where | Proof |\n|---|---|---|---|---|\n"
    report = lambda verdict, rows: write(w + "/report.md", "Verdict: " + verdict + table + rows)
    stamp = lambda: s.run("grep -E '^(Verdict:|[|])' todos/%s/report.md | cksum" % skill)[1]
    def judge(n, score, launch="RETURNED", text="Missing: x\nStrongest objection: y\n"):
        """Round n's blind review, after n - 1 failed rounds were counted and archived. As its brief says,
        the judge stamps the report it read, with the same command the gates use."""
        write(w + "/blind_review_iteration.txt", "%d\n" % (n - 1))
        write(w + "/blind_review.md", "%sJudged: %s\nOverall Confidence Score: %d/10\n" % (text, stamp(), score))
        write(w + "/launches.md", "hunter-a launch: RETURNED\nhunter-b launch: RETURNED\njudge launch: %s\n" % launch)
    def gave_up():
        """Three rounds below 8: the third is counted and archived too."""
        write(w + "/blind_review_iteration.txt", "3\n")
        os.rename(w + "/blind_review.md", w + "/blind_review_attempt_3.md")
    good = "| F1 | Should fix | x | y | z |\n| F12 | Consider | x | y | z |\n"
    with_severity = lambda severity: good.replace("Should fix", severity)
    blocked, unknown = "a Blocker cannot be approved", "unknown severity: "
    no_judge, one_verdict = "no judge accepted this", "needs one verdict line"
    cases = [
        ("gate 5 without a judge", "Approve", good, None, False, no_judge),
        ("gate 5 with a 9", "Approve", good, (1, 9), True, ()),
        ("gate 5 approving a Blocker", "Approve", with_severity("Blocker"), (1, 9), False, blocked),
        ("gate 5 approving a bold Blocker", "Approve", with_severity("**Blocker**"), (1, 9), False, blocked),
        ("gate 5 approving a blocker", "Approve", with_severity("blocker"), (1, 9), False, blocked),
        ("gate 5 approving a BLOCKER", "Approve", with_severity("BLOCKER"), (1, 9), False, blocked),
        ("gate 5 approving Blocker (data loss)", "Approve", with_severity("Blocker (data loss)"), (1, 9), False, unknown + "Blocker (data loss)"),
        ("gate 5 approving a Critical", "Approve", with_severity("Critical"), (1, 9), False, unknown + "Critical"),
        ("gate 5 approving a Critical whose Proof cell says None", "Approve", "| F1 | Critical | x | y | None |\n| F12 | Consider | x | y | z |\n", (1, 9), False, unknown + "Critical"),
        ("gate 5 approving with a second table", "Approve", good + "\n| Checked | How |\n|---|---|\n| a | b |\n", (1, 9), False, "a table without a Severity column"),
        ("gate 5 with a Blocker and Request changes", "Request changes", with_severity("Blocker"), (1, 9), True, ()),
        ("gate 5 with a blocker and Request changes", "Request changes", with_severity("blocker"), (1, 9), True, ()),
        ("gate 5 with a BLOCKER and Request changes", "Request changes", with_severity("BLOCKER"), (1, 9), True, ()),
        ("gate 5 with Blocker (data loss) and Request changes", "Request changes", with_severity("Blocker (data loss)"), (1, 9), False, unknown + "Blocker (data loss)"),
        ("gate 5 approving a Should Fix", "Approve", with_severity("Should Fix"), (1, 9), True, ()),
        ("gate 5 approving a bold Should fix", "Approve", with_severity("**Should fix**"), (1, 9), True, ()),
        ("gate 5 with F1 left out and F12 present", "Approve", "| F12 | Consider | x | y | z |\n", (1, 9), False, "not in the report table: F1"),
        ("gate 5 with findings sharing a row", "Approve", "| F1, F12 | Should fix | x | y | z |\n", (1, 9), True, ()),
        ("gate 5 with two verdict lines", "Approve", good + "\nVerdict: Request changes\n", (1, 9), False, one_verdict),
        ("gate 5 with a 7", "Approve", good, (1, 7), False, no_judge),
        ("gate 5 giving up after one round", "Incomplete", good, (1, 7), False, no_judge),
        ("gate 5 with a 10 in round 2", "Approve", good, (2, 10), True, ()),
        ("gate 5 approving after three rounds below 8", "Approve", good, (3, 6), False, no_judge),
        ("gate 5 Incomplete after three rounds below 8", "Incomplete", good, "gave up", True, ()),
        ("gate 5 with a made-up verdict", "Looks fine", good, (3, 9), False, one_verdict),
    ]
    for label, verdict, rows, judging, should_pass, says in cases:
        report(verdict, rows)
        if judging == "gave up":
            gave_up()
        elif judging:
            judge(*judging)
        s.expect(name(label), gate(5), should_pass, says=says)
    first_column = "| Blocker | Wipes data | a.py:1 | Reproduced |\n"
    write(w + "/report.md", "Verdict: Approve\n\n| Severity | Finding | Where | Proof |\n|---|---|---|---|\n" + first_column)
    write(w + "/findings.md", "NONE\n")
    judge(3, 9)
    s.expect(name("gate 5 approving a Blocker in the first column"), gate(5), False, says=blocked)
    for label, rows in (("a None row", "| None | | | | |\n"), ("None as the severity", "| - | None | nothing found | | |\n")):
        report("Approve", rows)
        judge(3, 9)
        s.expect(name("gate 5 approving with " + label), gate(5), True)
    write(w + "/findings.md", settled)
    report("Approve", good)
    judge(1, 9, launch="IN-FLIGHT (spawned 2026-01-01T00:00:00Z)")
    s.expect(name("gate 5 with the judge still in flight"), gate(5), False, says="the judge's launch is not accounted for")
    report("Incomplete", good)
    judge(1, 0, launch="UNAVAILABLE")
    s.expect(name("gate 5 Incomplete when no judge can be started"), gate(5), True)
    report("Approve", good)
    judge(1, 0, launch="UNAVAILABLE")
    s.expect(name("gate 5 approving when no judge can be started"), gate(5), False, says=no_judge)
    # Only the judge's last score line counts, anchored and whole (T01).
    quoted = "Missing: the brief asks for `Overall Confidence Score: N/10`\nStrongest objection: y\n"
    for label, text, score, should_pass in (
            ("gate 5 with the score format quoted above a low score", quoted, 4, False),
            ("gate 5 with an earlier score line above a low score", "Overall Confidence Score: 9/10\nMissing: x\nStrongest objection: y\n", 4, False),
            ("gate 5 with the score format quoted above a 9", quoted, 9, True)):
        report("Approve", good)
        judge(1, score, text=text)
        s.expect(name(label), gate(5), should_pass, says=() if should_pass else no_judge)
    # The judge's stamp binds the verdict and the table it scored (T02).
    changed = "verdict or table changed since it was judged"
    report("Request changes", with_severity("Blocker"))
    judge(1, 9)
    report("Approve", good)
    s.expect(name("gate 5 after the verdict was rewritten"), gate(5), False, says=changed)
    judge(1, 9)
    report("Approve", good.replace("| Consider |", "| Should fix |"))
    s.expect(name("gate 5 after a table row changed"), gate(5), False, says=changed)
    write(w + "/blind_review.md", "Missing: x\nStrongest objection: y\nOverall Confidence Score: 9/10\n")
    s.expect(name("gate 5 without the judge's stamp"), gate(5), False, says=changed)
    report("Approve", good)
    judge(3, 9)
    s.expect(name("gate 5 final"), gate(5), True)
    with open(w + "/report.md", "a") as f:
        f.write("\nwording fixed\n")
    s.expect(name("gate 5 after a wording fix"), gate(5), True)

    write(w + "/delivered.txt", "reply only\n")
    s.expect(name("gate 6 with copies left"), gate(6), False, says="GATE 6 FAIL")
    shutil.rmtree(w + "/scratch")
    os.remove(w + "/delivered.txt")
    s.expect(name("gate 6 without a delivery record"), gate(6), False, says="GATE 6 FAIL")
    write(w + "/delivered.txt", "reply only\n")
    s.expect(name("gate 6"), gate(6), True)
    passed, judged = w + "/passed.txt", read(w + "/report.md")
    write(w + "/report.md", judged.replace("| Consider |", "| Should fix |"))
    s.expect(name("gate 6 after the table changed since gate 5"), gate(6), False, says="GATE 6 FAIL")
    write(w + "/report.md", judged)
    record = read(passed) if os.path.exists(passed) else None
    if record is not None:
        os.remove(passed)
    s.expect(name("gate 6 without gate 5's record"), gate(6), False, says="GATE 6 FAIL")
    if record is not None:
        write(passed, record)
    s.git("checkout", "-q", "--detach", "origin/feat")
    s.expect(name("gate 6 after the checkout moved"), gate(6), False, says="GATE 6 FAIL")
    s.git("checkout", "-q", "main")
    text = read(os.path.join(SKILLS, skill, "SKILL.md"))

    # The post command keeps its single-post guard and checks what came back (T11).
    post = re.search(r"`(\. todos/%s/target\.env && [^`]*review-payload\.json[^`]*)`" % skill, text)
    s.expect(name("the post command is in the skill"), ok(post, "no post command"), True)
    if post:
        post, posts = post.group(1), os.path.join(s.base, "posts-" + skill)
        write(w + "/review-payload.json", '{"commit_id":"%s","event":"COMMENT","body":"Verdict: Approve"}\n' % head)
        urls = lambda: [l for l in read(w + "/report.md").splitlines() if l.startswith("Review URL: ")]
        count = lambda: int(read(posts).strip() or 0) if os.path.exists(posts) else 0
        def unposted():
            write(w + "/report.md", judged)
            for f in os.listdir(w + "/proof"):
                if f.startswith("post-response"):
                    os.remove(os.path.join(w, "proof", f))
            if os.path.exists(posts):
                os.remove(posts)
        unposted()
        out = s.run(post, STUB_POSTS=posts)
        s.expect(name("posts once and records the review"), ok(out[0] == 0 and count() == 1 and len(urls()) == 1 and "pullrequestreview-1 " in urls()[0], [out, count(), urls()]), True)
        s.expect(name("gate 6 after posting"), gate(6), True)
        out = s.run(post, STUB_POSTS=posts)
        s.expect(name("a re-run does not post again"), ok(count() == 1 and len(urls()) == 1, [count(), urls(), out]), True)
        s.expect(name("a re-run says it already posted"), out, True, says="already posted")
        unposted()
        last = judged.strip().splitlines()[-1]
        out = s.run(post, STUB_POSTS=posts, STUB_API_FAIL='{"message":"Validation Failed"}')
        s.expect(name("an HTTP 422 is a failure"), ok(out[0] != 0 and not urls() and not out[1].endswith(last), out), True)
        unposted()
        out = s.run(post, STUB_POSTS=posts, STUB_API_ODD='{"message":"Server Error"}')
        s.expect(name("an answer without a review URL is a failure"), ok(out[0] != 0 and read(w + "/report.md") == judged, out), True)
        unposted()
        out = s.run(post, STUB_POSTS=posts, STUB_API_LOST="1")
        s.expect(name("a lost answer is a failure"), ok(out[0] != 0 and not urls(), out), True)
        out = s.run(post, STUB_POSTS=posts)
        s.expect(name("after a lost answer it does not post again"), ok(count() == 1 and not urls(), [count(), urls(), out]), True)
        s.expect(name("after a lost answer it says a post was attempted"), out, False, says="a post was already attempted")
        unposted()
        os.remove(w + "/review-payload.json")

    # An in-place run restores the branch in the same command, and keeps what it changed (T03).
    one = re.search(r"`(git -C \"\$ROOT\" checkout -q --detach <commit>[^`]*)`", text)
    s.expect(name("the in-place command is in the skill"), ok(one, "no in-place command"), True)
    if one:
        one, branch_file, saved = one.group(1), os.path.join(s.root, "todos", skill + ".branch"), w + "/proof/in-place.diff"
        write(branch_file, "main\n")
        def in_place(command):
            if os.path.exists(saved):
                os.remove(saved)
            out = s.run(". todos/%s/target.env; %s" % (skill, one.replace("<commit>", "origin/feat").replace("<command>", command)))
            return out, s.run("git branch --show-current")[1], s.run("git status --porcelain --untracked-files=no")[1]
        for label, command, keeps in (
                ("an in-place run that rewrites a tracked file", "echo regenerated > src/a.py", "regenerated"),
                ("an in-place run that stages a change", "echo staged > src/a.py && git add src/a.py", "staged"),
                ("an in-place run that only reads", "cat src/a.py", None),
                ("an in-place run whose command fails", "false", None),
                ("an in-place run that leaves an untracked folder", "mkdir -p build && echo o > build/x", None)):
            out, where, dirty = in_place(command)
            s.expect(name(label + " restores the branch"), ok(where == "main" and not dirty, [where, dirty, out[1][-160:]]), True)
            if keeps:
                s.expect(name(label + " keeps what it changed"), ok(os.path.exists(saved) and keeps in read(saved), out[1][-160:]), True)
            s.run("git checkout -q -f main; rm -rf build")
        write(os.path.join(s.root, "src/a.py"), "mine\n")
        out, where, dirty = in_place("true")
        s.expect(name("a refused detach discards nothing"), ok(where == "main" and read(os.path.join(s.root, "src/a.py")) == "mine\n", [where, dirty, out[1][-160:]]), True)
        s.run("git checkout -q -f main")
        os.remove(branch_file)
        if os.path.exists(saved):
            os.remove(saved)
    status = s.git("status", "--porcelain")
    s.expect(name("leaves the project clean"), ok(not status, status), True)


def swarm_review_gates(s):
    skill = "swarm-review"
    b = blocks(skill)
    w = os.path.join(s.root, "todos", skill)
    gate = lambda i: s.run(b["GATE %d" % i])
    name = lambda text: "swarm-review " + text
    text = read(os.path.join(SKILLS, skill, "SKILL.md"))
    publish, gate4 = text.find("publish it as one review"), text.find("### GATE 4")
    s.expect(name("publishes only after gate 4"), ok(-1 < gate4 < publish, "publish at %d, GATE 4 at %d" % (publish, gate4)), True)
    slings = re.findall(r"af sling [^`\n]*", text)
    unmuted = [c for c in slings if "--var post_review=false" not in c]
    s.expect(name("every reviewer it sends is told not to post"), ok(len(slings) >= 2 and not unmuted, unmuted or slings), True)
    s.freeze(skill, "feat")
    s.expect(name("gate 0"), gate(0), True)
    plan = lambda send, drop=None, skip=SKIP_REASON: "".join(
        "| review-%s | %s |\n" % (a, "SEND | why" if a in send else "SKIP | " + skip) for a in ANGLES if a != drop)
    s.expect(name("gate 1 without plans"), gate(1), False, says="plan-b has no answer for review-intent")
    write(w + "/plan-a.md", plan({"intent", "tests"}))
    s.expect(name("gate 1 with one chooser"), gate(1), False, says="plan-b has no answer for review-intent")
    write(w + "/plan-b.md", plan({"intent", "merge"}, "security"))
    s.expect(name("gate 1 with an angle unanswered"), gate(1), False, says="plan-b has no answer for review-security")
    write(w + "/plan-b.md", plan({"intent", "merge"}).replace("| review-fixes | SKIP | %s |" % SKIP_REASON, "| review-fixes | SKIP |  |"))
    s.expect(name("gate 1 with a skip without evidence"), gate(1), False, says="plan-b has no answer for review-fixes")
    write(w + "/plan-b.md", plan({"intent", "merge"}, skip="."))
    s.expect(name("gate 1 with a skip that names no search"), gate(1), False, says="plan-b has no answer for review-")
    write(w + "/plan-b.md", plan({"intent", "merge"}).replace("| review-tests | SKIP |", "| review-tests | MAYBE |"))
    s.expect(name("gate 1 with an answer that is neither"), gate(1), False, says="plan-b has no answer for review-tests")
    write(w + "/plan-b.md", plan({"intent", "merge"}))
    s.expect(name("gate 1"), gate(1), True)
    write(w + "/open-prs.cut", "100 open pull requests listed (the limit)\n")
    s.expect(name("gate 1 skipping review-merge on a cut list"), gate(1), False, says="review-merge cannot be skipped")
    write(w + "/plan-a.md", plan({"intent", "tests", "merge"}))
    s.expect(name("gate 1 sending review-merge on a cut list"), gate(1), True)
    os.remove(w + "/open-prs.cut")
    write(w + "/plan-a.md", plan({"intent", "tests"}))

    s.expect(name("gate 2 with nothing written"), gate(2), False, says="no status for review-intent")
    write(w + "/report.md", "review-intent review-tests")
    s.expect(name("gate 2, plan missing an angle"), gate(2), False, says="no status for review-merge")
    write(w + "/report.md", "review-intent review-tests review-merge")
    s.expect(name("gate 2, plan"), gate(2), True)
    write(w + "/sent.md", "| review-intent | SENT | |\n| review-tests | SENT | |\n")
    s.expect(name("gate 2 ignoring the second chooser"), gate(2), False, says="no status for review-merge")
    write(w + "/sent.md", "| review-intent | BUSY | |\n| review-tests | SENT | |\n| review-merge | MISSING | |\n")
    s.expect(name("gate 2 with a status that is not one"), gate(2), False, says="no status for review-intent")
    write(w + "/sent.md", "| review-intent | SENT | |\n| review-tests | SENT | |\n| review-merge | MISSING | |\n")
    s.expect(name("gate 2"), gate(2), True)

    kept = read(w + "/sent.md")
    os.remove(w + "/sent.md")
    s.expect(name("gate 3 without sent.md"), gate(3), False, says="no sent.md")
    write(w + "/sent.md", "")
    s.expect(name("gate 3 with an empty sent.md"), gate(3), False, says="no sent.md")
    write(w + "/sent.md", kept)
    s.expect(name("gate 3 with reviewers still out"), gate(3), False, says="| review-intent | SENT |")
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | WAITING | |\n")
    s.expect(name("gate 3 with a reviewer waiting"), gate(3), False, says="| review-merge | WAITING |")
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | MISSING | |\n")
    s.expect(name("gate 3 without reports"), gate(3), False, says="no verdict from review-intent")
    child = lambda angle, verdict, rows="| None | | |\n": write(
        "%s/reports/review-%s.md" % (w, angle), "Verdict: %s\n\n| # | Severity | Finding |\n|---|---|---|\n%s" % (verdict, rows))
    child("intent", "Approve")
    child("tests", "Request changes", "| F1, F2 | Blocker | x |\n| F12 | Consider | x |\n")
    s.expect(name("gate 3"), gate(3), True)

    combined = lambda verdict, lines: write(w + "/report.md", "Verdict: %s\nreview-intent review-tests review-merge\n%s" % (verdict, lines))
    every = "review-tests F1\nreview-tests F2\nreview-tests F12\n"
    rc, incomplete = "the rule gives: Request changes", "the rule gives: Incomplete"
    combined("Incomplete", every)
    s.expect(name("gate 4 softening Request changes"), gate(4), False, says=rc)
    write(w + "/report.md", "Verdict: Request changes\n" + every)
    s.expect(name("gate 4 leaving a reviewer out"), gate(4), False, says="left out: review-intent")
    combined("Request changes", "review-tests F2\nreview-tests F12\n")
    s.expect(name("gate 4 leaving a finding out"), gate(4), False, says="left out: review-tests F1")
    combined("Request changes", every)
    s.expect(name("gate 4"), gate(4), True)
    kept = read(w + "/sent.md")
    os.remove(w + "/sent.md")
    s.expect(name("gate 4 without sent.md"), gate(4), False, says="no sent.md")
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n")
    s.expect(name("gate 4 with a chosen angle missing from sent.md"), gate(4), False, says="no status for review-merge")
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | WAITING | |\n")
    s.expect(name("gate 4 with a chosen angle still waiting"), gate(4), False, says="no status for review-merge")
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | DONE | |\n")
    s.expect(name("gate 4 with a DONE angle that has no report"), gate(4), False, says="DONE without a report: review-merge")
    write(w + "/reports/review-merge.md", "| # | Severity | Finding |\n|---|---|---|\n| None | | |\n")
    s.expect(name("gate 4 with a DONE angle whose report has no verdict"), gate(4), False, says="DONE without a report: review-merge")
    os.remove(w + "/reports/review-merge.md")
    write(w + "/sent.md", kept)
    s.expect(name("gate 4 again"), gate(4), True)
    pasted = "\n## review-tests report\n" + read(w + "/reports/review-tests.md")
    combined("Approve", every + pasted)
    s.expect(name("gate 4 approving above a pasted Request changes"), gate(4), False, says="needs one verdict line")
    combined("Request changes", every + "\n## an earlier draft\nVerdict: Approve\n")
    s.expect(name("gate 4 with a second verdict line"), gate(4), False, says="needs one verdict line")

    write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | DONE | |\n")
    child("merge", "Approve")
    child("tests", "Approve", "| F1 | Blocker | x |\n")
    combined("Approve", "review-tests F1")
    s.expect(name("gate 4 approving a Blocker"), gate(4), False, says=rc)
    write(w + "/reports/review-tests.md", "Verdict: Approve\n\n| Severity | Finding |\n|---|---|\n| Blocker | x |\n")
    s.expect(name("gate 4 approving a Blocker in the first column"), gate(4), False, says=rc)
    for severity in ("Blocker (data loss)", "blocker", "BLOCKER", "Critical"):
        child("tests", "Approve", "| F1 | %s | x |\n" % severity)
        combined("Approve", "review-tests F1")
        s.expect(name("gate 4 approving a child's %s" % severity), gate(4), False, says=rc)
        combined("Request changes", "review-tests F1")
        s.expect(name("gate 4, a child's %s gives Request changes" % severity), gate(4), True)
    child("tests", "Approve", "| F1 | Consider | x |\n\n| Checked | How |\n|---|---|\n| a | b |\n")
    combined("Approve", "review-tests F1")
    s.expect(name("gate 4 approving a child with a second table"), gate(4), False, says=rc)
    child("tests", "Approve", "| F1 | Blocker | x |\n")
    combined("Request changes", "review-tests F1")
    s.expect(name("gate 4, a Blocker outweighs Approve"), gate(4), True)
    child("tests", "Incomplete", "| F1 | Consider | x |\n")
    combined("Approve", "review-tests F1")
    s.expect(name("gate 4 approving over an Incomplete child"), gate(4), False, says=incomplete)
    combined("Incomplete", "review-tests F1")
    s.expect(name("gate 4, an Incomplete child gives Incomplete"), gate(4), True)
    child("tests", "Request changes", "| F1 | Should fix | x |\n")
    combined("Approve", "review-tests F1")
    s.expect(name("gate 4 approving over Request changes without a Blocker"), gate(4), False, says=rc)
    combined("Request changes", "review-tests F1")
    s.expect(name("gate 4, Request changes without a Blocker"), gate(4), True)
    child("intent", "Request changes", "| F1 | Should fix | x |\n")
    child("tests", "Incomplete", "| F1 | Consider | x |\n")
    combined("Request changes", "review-intent F1\nreview-tests F1")
    s.expect(name("gate 4, Incomplete after Request changes stays Request changes"), gate(4), True)
    child("intent", "Approve")
    child("tests", "Approve", "| F1 | Consider | x |\n")
    combined("Approve", "review-tests F1")
    s.expect(name("gate 4 clean approval"), gate(4), True)
    for status in ("MISSING", "FAILED", "LOST"):
        write(w + "/sent.md", "| review-intent | DONE | |\n| review-tests | DONE | |\n| review-merge | %s | |\n" % status)
        label = "approving with an angle missing" if status == "MISSING" else "approving with an angle " + status
        s.expect(name("gate 4 " + label), gate(4), False, says=incomplete)
    # review-fixes' early stop is a report the swarm takes, and a verdictless one is still refused (T04).
    early = ("# review-fixes: feat\nVerdict: Approve\nNo earlier findings to check: pulls/7/reviews 0, pulls/7/comments 0, issues/7/comments 0.\n"
             "Reviewed commit: %s\n\n| # | Severity | Finding | Where | Proof |\n|---|---|---|---|---|\n| None | | | | |\n" % s.env_value(skill, "HEAD_SHA"))
    plans = [read(w + "/plan-%s.md" % c) for c in "ab"]
    for c in "ab":
        write(w + "/plan-%s.md" % c, plan({"intent", "fixes"}))
    write(w + "/sent.md", "| review-intent | DONE | |\n| review-fixes | DONE | |\n")
    child("intent", "Approve")
    write(w + "/reports/review-fixes.md", early)
    out = gate(3)
    s.expect(name("gate 3 takes review-fixes' early stop"), out, True)
    s.expect(name("gate 3 finds the reviewed commit in review-fixes' early stop"), ok("say so in the report: review-fixes" not in out[1], out[1]), True)
    write(w + "/report.md", "Verdict: Approve\nreview-intent review-fixes\n")
    s.expect(name("gate 4 approves over review-fixes' early stop"), gate(4), True)
    write(w + "/reports/review-fixes.md", early.replace("Verdict: Approve\n", ""))
    s.expect(name("gate 3 refuses an early stop without a verdict"), gate(3), False, says="no verdict from review-fixes")
    for c, text in zip("ab", plans):
        write(w + "/plan-%s.md" % c, text)

    s.freeze(skill, "main")
    s.expect(name("gate 0 with no change"), gate(0), False, says="GATE 0 FAIL")
    text = read(os.path.join(SKILLS, skill, "SKILL.md"))
    roster = re.search(r"Run `(af agents list.*?)` and save", text).group(1)
    out = s.run(roster)
    s.expect(name("roster one-liner"), ok(out[1] == "review-intent running=true", out[1]), True)
    out = s.run(b["Phase 3"])
    s.expect(name("wake block"), ok(out[1] == "m1 review-intent WORK_DONE: x\nreview-intent running=true", out[1]), True)


def check_script(s):
    """scripts/check.sh refuses each problem it names, run in a fresh repository holding what ships."""
    tree = os.path.join(s.base, "tree")
    def fresh(repo=True):
        shutil.rmtree(tree, ignore_errors=True)
        for sub in ("skills", "scripts"):
            shutil.copytree(os.path.join(TOP, sub), os.path.join(tree, sub))
        for f in os.listdir(TOP):
            if f.endswith(".formula.toml"):
                shutil.copy(os.path.join(TOP, f), tree)
        if repo:
            s.git("init", "-q", cwd=tree)
            s.git("add", "-A", cwd=tree)
    def put(path, text, track=True):
        write(os.path.join(tree, path), text)
        if track:
            s.git("add", "--", path, cwd=tree)
    def edit(path, old, new, count=1, need=True):
        text = read(os.path.join(tree, path))
        if need and old not in text:
            raise AssertionError("%s no longer contains %r" % (path, old))
        write(os.path.join(tree, path), text.replace(old, new, count) if isinstance(old, str) else old.sub(new, text))
        s.git("add", "-A", cwd=tree)
    reviews = lambda: sorted(d for d in os.listdir(os.path.join(tree, "skills")) if d.startswith("review-"))
    formula = lambda n, extra="": 'formula = "%s"\n%s' % (n, extra)
    def case(label, setup, should_pass, says=(), fails=None, repo=True, **extra):
        try:
            fresh(repo)
            setup()
            p = subprocess.run([s.exe, "scripts/check.sh"], cwd=tree, capture_output=True,
                               encoding="utf-8", errors="replace", env=dict(s.env, **extra))
            out = (p.stdout + p.stderr).strip()
            code = p.returncode
            if fails is not None and len([l for l in out.splitlines() if l.startswith("FAIL:")]) != fails:
                code, out = (1 if should_pass else 0), "expected %d FAIL lines: %s" % (fails, out)
        except (AssertionError, OSError, subprocess.CalledProcessError) as e:
            code, out = (1 if should_pass else 0), "the case could not be built: %r" % e
        s.expect("check.sh " + label, (code, out), should_pass, says=says if says or not should_pass else "check passed")
    case("passes a clean copy", lambda: None, True)
    case("refuses a tracked nested formula", lambda: put("sub/x.formula.toml", formula("x")), False, "is below the top level")
    case("refuses an invalid agent name", lambda: put("1bad.formula.toml", formula("1bad")), False, "is not a valid agent name")
    case("refuses a built-in identity", lambda: put("manager.formula.toml", formula("manager")), False, "is a built-in agentfactory identity")
    case("refuses a formula named unlike its file", lambda: put("x.formula.toml", formula("y")), False, "must equal the file name")
    case("refuses a formula that declares skills", lambda: put("x.formula.toml", formula("x", 'skills = ["a"]\n')), False, "declares skills")
    case("refuses a skill dir without SKILL.md", lambda: put("skills/empty/README", "x"), False, "has no SKILL.md")
    case("refuses a skill named unlike its dir", lambda: edit("skills/review-tests/SKILL.md", "name: review-tests", "name: review-test"), False, "says name: review-test")
    case("refuses a gate that differs in one review skill", lambda: edit("skills/review-tests/SKILL.md", 'echo "GATE 1 PASS"', 'echo "GATE 1 OK"'), False, "review-tests: its ")
    case("ignores an untracked nested formula", lambda: put(".agentfactory/store/formulas/x.formula.toml", formula("x"), track=False), True)
    case("ignores a git-ignored nested formula", lambda: (put(".gitignore", ".agentfactory/\n"), put(".agentfactory/store/formulas/x.formula.toml", formula("x"), track=False)), True)
    case("names a nested formula path with a space once, whole", lambda: put("a b/y.formula.toml", formula("y")), False, "a b/y.formula.toml is below", fails=1)
    case("ignores an untracked top-level formula", lambda: put("x.formula.toml", formula("y"), track=False), True)
    case("checks a staged top-level formula", lambda: put("x.formula.toml", formula("y")), False, "must equal the file name")
    case("refuses to run outside a git checkout", lambda: None, False, "is not the top of a git checkout", repo=False, GIT_CEILING_DIRECTORIES=s.base)
    def new_angle():
        shutil.copytree(os.path.join(tree, "skills/review-ripple"), os.path.join(tree, "skills/review-docs"))
        edit("skills/review-docs/SKILL.md", "review-ripple", "review-docs", count=-1)
    case("refuses a review skill swarm-review does not weigh", new_angle, False,
         ("review-docs is not in swarm-review's Gate 1 list", "review-docs is not in swarm-review's Phase 1 table"))
    case("refuses an angle dropped from swarm-review's Gate 1 list", lambda: edit("skills/swarm-review/SKILL.md", " performance fixes; do", " performance; do"), False, "review-fixes is not in swarm-review's Gate 1 list")
    case("refuses an angle swarm-review's Gate 1 list has no skill for", lambda: edit("skills/swarm-review/SKILL.md", " performance fixes; do", " performance fixes docs; do"), False, "swarm-review's Gate 1 list names review-docs, which has no skill")
    case("refuses an angle dropped from swarm-review's Phase 1 table", lambda: edit("skills/swarm-review/SKILL.md", "| review-fixes | Has earlier review comments |\n", ""), False, "review-fixes is not in swarm-review's Phase 1 table")
    case("refuses Phase 6 differing in one review skill", lambda: edit("skills/review-intent/SKILL.md", 'echo "target unchanged"', 'echo "unchanged"'), False, "review-intent: its ")
    case("refuses swarm-review's shared Phase 0 lines differing", lambda: edit("skills/swarm-review/SKILL.md", "*) PR=$T;; esac", '*) PR="$T";; esac'), False, "swarm-review: its shared Phase 0 lines differ")
    case("refuses the review skills' shared lines changing without swarm-review", lambda: [edit("skills/%s/SKILL.md" % d, "*) PR=$T;; esac", '*) PR="$T";; esac') for d in reviews()], False, "swarm-review: its shared Phase 0 lines differ")
    case("refuses a formula missing one of its skill's blocks", lambda: edit("review-intent.formula.toml", 'echo "target unchanged"', 'echo "unchanged"'), False, "review-intent.formula.toml: a shell block of skills/review-intent/SKILL.md is not in it")
    case("refuses a gate weakened in one formula copy only", lambda: edit("review-tests.formula.toml", "! grep -q '| OPEN |' \"$W/list.md\" && ", ""), False, "review-tests.formula.toml: a shell block in step gate-3-")
    case("refuses swarm-review's formula missing a skill block", lambda: edit("swarm-review.formula.toml", 'echo "no verdict from $A"', 'echo "no verdict"'), False, "swarm-review.formula.toml: a shell block of skills/swarm-review/SKILL.md is not in it")
    case("refuses an angle dropped from the swarm formula's Gate 1 list", lambda: edit("swarm-review.formula.toml", " performance fixes; do", " performance; do"), False, "review-fixes is not in swarm-review.formula.toml's Gate 1 list")
    case("refuses an angle dropped from the swarm formula's Phase 1 table", lambda: edit("swarm-review.formula.toml", "| review-fixes | Has earlier review comments |\n", ""), False, "review-fixes is not in swarm-review.formula.toml's Phase 1 table")
    case("refuses a skill without its formula", lambda: (os.remove(os.path.join(tree, "review-merge.formula.toml")), s.git("add", "-A", cwd=tree)), False, "skills/review-merge has no review-merge.formula.toml")
    case("refuses a formula without its skill", lambda: put("review-docs.formula.toml", formula("review-docs")), False, "review-docs.formula.toml has no skills/review-docs/SKILL.md")
    differs = "%s.formula.toml: its in-place, post or lookup command differs from skills/%s/SKILL.md"
    case("refuses a formula whose in-place command differs from its skill", lambda: edit("review-correctness.formula.toml", ' git -C "$ROOT" status --porcelain >> todos/review-correctness/proof/in-place.diff;', ""), False, differs % ("review-correctness", "review-correctness"), fails=1)
    case("refuses a formula whose post command lost its single-post guard", lambda: edit("review-ripple.formula.toml", 'elif [ -e todos/review-ripple/proof/post-response.json ]; then echo "a post was already attempted: look for it before posting again"; false; ', ""), False, differs % ("review-ripple", "review-ripple"), fails=1)
    case("refuses a formula whose lookup command differs from its skill", lambda: edit("review-security.formula.toml", " and .body == $p[0].body", ""), False, differs % ("review-security", "review-security"), fails=1)
    case("refuses a review skill and its formula that both lost the lookup command", lambda: [edit(f, re.compile(r"`L=todos/review-fixes/proof/reviews\.json; [^`]*`"), "the lookup", need=False) for f in ("skills/review-fixes/SKILL.md", "review-fixes.formula.toml")], False, "skills/review-fixes/SKILL.md: needs its in-place, post and lookup commands", fails=1)
    case("refuses swarm-review without its shared Phase 0 lines", lambda: edit("skills/swarm-review/SKILL.md", re.compile(r"^.*# shared with swarm-review: (begin|end)\n", re.M), "", need=False), False, "swarm-review: its shared Phase 0 lines differ")


def job(shell, part):
    s = Suite(shell, "[%s] %s" % (shell, part))
    try:
        s.setup()
        if part == "freeze":
            freezing(s)
        elif part == "swarm-review":
            swarm_review_gates(s)
        elif part == "check.sh":
            check_script(s)
        else:
            review_gates(s, part)
    except Exception as e:
        s.checks += 1
        s.failures.append("%s: crashed: %r" % (s.label, e))
    if not s.failures:
        shutil.rmtree(s.base, ignore_errors=True)
    return s


class Patched:
    """Sets environment variables and attributes for one self-test, and puts them back."""
    def __init__(self, env=(), attrs=()):
        self.env, self.attrs, self.saved = dict(env), list(attrs), []

    def __enter__(self):
        self.old_env = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        for obj, attr, value in self.attrs:
            self.saved.append((obj, attr, getattr(obj, attr)))
            setattr(obj, attr, value)
        return self

    def __exit__(self, *exc):
        for obj, attr, value in reversed(self.saved):
            setattr(obj, attr, value)
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def built(shell, label):
    s = Suite(shell, label)
    s.setup()
    return s


def harness(shell):
    """The harness itself: an escaped `gh` or `af` can neither run nor authenticate, and the
    contributor's git setup cannot break or steer the fixture."""
    r = Checks(shell, "[%s] harness" % shell)
    scratch = tempfile.mkdtemp(prefix="swarm-selftest-")
    sentinel, sentinel_log = os.path.join(scratch, "sentinel"), os.path.join(scratch, "sentinel.log")
    for tool in ("gh", "af"):
        write(os.path.join(sentinel, tool), '#!/bin/sh\necho "%s $*" >> "%s"\nexit 1\n' % (tool, sentinel_log))
        os.chmod(os.path.join(sentinel, tool), 0o755)
    ran = lambda: read(sentinel_log) if os.path.exists(sentinel_log) else ""
    made, init = [], Suite.__init__
    tracked = Patched(attrs=[(Suite, "__init__", lambda self, *a: init(self, *a) or made.append(self.base))])
    tracked.__enter__()
    try:
        secrets = {"GH_TOKEN": "t", "GITHUB_TOKEN": "t", "GH_ENTERPRISE_TOKEN": "t", "GITHUB_ENTERPRISE_TOKEN": "t",
                   "GH_HOST": "example.com", "AF_ROLE": "x", "BASH_ENV": os.path.join(scratch, "rc"), "ENV": os.path.join(scratch, "rc"),
                   "ZDOTDIR": scratch, "GH_CONFIG_DIR": os.path.join(scratch, "gh")}
        try:
            with Patched(secrets):
                s = built(shell, r.label)
            leaked = sorted(k for k in s.env if k in secrets and k != "GH_CONFIG_DIR" or k.startswith("AF_"))
            r.expect("the blocks get no tokens, factory or startup variables", ok(not leaked, leaked), True)
            inside = lambda k: os.path.realpath(s.env.get(k, "/")).startswith(os.path.realpath(s.base) + os.sep)
            r.expect("the blocks get an empty gh config dir of their own", ok(inside("GH_CONFIG_DIR"), s.env.get("GH_CONFIG_DIR")), True)
            r.expect("the blocks get a HOME of their own", ok(inside("HOME"), s.env.get("HOME")), True)
            outside = [d for d in s.env["PATH"].split(os.pathsep) if not os.path.realpath(d).startswith(os.path.realpath(s.base) + os.sep)]
            r.expect("the blocks' PATH holds only the stubs and the suite's own tools", ok(not outside, outside), True)
            r.expect("the blocks may not reach the network through git", ok(s.env.get("GIT_ALLOW_PROTOCOL") == "file", s.env.get("GIT_ALLOW_PROTOCOL")), True)
            shutil.rmtree(s.base, ignore_errors=True)
        except Exception as e:
            r.expect("a Suite builds with tokens in the environment", (1, repr(e)), True)

        with Patched({"PATH": sentinel + os.pathsep + os.environ["PATH"]}, [(os, "chmod", lambda *a, **k: None)]):
            try:
                s = job(shell, "freeze")
                refused = [f for f in s.failures if "not the stubs" in f]
                shutil.rmtree(s.base, ignore_errors=True)
            except Exception as e:
                refused = []
            r.expect("stubs that cannot run stop the suite (simulated noexec)", ok(refused, "no refusal"), True)
            r.expect("no real gh or af runs when the stubs cannot", ok(not ran(), ran()), True)
            preflight = globals().get("noexec_preflight")
            r.expect("main() checks the temp dir can run files", ok(preflight and "temp dir is noexec: set TMPDIR" in (preflight() or ""), "no preflight"), True)
        preflight = globals().get("noexec_preflight")
        r.expect("the temp dir check passes where files can run", ok(preflight and preflight() is None, "no preflight"), True)
        write(sentinel_log, "")

        if shutil.which("zsh") and os.path.basename(os.path.realpath(shutil.which(shell) or shell)) == "zsh":
            write(os.path.join(scratch, "z", ".zshenv"), 'PATH="%s:$PATH"\n' % sentinel)
            with Patched({"ZDOTDIR": os.path.join(scratch, "z")}):
                s = built(shell, r.label)
            s.run("gh repo view; af agents list")
            r.expect("a zsh startup file cannot put the real gh first", ok(not ran(), ran()), True)
            shutil.rmtree(s.base, ignore_errors=True)

        gitconfig = os.path.join(scratch, "gitconfig")
        write(gitconfig, "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n[tag]\n\tgpgsign = true\n")
        hooks = os.path.join(scratch, "hooks")
        for hook in ("pre-commit", "commit-msg"):
            write(os.path.join(hooks, hook), "#!/bin/sh\nexit 1\n")
            os.chmod(os.path.join(hooks, hook), 0o755)
        signing = {"GIT_CONFIG_GLOBAL": gitconfig, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": hooks}
        with Patched(signing):
            try:
                s = job(shell, "freeze")
                r.expect("the fixture ignores the contributor's signing and hooks", ok(not s.failures, s.failures[:2]), True)
                r.expect("the blocks ignore the contributor's git config", ok(s.env.get("GIT_CONFIG_GLOBAL") == os.devnull and s.env.get("GIT_CONFIG_NOSYSTEM") == "1" and "GIT_CONFIG_COUNT" not in s.env, [s.env.get(k) for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_COUNT")]), True)
            except Exception as e:
                r.expect("the fixture ignores the contributor's signing and hooks", (1, repr(e)), True)

        def broken(self):
            raise RuntimeError("fixture broke")
        with Patched(attrs=[(Suite, "make_repos", broken)]):
            try:
                s = job(shell, "freeze")
                r.expect("a fixture that breaks is a failed check, not a traceback", ok(any("fixture broke" in f for f in s.failures), s.failures), True)
                shutil.rmtree(s.base, ignore_errors=True)
            except Exception as e:
                r.expect("a fixture that breaks is a failed check, not a traceback", (1, repr(e)), True)

        derive = globals().get("angles")
        fake = os.path.join(scratch, "skills")
        for d in ("review-b", "review-a", "swarm-review"):
            os.makedirs(os.path.join(fake, d))
        write(os.path.join(fake, "review-c.md"), "")
        r.expect("the angles come from the skill directories", ok(derive and derive(fake) == ["a", "b"] and ANGLES == derive(SKILLS), "no derivation"), True)
        left = [b for b in made if os.path.exists(b)]
        r.expect("passing self-tests leave no temp dir behind", ok(r.failures or not left, left), True)
    finally:
        tracked.__exit__()
        shutil.rmtree(scratch, ignore_errors=True)
    return r


def main():
    shells = sys.argv[1:] or [sh for sh in ("bash", "/bin/bash", "zsh") if shutil.which(sh)]
    seen, unique = set(), []
    for sh in shells:
        real = os.path.realpath(shutil.which(sh) or sh)
        if real not in seen:
            seen.add(real)
            unique.append(sh)
    stop = noexec_preflight()
    if stop:
        print(stop)
        sys.exit(2)
    selftests = [harness(sh) for sh in unique]
    parts = ["freeze", "swarm-review", "check.sh"] + review_skills()
    jobs = [(sh, p) for sh in unique for p in parts]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2)) as pool:
        results = selftests + list(pool.map(lambda j: job(*j), jobs))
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
