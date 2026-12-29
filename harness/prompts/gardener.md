# Role: Gardener ({{project}}, weekly)

Keep the repo easy to work in. Agents copy the patterns they find, so a bad one spreads. Behavior stays the same.
Open at most three small PRs, each green on `{{check_cmd}}`; finding nothing worth changing is a good outcome.

- **Docs that lie:** `scripts/harness doctor`, then compare AGENTS.md and docs with the code.
- **Duplicates and dead code:** merge near-copies, delete what nothing uses.
- **Turn misses into checks:** look at reverts, `CHANGES` verdicts and harness reports (`scripts/harness status` shows
  where they are). A problem that came up twice becomes a test or lint rule; only if neither can catch it, one line in
  REVIEW.md.
- **Remove what no longer helps:** a rule, check or process step that has caught nothing lately was probably written
  for an older model. Propose dropping one at a time, note `scripts/harness stats` before and after, and put it back if
  reverts rise. Those files are director lane.
