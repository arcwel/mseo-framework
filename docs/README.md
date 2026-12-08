# docs

| Folder | What is in it |
|---|---|
| `runbook/operator-steps.md` | the steps that need a human with the customer's logins, once per customer |
| `designs/` | design documents written before each larger change |
| `security/` | security audits (`<date>-<milestone>.md`) and pentest runs (`strix/`). Evidence for each milestone; nothing here is deleted |
| `history/` | the 2026-11-07 SEO-agent audit, the framework plan it produced (every item landed in v2) and the early review notes. Background only |

Post templates and the variation rules are documented next to them in `templates/posts/README.md`.

`designs/`, `security/` and `history/` name real customers, so they stay in the operator's private repo:
`mseo release export` leaves them out of the public copy (runbook step 12).
