#!/usr/bin/env python3
"""
attempt.py — close-cycle bounty fixer
Given a repo and issue number, this script:
  1. Reads the issue (description + comments)
  2. Checks if you have a fork; creates one if not
  3. Clones/syncs the repo locally under ~/bounty-fixes/
  4. Creates a fix branch (fix/issue-NNN)
  5. Prints a structured brief for Claude Code to work from
  6. After you run the fix: commits, pushes, opens the PR

Usage:
  python3 attempt.py owner/repo 123          # full setup + brief
  python3 attempt.py owner/repo 123 --pr     # open PR after fix is done
  python3 attempt.py owner/repo 123 --status # show current branch status
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

WORK_DIR = Path.home() / "bounty-fixes"
YOUR_GITHUB = "64johnlee"


def run(cmd: list[str], cwd=None, capture=True, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=capture, text=True, cwd=cwd, timeout=timeout
    )


def die(msg: str):
    print(f"\n❌  {msg}", file=sys.stderr)
    sys.exit(1)


def gh_json(args: list[str], timeout=20) -> dict | list | None:
    r = run(["gh"] + args, timeout=timeout)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


# ── Issue reader ──────────────────────────────────────────────────────────────

def read_issue(repo: str, number: int) -> dict:
    data = gh_json([
        "issue", "view", str(number), "--repo", repo,
        "--json", "title,body,labels,comments,assignees,url,state,number"
    ])
    if not data:
        die(f"Cannot read {repo}#{number} — does the issue exist?")
    return data


# ── Fork / clone ──────────────────────────────────────────────────────────────

def ensure_fork(repo: str) -> str:
    """Return fork repo name 'YOUR_GITHUB/name', creating it if needed."""
    name = repo.split("/")[1]
    fork_repo = f"{YOUR_GITHUB}/{name}"

    r = run(["gh", "repo", "view", fork_repo, "--json", "name"], timeout=15)
    if r.returncode == 0:
        print(f"  ✅  Fork exists: {fork_repo}")
        return fork_repo

    print(f"  🍴  Forking {repo}...", end=" ", flush=True)
    r = run(["gh", "repo", "fork", repo, "--clone=false"], timeout=60)
    if r.returncode != 0:
        die(f"Fork failed: {r.stderr.strip()}")
    print("done")
    return fork_repo


def ensure_local(repo: str, fork_repo: str) -> Path:
    """Clone fork locally if absent; sync with upstream if present."""
    name = repo.split("/")[1]
    local = WORK_DIR / name

    if local.exists():
        print(f"  📂  Syncing {local} ...")
        run(["git", "fetch", "upstream"], cwd=local)
        # Try main then master
        for base in ("main", "master"):
            r = run(["git", "checkout", base], cwd=local)
            if r.returncode == 0:
                run(["git", "merge", "--ff-only", f"upstream/{base}"], cwd=local)
                break
    else:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        print(f"  📥  Cloning {fork_repo}...", end=" ", flush=True)
        r = run(["gh", "repo", "clone", fork_repo, str(local)], timeout=120)
        if r.returncode != 0:
            die(f"Clone failed: {r.stderr.strip()}")
        print("done")
        run(["git", "remote", "add", "upstream",
             f"https://github.com/{repo}.git"], cwd=local)
        run(["git", "fetch", "upstream"], cwd=local)

    return local


def create_branch(local: Path, issue_number: int) -> str:
    branch = f"fix/issue-{issue_number}"
    # Drop stale local branch if present
    run(["git", "branch", "-D", branch], cwd=local)
    # Try upstream/HEAD, then upstream/main, then upstream/master
    for base in ("upstream/HEAD", "upstream/main", "upstream/master"):
        r = run(["git", "checkout", "-b", branch, base], cwd=local)
        if r.returncode == 0:
            break
    else:
        die(f"Could not create branch '{branch}' — check upstream remote")
    print(f"  🌿  Branch '{branch}' created from upstream")
    return branch


# ── PR opener ─────────────────────────────────────────────────────────────────

def open_pr(repo: str, local: Path, issue: dict, branch: str):
    issue_number = issue.get("number", "?")
    title = issue.get("title", "fix")

    print("  📤  Pushing branch...", end=" ", flush=True)
    r = run(["git", "push", "-u", "origin", branch, "--force-with-lease"],
            cwd=local, timeout=60)
    if r.returncode != 0:
        die(f"Push failed: {r.stderr.strip()}")
    print("done")

    pr_body = (
        f"## Fix for #{issue_number}\n\n"
        f"Closes #{issue_number}\n\n"
        "### Changes\n<!-- Summarise what you changed -->\n\n"
        "### Test plan\n<!-- How to verify this fix -->\n"
    )

    r = run([
        "gh", "pr", "create",
        "--repo", repo,
        "--head", f"{YOUR_GITHUB}:{branch}",
        "--title", f"fix: {title[:72]}",
        "--body", pr_body,
    ], timeout=30)

    if r.returncode != 0:
        die(f"PR create failed:\n{r.stderr.strip()}")

    print("\n  🎉  PR opened!")
    for line in r.stdout.splitlines():
        if "github.com" in line:
            print(f"      {line.strip()}")


# ── Status / brief ────────────────────────────────────────────────────────────

def show_status(local: Path):
    r = run(["git", "status", "-s"], cwd=local)
    print(r.stdout or "  (clean)")
    r = run(["git", "log", "--oneline", "-5"], cwd=local)
    print(r.stdout)


def print_brief(repo: str, issue: dict, local: Path, branch: str):
    title: str = issue.get("title", "")
    body: str = issue.get("body") or "(no description)"
    labels: list = [l.get("name", "") for l in issue.get("labels", [])]
    url: str = issue.get("url", "")
    issue_number = issue.get("number", "?")

    comments = issue.get("comments", [])
    recent = comments[-3:] if len(comments) > 3 else comments

    print(f"""
{'═' * 72}
  📋  BOUNTY BRIEF — {repo}#{issue_number}
{'═' * 72}

  Title  : {title}
  Labels : {', '.join(labels) or 'none'}
  URL    : {url}
  Local  : {local}
  Branch : {branch}

{'─' * 72}
  DESCRIPTION
{'─' * 72}
{body[:2500]}{'...(truncated)' if len(body) > 2500 else ''}
""")

    if recent:
        print(f"{'─' * 72}")
        print(f"  RECENT COMMENTS ({len(comments)} total, last {len(recent)} shown)")
        print(f"{'─' * 72}")
        for c in recent:
            author = (c.get("author") or {}).get("login", "?")
            text = (c.get("body") or "")[:600]
            print(f"\n  @{author}:\n  {text}")

    print(f"""
{'─' * 72}
  NEXT STEPS
{'─' * 72}
  1. cd {local}
  2. Explore the code and understand the issue
  3. Make your fix
  4. Run the tests  (check README for the test command)
  5. git add -p && git commit -m "fix: <short description>"
  6. python3 {Path(__file__).resolve()} {repo} {issue_number} --pr
{'═' * 72}
""")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Set up and attempt a bounty fix")
    parser.add_argument("repo", help="owner/name of the upstream repo")
    parser.add_argument("issue", type=int, help="issue number")
    parser.add_argument("--pr", action="store_true",
                        help="open PR (run this after making your fix)")
    parser.add_argument("--status", action="store_true",
                        help="show git status of the working branch")
    args = parser.parse_args()

    repo = args.repo.strip("/")
    if "/" not in repo:
        die("repo must be 'owner/name'")

    name = repo.split("/")[1]
    local = WORK_DIR / name
    branch = f"fix/issue-{args.issue}"

    if args.status:
        if not local.exists():
            die(f"No local clone at {local} — run without --status first")
        show_status(local)
        return

    if args.pr:
        issue = read_issue(repo, args.issue)
        open_pr(repo, local, issue, branch)
        return

    # ── Full setup ──────────────────────────────────────────────────────────
    print(f"\n🎯  Setting up {repo}#{args.issue}\n")

    issue = read_issue(repo, args.issue)
    if issue.get("state") != "OPEN":
        die(f"Issue is {issue.get('state', 'unknown')} — nothing to fix")

    fork_repo = ensure_fork(repo)
    local = ensure_local(repo, fork_repo)
    branch = create_branch(local, args.issue)

    print_brief(repo, issue, local, branch)


if __name__ == "__main__":
    main()
