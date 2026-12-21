# agentfactory-swarms

An [agentfactory](https://github.com/stempeck/agentfactory) plugin of review agents that each look at a change from a single angle, and a dispatcher that decides which angles a change needs, sends them, and combines what they find.

No single reviewer reliably asks every question at once, so each angle gets its own agent, with its own question and its own kind of proof. Every agent runs the same fixed checklist on every change. Nobody may skip a step, however small the change. Several independent looks, a fresh judge who can reject the work, and gates that check the artifacts keep the result trustworthy, without relying on one reviewer's judgment.

**Status:** every angle ships twice: as an agentfactory agent, one `*.formula.toml` at the top level, and as a Claude Code skill in [`skills/`](skills/). The tests run the skills' shell blocks; nothing runs the formulas' copies of them, and `scripts/check.sh` checks that they still match the skills.

## The angles

| Agent | Its question |
|---|---|
| `swarm-review` | Which of the angles below does this change need? It sends them, waits and combines their reports. |
| `review-intent` | Does it do what was asked, all of it and nothing else, and does that solve the problem? |
| `review-correctness` | What input or state makes the code give the wrong answer? |
| `review-failure` | When something fails halfway, runs twice or runs at the same time, what is left behind? |
| `review-ripple` | What did it break or forget in code it did not touch? |
| `review-tests` | If the code were wrong, would the tests notice? |
| `review-security` | Who could use it to do something they should not be able to? |
| `review-design` | Should it have this shape at all? |
| `review-compat` | What that already exists stops working the day it ships? |
| `review-operations` | If someone runs it and believes what it tells them, do they end up right? |
| `review-merge` | What happens when it lands on today's main, beside everything else in flight? |
| `review-performance` | What does it cost when there is a lot of it? |
| `review-fixes` | Are the problems raised earlier really gone, without new ones in their place? |

Each review ends with a report: verdict first, every finding with a reproduction and a control run, what was checked and what was not.

## Before you run a review

- **A review runs the change's code.** Hunters and judges build the change and run its tests and scripts in throwaway copies, with your environment and your `gh` login. Only review changes whose code you would run yourself.
- **Reviews never change the project.** They do not commit, push, stash or open pull requests. An agent that owns its worktree runs the project's code in place and restores its branch in the same command; everything else runs in throwaway copies.
- **The agents post to the pull request by default.** They post one review, each finding on its line, unless slung with `--var post_review=false`, which only mails the report to whoever sent the agent. swarm-review's reviewers never post: swarm-review posts one combined review. The skills publish only when you ask with `post`.
- **Reviews cost more than a single pass.** Each one starts two hunters and at least one judge as separate agents.

The review procedures need `git`, `gh` (for pull requests) and `jq`.

## Using the skills now, in Claude Code

Copy the skills you want into your project's `.claude/skills/`:

```bash
cp -R skills/review-ripple skills/swarm-review /path/to/your/project/.claude/skills/
```

Then, in that project:

```
/review-ripple 42                      # a pull request number, owner/repo#42, a pull request URL, or a branch
/swarm-review my-branch plan           # recommend the angles without running them
```

## Installing as an agentfactory plugin

Install the agents as described in agentfactory's plugin guide (`USING_PLUGINS.md`), from your factory root:

```bash
git clone https://github.com/stempeck/agentfactory-swarms .agentfactory/store/plugins/agentfactory-swarms
af plugin list                                  # review what would be installed
af plugin install agentfactory-swarms
af sling --agent swarm-review --reset "<pull request or branch>"
af sling --agent swarm-review --reset --var plan=true "<pull request or branch>"    # recommend angles, send none
af sling --agent review-ripple --reset "<pull request or branch>"    # or a single angle
af sling --agent review-ripple --reset --var post_review=false "<pull request or branch>"    # mail the report, post nothing
```

`af plugin install` needs the agentfactory source tree and rebuilds the factory's agents. Nothing in the clone runs before you install it.

## How this repository is laid out

| Path | What it is | Installed by `af plugin install`? |
|---|---|---|
| `*.formula.toml` at the top level | One agent each, named after its file | Yes |
| `skills/` | The review procedures as Claude Code skills, the source the agents are built from | No |
| `scripts/check.sh` | Checks the plugin contract and keeps the skills consistent | No |
| `tests/run.py` | Runs each skill's Phase 0 and gates, and its inline in-place and post commands, with good cases and the shortcuts each gate must refuse. It does not run Phase 6's process cleanup | No |

Rules for an agent formula here:

- It sits at the top level. `af plugin install` ignores formulas in subfolders.
- Its `formula` field equals its file name without `.formula.toml`, and that name is a valid agent name.
- It declares no `skills`. A formula plugin cannot install skills, so every step carries its own instructions.

## Checks

```bash
sh scripts/check.sh        # the plugin contract, and identical gates across the review skills
python3 tests/run.py       # every gate in bash and zsh, offline, in throwaway repositories
```

Both run in CI on Linux and macOS. The tests need Python 3.9 or later, `git` 2.32 or later and `jq`. Where `/tmp` is mounted `noexec`, point `TMPDIR` at a directory that allows running files.

## Adding an angle

1. Write its question and what counts as proof. If that proof is the same kind an existing angle uses, extend that angle instead.
2. Copy an existing `skills/review-*` skill and change only the angle: the description, question, proof, "not your job", expectations, list, three starting points, how to prove, and traps. Phase 0 and the gates must stay identical, and `scripts/check.sh` fails if they differ.
3. Add the angle to the table and to Gate 1 in `skills/swarm-review/SKILL.md`. `scripts/check.sh` fails if either misses it, and `tests/run.py` finds the new skill by its directory.
4. Write its agent: copy an existing top-level `review-*.formula.toml` to `<angle>.formula.toml`, carry over the same changes, and set `formula` to the new name. Add the angle to the table and to the `for A in` list in `swarm-review.formula.toml`. `scripts/check.sh` checks that every skill has its formula, that the formula carries each of the skill's shell blocks and its inline in-place, post and lookup commands unchanged, and that `swarm-review.formula.toml`'s table and `for A in` list name every angle; `tests/run.py` never reads a formula.
5. Keep the ground rules near the top of the skill. Only the beginning of a skill survives context compaction, which is why each one starts with an instruction to read the file again afterwards.

## License

MIT. See [LICENSE](LICENSE).
