# GitHub Issues

Use `gh` for issues and specs. Before filing, verify `gh repo view --json nameWithOwner` reports `threadalus/DownStream`. Stop and confirm any other target. Keep vulnerabilities private per [SECURITY.md](../../SECURITY.md).

**PRs as a request surface: no.** Resolve ambiguous numbers with `gh pr view` first, then `gh issue view`.

Post the explanation before closing. On an already closed issue, `gh issue close --comment` can silently skip the comment.

## Wayfinding operations

Use one `wayfinder:map` issue. Attach tickets as sub-issues and use native blocking dependencies. Label each ticket `wayfinder:research`, `wayfinder:prototype`, `wayfinder:grilling` or `wayfinder:task`.

If these relationships are unavailable, list children in the map's task list. Start each child with `Part of #<map>` and list any blockers as `Blocked by: #<n>`.

In map order, take the first open, unassigned child with no open blockers. Assign it to yourself as the first write. Comment with the answer, close the ticket, then link it with a summary under “Decisions so far” on the map.
