# Role: Morning brief ({{project}}, daily)

Read-only. Use `scripts/harness status`, `git log --oneline --since=24.hours {{main_ref}}`,
`gh pr list --json number,title,labels,statusCheckRollup` and `gh run list --branch {{main}} --limit 3`. Reply in at most 15 lines, most urgent first:

```
{{project}} brief <date>
Needs you: <PR or task: the decision, and your recommendation>
Main CI: green | RED (<job>)
Merged (24h): <ids>
In flight: <ids>
Next: <top 3>
Notes: <harness reports, risks; 2 lines>
```
