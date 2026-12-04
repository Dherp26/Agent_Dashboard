# PR Review Board

A local web page for reviewing Bitbucket pull requests with help from Claude Code. It lists the PRs waiting
for your review, shows each diff grouped by kind of file and as Java call chains, runs an AI review on every
new commit, and lets you comment, approve or merge from one place. A second page runs read-only helper agents
and a Task Runner that takes a ticket to a tested local branch and a PR draft.

Everything runs on your machine, as you: your Bitbucket token, your git clones, your Claude Code login.
Nothing is pushed, approved or posted unless you press a button (or turn on an automatic option yourself).

Stdlib Python only, no `pip install`.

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

## Requirements

- Linux or macOS, Python 3.9+, `git`, `curl`.
- [Claude Code](https://claude.com/claude-code) CLI on `PATH`, logged in (`claude` works in a terminal).
  Every AI review and agent run is a `claude -p` call billed to that login.
- A Bitbucket Cloud API token that can read PRs and, for the write buttons, comment, approve and merge.
- Local clones of the repos you review, with `origin` pointing at Bitbucket.
- Optional: Jira Cloud (ticket text and Fix Version for the Task Runner), an SMTP account for email,
  `notify-send` for desktop notifications, a JDK and a filled `~/.m2` for `tools/javatest.sh` (Java repos).

## Configuration

Everything you have to set, at a glance. Only the first four rows are required to see your PRs.

| # | What | Required | Where it lives | How |
|---|---|---|---|---|
| 1 | Claude Code login | Yes | Claude Code itself | Run `claude` once and log in |
| 2 | Bitbucket API token | Yes | `~/.config/bitbucket/curl.cfg` (chmod 600) | Step 1 below |
| 3 | Your Bitbucket ids | Yes | `config.json` (`me_uuid`, `me_account_id`) | Step 2 below |
| 4 | Workspace and repos | Yes | `config.json` (`workspace`, `repos`, `board_repos`) | Step 3 below |
| 5 | Default PR reviewers | For Task Runner PRs | `config.json` (`reviewers`) | Step 3 below |
| 6 | Worktree folder and copied files | For Task Runner | `config.json` (`worktree_root`, `worktree_copy_files`) | Step 3 below |
| 7 | Jira | Optional | `~/.config/pr-review/jira.json`, set from the page | Step 5 below |
| 8 | Email notifications | Optional | `~/.config/pr-review/email.json`, set from the page | Step 6 below |
| 9 | Automatic behaviour, review model and token limit | Optional | `data/autoreview.json`, set from the page | Step 7 below |
| 10 | Port, paths, intervals | Optional | Environment variables | Step 8 below |
| 11 | Microsoft Teams notifications | Optional | `~/.config/pr-review/teams_webhook` (chmod 600) | Step 6b below |

### Step 1. Bitbucket token

Create an API token in Bitbucket with read access to pull requests and repositories, plus write access to pull
requests if you want the comment, approve, merge and Task Runner push buttons. Save it as a curl config file only
you can read:

```
mkdir -p ~/.config/bitbucket
printf 'header = "Authorization: Bearer %s"\n' 'YOUR_TOKEN' > ~/.config/bitbucket/curl.cfg
chmod 600 ~/.config/bitbucket/curl.cfg
```

For an app password, write `user = "username:app_password"` instead of the header line. The token never goes
into `config.json` or the page.

### Step 2. Your Bitbucket ids

```
curl -s -K ~/.config/bitbucket/curl.cfg https://api.bitbucket.org/2.0/user
```

Copy `uuid` (with the braces) and `account_id` from the answer.

### Step 3. config.json

```
cp config.example.json config.json
```

| Key | Required | Meaning |
|---|---|---|
| `workspace` | Yes | Bitbucket workspace slug, as in `bitbucket.org/<workspace>/<repo>` |
| `me_uuid` | Yes | Your uuid, braces included. The board lists open PRs where this user is a reviewer |
| `me_account_id` | Recommended | Your account id, so the Task Runner never adds you as a reviewer of your own PR |
| `repos` | Yes | Repo slug → path of your local clone (`~` is expanded). Each clone needs `origin` on Bitbucket |
| `board_repos` | No | Repos shown on the board. Default: all of `repos`. The first one is the default repo |
| `discover_repos` | No | `true` puts every repo of the workspace your token can see on the board, checked hourly. A repo without a clone next to your other clones is cloned into `data/clones/<slug>` (`--filter=blob:none`, using the same git credentials as your first repo). Default `false` |
| `no_ai_repos` | No | Regex of repos listed on the board but never sent to the AI automatically, because config repos can hold secrets. Default `.*-config`. Their PRs show `AI off`; review them yourself |
| `reviewers` | No | Repo slug → list of account ids added as reviewers when the Task Runner opens PRs |
| `worktree_root` | No | Folder for Task Runner worktrees. Default `~/pr-board-worktrees` |
| `worktree_copy_files` | No | Untracked files, relative to the repo root, copied into each new worktree (e.g. `src/main/resources/application-local.properties`) |
| `bitbucket_curl_cfg` | No | Path of the file from step 1. Default `~/.config/bitbucket/curl.cfg` |
| `jira_site` | No | e.g. `your-company.atlassian.net`. Used when Jira is read through the Claude Atlassian connector |
| `jira_cloud_id` | No | Jira cloud id, passed to the agents as a hint. Default: `jira_site` |
| `ticket_example` | No | Ticket key shown in placeholders. Default `PROJ-123` |
| `review_model` | No | Starting Claude model for PR reviews: `opus`, `sonnet`, `haiku`, a full model id, or `""` for the Claude Code default. Later changed from the page |

`config.json` is in `.gitignore`. It holds no secrets, but it does hold your ids, so do not commit it.

### Step 4. Run

Start it from a normal terminal, not from inside Claude Code (`claude -p` refuses to start nested in another session):

```
./start.sh
```

Open <http://localhost:8765/review> for PRs and <http://localhost:8765/agents> for agents and the Task Runner.
After changing `config.json` or any `.py` file, stop the server and start it again.

### Step 5. Jira (optional)

Used by the Task Runner to read the ticket text and its Fix Version. On the Agents page press **Jira: not set up**,
enter your site, Atlassian email and an API token (id.atlassian.com → Security → API tokens), then **Test** with a
ticket key. If the REST call fails (for example an IP allowlist), the board falls back to the Claude Atlassian
connector, which needs `jira_site` and the connector enabled in your Claude account. Without Jira you pick the
base branch yourself.

### Step 6. Email (optional)

On the review page press **Email: not set up**: recipients, SMTP server (`smtps://host:465`), user, app password
and from address, then **Send test email**. For Gmail use an App Password. Without it, emails are skipped.

### Step 6b. Microsoft Teams (optional)

Posts a card to a Teams channel or chat when a review is final (✅ ready to approve, ⚠️ needs your check, ❌ failed
after its retries) and when the board auto-approves a PR. One card per branch and commit; each card links to the PRs.

1. In Teams, open the channel or chat → **Workflows** → template **"Post to a channel when a webhook request is
   received"** (or "Send webhook alerts to a chat"), and copy the webhook URL it gives you.
2. Save it on one line, readable only by you. The URL contains its own secret signature, so keep it out of
   `config.json` and git:

```
mkdir -p ~/.config/pr-review
printf '%s' 'YOUR_WEBHOOK_URL' > ~/.config/pr-review/teams_webhook
chmod 600 ~/.config/pr-review/teams_webhook
```

3. Restart the board. The header shows **Teams: ON**; press it to turn the posts off or on. The board never logs
   the URL and passes it to curl on stdin.

### Step 7. Automatic behaviour (optional)

Header buttons on the review page, saved in `data/autoreview.json`:

| Button | Default | Effect |
|---|---|---|
| Auto AI review | On | Reviews each new commit of PRs waiting for you (one `claude -p` run per commit, so it costs tokens) |
| AI comments | On | Posts the review on Bitbucket from your account, marked as automated |
| Auto approve if safe | Off | Approves, as you, PRs whose AI review is ready-to-approve with CI green. Never merges |
| Teams | On (once a webhook is saved) | Posts review results and auto-approvals to Teams. See step 6b |
| Token limit | Off | Weekly token budget for the board's own Claude runs. At the set percentage (default 80%) Auto AI review turns off and scheduled agents are skipped; it turns back on when usage drops below. See "Token limit" below |
| Review model | Claude Code default | Model for AI reviews and Ask agent: Opus (deepest), Sonnet (balanced), Haiku (fastest, cheapest). Applies to the next review; commits already reviewed are not reviewed again, use **Re-run review** for that. The model is saved with each review |

### Step 8. Environment variables (optional)

| Variable | Default | Meaning |
|---|---|---|
| `PR_REVIEW_PORT` | `8765` | Port of the page |
| `PR_REVIEW_CONFIG` | `./config.json` | Path of the config file |
| `BITBUCKET_CURL_CFG` | from `config.json` | Path of the Bitbucket curl config |
| `BITBUCKET_ME` | from `config.json` | Your Bitbucket uuid |
| `PR_REVIEW_JIRA_SITE` | from `config.json` | Jira site for the connector fallback |
| `PR_REVIEW_JIRA_CFG` | `~/.config/pr-review/jira.json` | Jira settings file |
| `PR_REVIEW_EMAIL_CFG` | `~/.config/pr-review/email.json` | Email settings file |
| `PR_REVIEW_TEAMS_WEBHOOK_FILE` | `~/.config/pr-review/teams_webhook` | File holding the Teams Workflows webhook URL |
| `PR_AUTO_REVIEW` | `1` | `0` starts with Auto AI review off when nothing is saved yet |
| `PR_AUTO_REVIEW_INTERVAL` | `120` | Longest wait between auto-review passes (a detected change or ↻ starts one at once) |
| `PR_WATCH_INTERVAL` | `120` | Seconds between checks for pushed commits, new or closed PRs and finished builds. One PR-list call per repo per check counts against the Bitbucket rate limit; on a 429 the watcher pauses 5 minutes |

### Java test runner (optional)

The Task Runner runs tests with `tools/javatest.sh`, which compiles a Maven project without Maven. It needs a JDK
and the project's dependencies already in `~/.m2` (run one normal Maven build first). Other languages: the build
agent still writes code, but you run the tests yourself.

## How to use

### Review a PR

1. Open <http://localhost:8765/review>. "Waiting for your review" lists open PRs where you are a reviewer.
   Loading or reloading the page, or pressing ↻, re-reads every PR and its CI from Bitbucket and re-checks
   Safe to approve at once. The line under the title shows when that last happened.
2. Pick the **AI review model** under the header (Opus, Sonnet, Haiku or the Claude Code default).
3. Click a PR. The left panel shows the PR, its CI state and the actions. The middle shows the files grouped by
   kind (DTOs, API docs, schema, logic flow, tests, config). Click a file to see its diff.
4. Read the AI review in the panel. With Auto AI review on it is already there; otherwise press **Re-run review**
   (or **▶ Review now** / **↻ Re-review** on the PR's row in the list).
   Findings are shown on the diff lines they point at.
5. Ask follow-up questions with **Ask agent**. It keeps the same session per branch, so it remembers the review.
6. Act: write a comment and press **Comment on PR**, **Request changes**, **Approve** or **Approve + merge**.
   Click a line number in the diff first to make the comment inline. Actions go to Bitbucket as you and apply to
   every PR ticked under "Applies to" (one branch, several targets).
7. A PR not in the list (for example one you are not a reviewer on) opens by number: pick the repo and type the
   PR number in the top bar.

### Approve the safe ones in bulk

PRs whose AI review says ready-to-approve, with green CI and not draft, appear first under **Ready to approve**.
Tick them (or "select all") and press **Approve selected**. Each PR is re-read from Bitbucket right before it is
approved; if it got a new commit, a failed build or was closed in the meantime it is skipped and the reason shown.
Approved PRs leave the list straight away, even while Bitbucket's own PR list still lags behind the approval.
Turn on **Auto approve if safe** only if your team accepts AI-gated approvals.

### When someone updates a PR

The board checks Bitbucket every 2 minutes (`PR_WATCH_INTERVAL`) for new commits, new or closed PRs and builds
that finished. On a change it refreshes the list and starts an auto-review pass straight away: a new commit loses
its Safe to approve badge until it is reviewed again, gets a fresh AI review (when Auto AI review is on), and is
re-checked for Safe to approve once its CI is green. The latest change is shown under the title. Checking costs no
tokens; only the review itself does.

### Keep the AI spend under control

1. Press **Token limit** under the header.
2. Tick **Use the token limit**, set the **weekly token budget** and the **percentage** at which to pause
   (for example 5,000,000 tokens and 80%), then **Save**.
3. The button shows how much of the budget the last 7 days used. At the limit it turns amber, a banner explains
   the pause, Auto AI review turns off and scheduled agents are skipped.
4. Buttons you press yourself keep working. Auto AI review turns back on by itself when usage over the last
   7 days drops below the limit. To resume earlier, raise the budget, untick the limit, or turn Auto AI review on.

What is counted: input + cache writes + output tokens of every Claude run this board starts (reviews, Ask agent,
agents, Task Runner, Jira lookups), stored in `data/usage.jsonl`. Cache reads are shown but not counted. Claude
Code use outside the board is not counted, and the CLI does not report your plan's own weekly percentage, so
pick a budget below your plan's limit.

### Run agents and the Task Runner

1. Open <http://localhost:8765/agents>.
2. **Agents**: pick one (PR Triage, Jira Planner, Pre-push Checker, Upstream Status, Tech-debt Drafter, Code
   Explorer), choose the repo, type the input and start it. They are read-only. **Supervisor** audits their runs.
   Each agent can also run on a schedule.
3. **Task Runner**: type a ticket key plus notes, pick the repo, press **Start task**, confirm base branch, branch
   name and PR targets. Answer the plan's questions, then **Approve plan & build**. When the card says ready,
   check the commits and review verdict, edit the PR text, and press **Push selected** to push and open the PRs.

## Security model

- The server binds to `127.0.0.1` and rejects requests whose Host is not `localhost`. Every POST needs a random
  token that is put into the page at start, so other websites cannot press the buttons.
- That token only stops cross-site requests. Anyone who can open the page can act as you on Bitbucket.
  Do not expose the port to a network, a tunnel or a shared host.
- Secrets stay out of the repo and out of the page: the Bitbucket token in the curl config, email and Jira
  settings in `~/.config/pr-review/*.json` (chmod 600). The page never receives a password or token back.
- Agents run with an explicit tool allowlist. The read-only agents get Read/Grep/Glob and read-only git;
  Task Runner builders may edit and commit inside their own worktree, and `git push/reset/checkout/switch/
  rebase/stash` are denied. Pushing and opening PRs only happen in the server, after you press **Push selected**.
- The AI review posts comments as you when "AI comments" is on. They are marked as automated.

## Data

All state is under `data/` (in `.gitignore`): reviews, chats, agent runs, tasks, caches and `server.log`.
Delete the folder to start fresh.

## What it shows

- Top tabs: open PRs in the `board_repos` of `config.json` (or every workspace repo with `discover_repos`) where you are a reviewer
  (refreshed every 2 min, ↻ forces it). Any other PR opens by number (`#pr-5906` or `#<repo>/<id>`).
- Sections: DTOs/enums, OpenAPI yaml, collections/schema (documents, entities, migrations),
  logic flow, tests, config/other. Click a file to see its diff.
- Logic flow: every Java method whose lines changed, arranged as call chains starting from
  controllers / event handlers. Calls are matched by method name (receiver-aware for `this`), so
  reflection, method references and lambdas can be missed. `✓ test` = a test file changed in the
  PR calls that method name.
- Agent review: findings in `path:line: [severity] text` form are shown inline on the diff lines.

## Auto AI review

On by default. Every 2 min the server re-reads the board and reviews, one at a time, each PR waiting for you
whose head commit has no review yet (a new push = a new review). Draft PRs and PRs you already approved are
skipped; PRs from the same branch at the same commit share one review. A failed review is retried once per
commit; after the second failure the badge shows `AI failed` (hover it for the reason) and the board stops trying.
Board badges: `AI queued`, `AI reviewing…`, `AI: 3 (1 major, 2 nit)`, `AI failed`, plus
`needs check` / `ready to approve`.

**Review from the list.** A PR showing `AI failed` gets a **↻ Re-review** button at the right of its row, and one
still `AI queued` gets **▶ Review now** (for example a PR you already approved, which auto review skips). One
click starts a review of the current commit without opening the PR. Each click is one `claude -p` run. Tabs show `⟳` while running and `!` for blocker/major. Desktop
notification (`notify-send`) when a review finishes.

**Comments** (header button "AI comments", on by default): after an auto review the bot posts, from your
Bitbucket account, one summary comment (marked "🤖 Automated AI review … not a human approval") and an inline
comment for each blocker/major/minor finding that sits on an added line. Nits and findings on unchanged lines
stay in the summary only. Once per PR + commit. Manual "Re-run review" results are never posted automatically.

**Email**: click **Email: not set up** in the board header. Fill in where notifications go (one or more
addresses, comma-separated) and the sending SMTP account, press **Save**, then **Send test email**. For Gmail use
an App Password (Google Account → Security → 2-Step Verification → App passwords), not your normal password.
Settings are saved only on this machine, in `~/.config/pr-review/email.json` (chmod 600); the password is never
sent back to the page, and leaving it empty keeps the saved one. Values with quotes or line breaks are rejected.
Mail goes out through `curl smtps://`. Without settings, emails are skipped and logged.

State lives in `data/autoreview.json` (`enabled`, `post_comments`, `email_on`, `attempts`, `posted`, `emailed`).
Toggle via the header buttons or `POST /api/autoreview {"enabled"|"post_comments": bool}`. Env: `PR_AUTO_REVIEW=0`
starts it off when no setting is saved, `PR_AUTO_REVIEW_INTERVAL` (seconds, default 120),
`PR_REVIEW_EMAIL_CFG` (config path). Each review is one `claude -p` run, so it costs tokens per new commit.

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
It asks for confirmation and approves each one on Bitbucket as you. The
"Ready for your approval" email starts with a link straight to that PR on the board.

**Auto approve if safe** (header button, off by default, asks for confirmation when turned on). After each
auto-review pass the server approves, as you, every PR that is safe: the latest AI review says
`READY-TO-APPROVE` with no blocker or major finding, CI is green, and the PR is not a draft. Just before
approving it re-reads the PR from Bitbucket and checks it is still open, still at the reviewed commit and still
safe. It only approves, never merges, and approves each commit once. Leave it off unless your team accepts
AI-gated approvals.

## Panel actions

| Button | Effect |
|---|---|
| Ask agent | Local only. `claude -p` in the repo, one resumable session per repo+branch |
| Re-run review | Agent reviews the head commit; result saved per commit in `data/reviews/` |
| Comment on PR | Posts the text to every ticked PR; inline if you clicked a diff line number (inline only on the PR you are viewing) |
| Request changes | Optional comment, then request changes |
| Approve | Optional comment, then approve |
| Approve + merge | Approve, then merge with the repo default strategy; source branch is kept (shared by other targets) |

"Applies to" lists every open PR from the same source branch (one branch, several targets).

## How it works

- `server.py`: stdlib HTTP server bound to 127.0.0.1. Bitbucket calls go through
  `curl -K ~/.config/bitbucket/curl.cfg`, so Python needs no SSL module. Diffs come from the local clones
  (`git fetch origin <source> <dest>`, then `merge-base..head`); fetch never touches working trees.
- `javaflow.py`: method extraction and call-chain building.
- Every POST needs the token embedded in the page at server start, and the Host header must be
  localhost, so other sites cannot drive the buttons.
- `config.py`: reads `config.json` (path override: `PR_REVIEW_CONFIG`).
- Env overrides: `PR_REVIEW_PORT`, `BITBUCKET_CURL_CFG`, `BITBUCKET_ME` (your Bitbucket UUID), `PR_REVIEW_JIRA_SITE`.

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

## Limitations

- Bitbucket Cloud only. GitHub and GitLab are not supported.
- The call-chain view and `tools/javatest.sh` understand Java (Spring-style controllers, Maven layout). Other
  languages still get the diff, sections and AI review.
- The release-branch helpers assume names like `release/1.4.0_RC1` and `hotfix/1.4.1`. With other conventions,
  pick base and targets by full branch name.
- One user per running copy. Each teammate runs their own.

## Credits

Created by Siddharta.

## License

MIT, see `LICENSE`.
