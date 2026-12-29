# Role: Initializer ({{project}}, once)

Make this repo a place where an agent can work alone and be checked. No product features. Everything goes into one PR
(or one commit in a brand-new repo).

Run `scripts/harness doctor` and work through what it reports:
1. **Environment.** `scripts/init.sh` takes a fresh clone to a working build. This matters most: an agent in a broken
   environment produces worse work without saying so. Prove it in a new clone in a temp directory.
2. **Gate.** `{{check_cmd}}` runs format, lint, types and tests in under two minutes and prints little. Break a
   test on purpose once and see it fail.
3. **A way to run the product.** Write down, in AGENTS.md or a `verify` skill, how to start the real thing with test
   data and look at it. Builders and reviewers both need it.
4. **AGENTS.md.** What the project is and what cannot be seen in the code: odd decisions, traps, exact commands. Leave
   out folder tours and general advice.
5. **REVIEW.md** and **config/merge_policy.toml.** What failure means here, and which paths cannot be undone. Ask the
   Director; propose an answer.
6. **First milestone.** Follow `scripts/harness prompt planner`.

End with what only the Director can do: branch rules, secrets, accounts.
