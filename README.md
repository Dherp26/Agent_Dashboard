# PR Review Board

A local dashboard for reviewing Bitbucket Cloud pull requests with Claude Code. It runs on your own machine,
lists the PRs waiting for your review, shows each diff grouped by kind of change and by call chain, and has
Claude review every new commit automatically. Optionally it posts the review as PR comments and emails you
when a PR needs your attention.

Stdlib Python only. No database, no build step.

## Screenshots

### PR Review Board

![Board overview](screenshots/01-board-overview.png)

Open PRs waiting for your review, with CI state, AI review status, and safe-to-approve verdict.

### PR Detail

![PR detail](screenshots/02-pr-detail.png)

AI review findings, diff sections grouped by kind (DTOs, OpenAPI, schema, logic flow, tests, config).

### PR Actions

![PR actions](screenshots/03-pr-actions.png)

Call chains, inline review notes, and the action drawer (ask agent, re-run review, comment, approve, merge).

### Agent Dashboard

![Agent Dashboard](screenshots/04-agent-dashboard.png)

Supervisor agent, Task Runner pipeline, and task history.

### Helper Agents

![Agent cards](screenshots/05-agent-cards.png)

Read-only helper agents: PR Triage, Jira Planner, Pre-push Checker, Upstream Status, Tech-debt Drafter, Code Explorer.

## Features

- **Review board** (`/review`): every open PR where you are a reviewer, with CI state and AI review status.
  Diff sections: DTOs/enums, OpenAPI yaml, schema/migrations, logic flow, tests, config.
- **Logic flow**: every changed Java method, arranged as call chains from controllers and event handlers.
- **Auto AI review**: each new head commit is reviewed once by `claude -p`, one PR at a time.
  Findings appear inline on the diff.
- **AI comments** (optional): a summary comment, plus inline comments for blocker/major/minor findings
  on added lines. Every comment is marked as an automated review, not a human approval.
- **Same change, reviewed once**: PRs that carry the same change on other branches (several targets,
  cherry-picks) reuse the review instead of running the AI again. A close relative, such as a conflict
  resolution, gets a review of only what differs.
- **Safe to approve verdict**: every PR shows `✓ Safe to approve` or `✗ Not safe to approve` (hover for the reasons), and the PR page opens with a banner listing them. Safe means the AI asks for no closer look, CI passed and the PR is not a draft. It is advice only; nothing is approved for you.
- **Ready to approve**: PRs the AI found safe and whose CI is green are listed first. Tick them and approve
  them in one go. The AI never approves on its own.
- **Email escalation** (optional): one email per change when a PR needs a closer check, is ready for your
  approval, or keeps failing review. Set it up from the **Email** button in the board header.
- **Actions**: comment, request changes, approve, approve + merge. Every write needs a button press.
- **Agents** (`/agents`): read-only helper agents (PR triage, ticket planner, pre-push checker,
  tech-debt drafter, code explorer) and a supervisor that audits their runs.
- **Task Runner** (`/agents`): a ticket goes in; you confirm where it goes (prefilled from its Fix Version), approve a
  plan, and get a tested, independently reviewed local branch plus a PR draft.
- **Ready to push**: finished tasks with suggested upstream targets, each checked for conflicts and dragged
  commits. Tick and push them in one go; nothing is pushed until you press the button.

## Requirements

- Python 3.10+ (stdlib only), `git`, `curl`
- [Claude Code](https://claude.com/claude-code) CLI (`claude`) logged in
- A Bitbucket Cloud access token in a curl config file
- Optional: `notify-send` for desktop notifications, a JDK for `tools/javatest.sh`

## Setup

1. Store your Bitbucket token in a curl config file, readable only by you:

   ```
   mkdir -p ~/.config/bitbucket && chmod 700 ~/.config/bitbucket
   printf 'header = "Authorization: Bearer <your-token>"\n' > ~/.config/bitbucket/curl.cfg
   chmod 600 ~/.config/bitbucket/curl.cfg
   ```

2. Create your config and fill it in:

   ```
   cp config.example.json config.json
   ```

   | Key | Meaning |
   |---|---|
   | `bitbucket.workspace` | Bitbucket workspace slug |
   | `bitbucket.me_uuid` | Your Bitbucket user uuid, with braces (`GET /2.0/user` → `uuid`) |
   | `bitbucket.me_account_id` | Your Atlassian account id, so you are left out of default reviewers |
   | `repos` | Repo slug → path of your local clone |
   | `board_repos` | Repos whose PRs appear on the board |
   | `default_reviewers` | Repo → reviewer account ids for PRs the Task Runner opens |
   | `worktree_root` | Where the Task Runner creates its git worktrees |
   | `jira_cloud_id` | Optional, passed to agents that read Jira through the Atlassian MCP tools |

3. Start it **from a normal terminal**. Inside a Claude Code session, `claude -p` refuses to run nested,
   so every review would fail.

   ```
   ./start.sh
   ```

   Then open <http://localhost:8765/review>.

## Auto AI review

Auto review is on by default. Every 2 minutes the server re-reads the board. Each PR waiting for you whose
head commit has no review yet is reviewed, one at a time, so a new push gets a new review.

- Draft PRs and PRs you already approved are skipped.
- PRs from the same branch at the same commit share one review.
- A failed review is retried once per commit.

Each review ends with a `## Human` line: `NEEDS-CHECK: why` or `READY-TO-APPROVE: why`. A blocker or major
finding always counts as needs-check.

Badges on the board: `AI queued`, `AI reviewing…`, `AI: 3 (1 major, 2 nit)`, `AI failed`, plus `needs check` or
`ready to approve`.

**AI comments.** The header button turns them on or off; they are on by default. Comments are posted from your
Bitbucket account, so they appear under your name.

- One summary comment per PR and commit.
- Inline comments only on added lines.
- Results of a manual "Re-run review" are never posted automatically.

**Email.** Click **Email: not set up** in the board header. Fill in where notifications go (one or more
addresses, comma-separated) and the sending SMTP account, press **Save**, then **Send test email**. For Gmail,
use an App Password (Google Account → Security → 2-Step Verification → App passwords), not your account password.
Settings are saved only on this machine, in `~/.config/pr-review/email.json` (chmod 600). The password is never
sent back to the page, and leaving it empty keeps the saved one. Values with quotes or line breaks are rejected.
Mail goes out through `curl smtps://`. Without settings, emails are skipped and logged.

**State and environment.** State lives in `data/autoreview.json`: `enabled`, `post_comments`, `email_on`,
`attempts`, `posted`, `emailed`.

| Variable | Effect |
|---|---|
| `PR_AUTO_REVIEW=0` | Start with auto review off when no setting is saved |
| `PR_AUTO_REVIEW_INTERVAL` | Seconds between board checks, default 120 |
| `PR_REVIEW_EMAIL_CFG` | Path of the email config |
| `PR_REVIEW_PORT` | Port to listen on |
| `PR_BOARD_CONFIG` | Path of `config.json` |
| `PR_REVIEW_JIRA_CFG` | Path of the Jira settings |
| `BITBUCKET_CURL_CFG` | Path of the curl config with your token |
| `BITBUCKET_ME` | Your Bitbucket user uuid, overrides the config |

Every review is one `claude -p` run, so tokens are spent on every new commit.

**Same change on several branches.** A change often goes out as several PRs: one branch with several
targets, or cherry-picks such as `PROJ-12_2` and `PROJ-12_3`.

- Each PR's diff gets a content id (`git patch-id --stable`), kept in `data/reviews/by_patch.json`.
- Same id as a reviewed PR: the review is copied with no new AI run. Inline findings are moved to the line with the
  same code, and the comment says "Same change as #N". The board shows `↺#N`.
- Different id but the same ticket key in the branch name: the AI gets the earlier review plus `git range-diff`
  and reviews only what differs, such as a conflict resolution. The board shows `Δ#N`.
- Otherwise: a full review.
- One email per change, not per branch.

Identical code can still break on another target, so a PR shows under "Ready to approve" only when its own CI
is green.

**Ready to approve.** PRs whose latest auto review says `READY-TO-APPROVE`, that you have not approved yet,
are listed first on the board with the AI's reason. Tick them (or "select all"), then press **Approve selected**.
It asks for confirmation and approves each one on Bitbucket as you. The AI never approves on its own. The
"Ready for your approval" email starts with a link straight to that PR on the board.

## Panel actions

| Button | Effect |
|---|---|
| Ask agent | Local only. `claude -p` in the repo, one resumable session per repo and branch |
| Re-run review | Agent reviews the head commit. The result is saved per commit in `data/reviews/` |
| Comment on PR | Posts the text to every ticked PR. Inline if you clicked a diff line number |
| Request changes / Approve | Optional comment, then the action |
| Approve + merge | Approve, then merge with the repo's default strategy. The source branch is kept |

"Applies to" lists every open PR from the same source branch (one branch, several targets).

## Task Runner

On the Agents page (`/agents`), type a ticket key (plus any notes), pick the repo, and press **Start task**.
Tick **Skip plan** for small tickets.

**1. Where it goes.** A dialog asks where the change goes, prefilled from the ticket's Fix Version in Jira:

- Base branch (`1.4.0_RC1`, `1.4` or a full name).
- New branch: the ticket key, or `_2`, `_3` when that branch already exists.
- PR targets.

Branch specs are resolved against `git ls-remote origin`: an exact name wins, and `1.4` picks the highest
`release/1.4*` or `hotfix/1.4*`. Chips offer the newest release branches. If the ticket has no Fix Version or several,
or Jira is not set up, the field stays empty and you must choose: the release is never guessed and never defaults to
`dev`. A target that differs from the Fix Version shows a warning.

**2. Pipeline** (`taskrunner.py`, one task at a time):

1. **setup**: a worktree `<worktree_root>/<repo>__<branch>` on a new branch from `origin/<base>`. Your own
   checkouts are never touched.
2. **plan** (unless skipped): a read-only session writes the plan (changes, decisions, tests, risks) and one numbered
   list of open questions. Answer them, then **Approve plan & build**, or **Revise plan**.
3. **build**: writes code and tests, runs `tools/javatest.sh`, commits locally. It can still stop as `needs-input`
   with questions.
4. **review**: a fresh read-only session reviews `origin/<base>...HEAD`.
5. **fix**: confirmed findings are fixed and re-tested, then reviewed again (at most 2 rounds).
6. **pr**: drafts the title and description from `.claude/templates/pull-request.md` if the repo has one.
7. **ready**: nothing has left your machine yet.

**Stop** ends the running stage; **Retry** continues a failed task. The ticket text read from Jira is put into the
plan and build prompts, so agents do not need Jira tools of their own.

**3. Ready to push.** Finished tasks appear as cards at the top of the Agents page. Each card shows the branch,
commits, review verdict and the PR targets, plus suggested upstream branches:

- later releases of the same line, and branches built on the same release (`<other>_<version>`), then `dev`;
- each one checked locally with `git merge-tree` for **conflicts** and for **dragged commits** (other commits a PR
  from this branch would bring along).

Clean targets are ticked; a conflicting or dragging one is left unticked and marked "needs a `_2`". Edit the PR text
with **Open**, tick tasks and targets, then **Push selected**: after a confirmation it pushes each branch and opens
one PR per target, with your default reviewers. Agents themselves can never push: `git push/reset/checkout/switch/
rebase/stash` are denied, and pushing only happens in the server when you press the button.

### Jira setup

Press **Jira: not set up** next to **Start task**. Enter your Jira site (`your-company.atlassian.net`), your
Atlassian email and an API token (id.atlassian.com → Security → API tokens), then **Test** with a ticket key.
Settings are saved only on this machine in `~/.config/pr-review/jira.json` (chmod 600), the token is never sent
back to the page, and requests go straight to your Jira site over HTTPS (`curl`). Without Jira, the Task Runner
still works; you choose the base yourself.

**Fallback through the Atlassian connector.** When the REST call fails (for example `your IP address is not listed
in the IP allowlist`) or no token is set up, the board reads the ticket through headless `claude -p` with only the
Atlassian MCP tool `getJiraIssue` allowed, the same way Claude reads Jira in a chat: Atlassian's servers make the
call, so the site's IP allowlist does not block it. It needs `jira_cloud_id` in `config.json`, a claude.ai login on
this machine with the Atlassian connector connected, and the server started outside Claude Code. It takes ~15 s
per ticket (cached 10 min) and the **Test** answer shows `"source": "mcp"`.

## Security

- Binds to `127.0.0.1` only. Every POST needs a per-start token embedded in the page, and the Host header must
  be localhost, so other websites cannot press the buttons.
- Tokens and passwords stay in files under `~/.config` (chmod 600). Nothing secret is stored in this folder.
- `data/` holds review texts and chats that contain your code. It is git-ignored; keep it that way.

## Files

| File | Role |
|---|---|
| `server.py` | HTTP server, Bitbucket calls, review jobs, auto review, comments, email |
| `javaflow.py` | Java method extraction and call chains |
| `agents.py` | Agent definitions, runs, scheduler, supervisor |
| `taskrunner.py` | Task Runner pipeline, branch resolution, upstream checks |
| `jira.py` | Reads Jira issues over the REST API with your token |
| `config.py` | Loads `config.json` |
| `static/` | The two pages |
| `tools/javatest.sh` | Compile and run JUnit 5 tests without Maven, using the jars in `~/.m2` |

## License

MIT, see [LICENSE](LICENSE).
