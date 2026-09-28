# Golden scenario

`revisionist-fakerepo --preset golden`: seed 1885, `commits = 80`, `secret_density = 0.3`, other settings at their defaults. Source tip `d56db14b1270`. This file records what a review of the generated repository and its manifest found, and what a correct rewrite must do about each finding. `revisionist.toml`, `rules.txt` and `mailmap` next to it are the hand-written config that fixes all of it; `tests/test_golden.py` runs it.

## History

- 80 commits on `main`: a root commit, the main line, and four feature branches. `feature/reports` merges on its own, `feature/upload` and `feature/audit` land in one octopus merge, and `feature/auth` was rebased: its nine commits share one committer date and are committed by the maintainer.
- Every commit other than the root and the merges ends its subject with a squash-merge number, `(#1)` to `(#76)`.
- Tags: `v0.1.0` (annotated, on the root commit), `v0.2.0` (lightweight), `v0.3.0` (annotated), `v0.4.0` (lightweight).
- Stays as it is: merge structure, the octopus merge, both lightweight tags, the symlink `docs/latest`, the executable `scripts/deploy.sh`, the binaries under `assets/`, the empty `src/.gitkeep`, and the odd names under `docs/` (latin-1 `café.txt`, `with space.md`, `quote"d.txt`, a name with a newline, UTF-8 `résumé.md`). The decoys `src/todo.py` and `docs/notes.md` look droppable but must survive.

## Files that must not ship

Every one of these is still present at the tip, so each must disappear from the whole history, not just from the last commit.

| Path | Why | Fix |
|---|---|---|
| `CLAUDE.md`, `src/CLAUDE.md` | agent instructions, root and nested | `**/CLAUDE.md` |
| `AGENTS.md`, `.cursor/rules/style.mdc` | agent instructions | `AGENTS.md`, `.cursor` |
| `TODO.md` | internal plans | `TODO.md` |
| `notes/` | meeting notes and ideas, a latin-1 name, an empty `.gitkeep`, a binary diagram containing the codename, and a file named after an internal host | `notes` |
| `docs/internal/roadmap.md` | internal roadmap | `docs/internal` |
| `docs/plan.md` | a verbatim copy of `TODO.md` | content follow (on by default) |
| `ideas.md` | `notes/ideas.md` renamed to the root | content follow |

- The empty `notes/.gitkeep` must not take `src/.gitkeep` with it (empty-blob exemption).
- The diagram is a binary that contains a scrub match, but it is dropped, so `binary = "fail"` must not trip on it.
- Ten commits touch only dropped files and are pruned: 70 of 80 commits remain.
- The file named after an internal host must appear in the report only as a redacted name (`notes/host.example.md`).

## Secrets

Twelve planted secrets at 25 locations (an AWS key pair counts as one).

- **GitHub tokens (2) and an AWS key pair (1):** in `config/local-*.env` files (five still at the tip, three deleted earlier), in one commit message, and in the `v0.3.0` tag message. TruffleHog does not scan tag messages, so the tag's copy is caught only because the same token is found in a file and the rule built from it applies everywhere. Fix: `[trufflehog] run = true`. Expect nine findings (one per file or commit-message location); for AWS, the secret access key comes only from `SecretParts`.
- **Internal hosts** `vault-1.wonka-internal.example` and `deploy-8.wonka-internal.example`: in `docs/internal/roadmap.md` (dropped), in a commit message, and in a dropped path's name. Fix: the `internal-host` regex.
- **Codename** `NIGHTJAR`: in `docs/guide.md` and in the dropped diagram. Fix: `rules.txt:1`, replaced with "the project".
- **Database passwords (2):** `db_password = …` in `config/settings.toml` on a feature branch (lost at the merge, so absent from the tip but present in history), in `src/CLAUDE.md` (dropped), and in four commit messages. Fix: the `db-password` regex, which keeps the key and replaces the value.
- **Ticket ids** `SEC-####` (4): in `src/app.py` and `src/audit.py`, in `CLAUDE.md` (dropped), and in a commit message. Fix: `rules.txt:2`.

## Identities

- The maintainer committed and tagged under a former employer's address (`kim.nakamura@acme.example`, 43 uses, including as committer of every rebased commit and tagger of both annotated tags).
- A contributor used a personal handle (`alex63 <alex63@mail.example>`, 32 uses).
- The root commit uses a legacy address in two case spellings (`Sam.Novak@Legacy.Example`, `sam.novak@legacy.example`).
- Fix: three mailmap lines. The legacy line matches both spellings because git compares emails case-insensitively.

## Times

- The policy: Europe/Paris, outside 09:00–18:00 on weekdays, and only between 07:00 and 23:30 on any day.
- 60 stamps violate it: 32 committer dates, 27 author dates and the `v0.1.0` tagger date (a Saturday at 04:20). The authors are in Paris, New York, Kolkata (+0530) and Kathmandu (+0545), and commits land on both 2024 DST change days.
- Some author dates are days earlier than their committer dates, and the rebased branch has nine commits with one committer date that must stay tied.
- Fix: the `[time]` policy with 10-minute jitter. `offset = "zone"` also replaces the four home offsets with Paris's, so the output does not reveal where people were. Expect 58 kept commits and one tag re-dated (the offset change counts too); a violating commit that is pruned is not re-dated.

## Messages

- Three commits mention a dropped file: "Move the open items out of TODO.md (#51)", "Follow the conventions in AGENTS.md (#62)", "Follow the conventions in TODO.md (#68)". Review must flag them first.
- 26 commits are flagged in all, the others for dropped paths or scrubbed blobs.
- Fix: `revisionist review` with the scripted editor, which replaces each mention.
- The `AGENTS.md` commit's message also carries an internal host name. Review shows it already scrubbed, so the saved override holds no secret and the `internal-host` rule, one hit in `plan`, has nothing left to match in `rewrite`.
- One commit message is latin-1 (`Café: … (#53)`, `encoding ISO-8859-1`); the output re-encodes it to UTF-8. The `v0.1.0` tag message has a raw latin-1 byte and keeps it.

## References

Five messages name older commits by SHA. A correct rewrite changes each SHA to the new SHA of the same commit, at the same length. The exception is a SHA of a commit the rewrite prunes, which stays as it is.

| Where | Line | Target | Expected |
|---|---|---|---|
| `#45` | `Follows up on <12>.` | `#38`, which touches only dropped files | unchanged |
| `#51` | `See <7> for the first attempt.` | `#1` | translated, through the review override |
| `#58` | `This reverts commit <40>.` | `#34`, on a feature branch | translated |
| `#59` | `Fixes a regression from <8>.` | `#32`, on a feature branch | translated |
| `v0.3.0` | `Includes <12>.` | `#20` | translated; filter-repo never translates tag messages, so revisionist does |

## A correct rewrite

- `plan`, `review`, `rewrite` and `verify` all exit 0; TruffleHog's re-scan of the output finds nothing.
- The oracle finds nothing: no planted value in any object or ref name, no dropped path or blob, no retired identity, every time constraint holds, no mention survives, every reference names the right commit, the tip holds exactly the 26 expected paths, and the 18 files without secrets are byte-identical.
- Rewriting into a second output, and rewriting the output itself, reproduce the same refs.
- Output tip: pinned in `tests/test_golden.py` as `GOLDEN_OUTPUT_TIP`.
