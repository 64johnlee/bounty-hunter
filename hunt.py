#!/usr/bin/env python3
"""
hunt.py — close-cycle bounty scanner
Scans Opire (bot-installed only) + Algora GitHub labels, verifies live state,
ranks by $/competition, outputs a ranked table you can act on.

Usage:
  python3 hunt.py            # full scan + verify
  python3 hunt.py --fast     # skip GitHub verification (show raw Opire data)
  python3 hunt.py --json     # machine-readable output
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.request
import urllib.parse
from dataclasses import dataclass, field
from typing import Optional

# ── Blocklists from CLAUDE.md ─────────────────────────────────────────────────
BLOCKED_REPOS: set[str] = {
    "archestra-ai/archestra",
    "tscircuit/cli",
    "lingdojo/kana-dojo",
    "orchestration-agent/AgentOrchestration",
}
BLOCKED_ORGS: set[str] = {
    "bolivian-peru",
    "SolFoundry",
    "SecureBananaLabs",
    "UnsafeLabs",
    "kcolbchain",  # AI bounty farm — not real issues
}
# These pay but bot saturates instantly; skip unless root-cause differs
HIGH_SATURATION_ORGS: set[str] = {"Expensify"}

OPIRE_API = "https://api.opire.dev/rewards"
HEADERS = {"User-Agent": "bounty-hunter/1.0"}


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class Lead:
    source: str          # 'opire' | 'algora'
    repo: str            # 'owner/name'
    issue_number: int
    title: str
    url: str
    amount_usd: float
    langs: list[str] = field(default_factory=list)
    opire_trying: int = 0     # Opire tryingUsers count (stale, baseline only)
    # Filled after verify()
    is_open: Optional[bool] = None
    is_assigned: bool = False   # True if already claimed via GitHub assignment
    gh_prs: int = -1            # open PRs referencing this issue on GitHub
    score: float = 0.0
    note: str = ""

    @property
    def key(self) -> tuple:
        return (self.repo, self.issue_number)


# ── Fetchers ──────────────────────────────────────────────────────────────────

def fetch_opire() -> list[Lead]:
    """Pull all Opire rewards; keep only those with the bot installed (= payout path)."""
    leads: list[Lead] = []
    page = 1
    while True:
        try:
            req = urllib.request.Request(
                f"{OPIRE_API}?page={page}", headers=HEADERS
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                rewards = json.loads(resp.read())
        except Exception as e:
            _warn(f"Opire page {page}: {e}")
            break

        if not rewards:
            break

        for r in rewards:
            project = r.get("project") or {}
            if not project.get("isBotInstalled"):
                continue  # no payout path without the bot

            repo_url: str = project.get("url", "")
            repo = repo_url.replace("https://github.com/", "").strip("/")
            if not repo or "/" not in repo:
                continue

            issue_url: str = r.get("url", "")
            m = re.search(r"/issues/(\d+)$", issue_url)
            if not m:
                continue
            issue_num = int(m.group(1))

            price = r.get("pendingPrice") or {}
            amount = price.get("value", 0) / 100.0  # USD cents → dollars

            leads.append(Lead(
                source="opire",
                repo=repo,
                issue_number=issue_num,
                title=r.get("title", ""),
                url=issue_url,
                amount_usd=amount,
                langs=r.get("programmingLanguages") or [],
                opire_trying=len(r.get("tryingUsers") or []),
            ))

        if len(rewards) < 30:
            break
        page += 1

    return leads


def _extract_bounty_amount(title: str, body: str) -> float:
    """
    Extract the bounty dollar amount for THIS issue.
    Prefers the issue title (most reliable) over body text.
    Body is only searched for the Algora badge URL (not freeform $ mentions,
    which are too noisy — they often reference other orgs' historical totals).
    """
    # 1. Title: various formats repos use
    for pattern in (
        r"\[Bounty\s+\$(\d[\d,]*)\]",  # [Bounty $2500]  (tenstorrent)
        r"\[\$(\d[\d,]*)\]",            # [$100]
        r"\$(\d[\d,]*)\s*[-–—]",        # $100 -
        r"^\$(\d[\d,]*)\b",             # $100 at start
        r"\b(\d[\d,]+)\$\b",            # 100$ (some repos)
        r"\$(\d[\d,]+)",                # fallback: any $NNN in title
    ):
        m = re.search(pattern, title)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass

    # 2. Body: Algora shield badge has `label=bounty&message=%24NNN` or `amount=NNN`
    for pattern in (
        r"message=%24(\d[\d,]*)",   # Algora shields.io badge
        r"amount=(\d[\d,]*)",       # alternate badge param
    ):
        m = re.search(pattern, body)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass

    return 0.0


# Known repos that actively use Algora for bounties (curated).
# Algora badge URLs aren't indexed by GitHub search, so we query these directly.
# (repo, label) pairs — each repo uses a specific label; pre-resolved to avoid
# iterating through all label candidates on every run.
ALGORA_REPO_LABELS: list[tuple[str, str]] = [
    # Tenstorrent
    ("tenstorrent/tt-metal",          "bounty"),
    # Onyx / AI assistant
    ("onyx-dot-app/onyx",             "bounty"),
    # Scala ecosystem
    ("zio/zio",                       "bounty"),
    ("getkyo/kyo",                    "bounty"),
    # Golem distributed compute
    ("golemcloud/golem",              "bounty"),
    # Algora own repo
    ("algora-io/algora",              "bounty"),
    # Additional active Algora-backed repos
    ("electric-capital/crypto-ecosystems", "bounty"),
    ("nicehash/NiceHashQuickMiner",   "bounty"),
    ("nicehash/NiceHashRpcProcotol",  "bounty"),
    ("finos/perspective",             "bounty"),
    ("coollabsio/coolify",            "bounty"),
    ("calcom/cal.com",                "bounty"),
    ("invoiceninja/invoiceninja",     "bounty"),
    ("highlight/highlight",           "bounty"),
    ("novuhq/novu",                   "bounty"),
    ("rerun-io/rerun",                "bounty"),
    ("qdrant/qdrant",                 "bounty"),
    ("pocketbase/pocketbase",         "bounty"),
]


def fetch_algora_github() -> list[Lead]:
    """
    Query each known Algora-backed repo for open bounty-labelled issues.
    Amount extracted from issue title only — body text is too noisy.
    """
    leads: list[Lead] = []
    seen_keys: set[tuple] = set()

    for repo, label in ALGORA_REPO_LABELS:
        q = f"repo:{repo} label:{urllib.parse.quote(label)} is:issue is:open"
        try:
            result = subprocess.run(
                ["gh", "api",
                 f"search/issues?q={urllib.parse.quote(q)}&per_page=30"],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode != 0:
                continue
            data = json.loads(result.stdout)
            for item in data.get("items", []):
                issue_num = item.get("number", 0)
                key = (repo, issue_num)
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                title: str = item.get("title", "")
                body: str = item.get("body") or ""
                amount = _extract_bounty_amount(title, body)
                if amount < 10:
                    continue

                leads.append(Lead(
                    source="algora",
                    repo=repo,
                    issue_number=issue_num,
                    title=title,
                    url=item.get("html_url", ""),
                    amount_usd=amount,
                ))
        except Exception as e:
            _warn(f"Algora {repo}: {e}")

    return leads


# ── Verifier ──────────────────────────────────────────────────────────────────

def verify(lead: Lead) -> Lead:
    """Check real GitHub state: is the issue open? how many competing PRs?"""
    # 1. Issue state
    try:
        r = subprocess.run(
            ["gh", "issue", "view", str(lead.issue_number),
             "--repo", lead.repo, "--json", "state,title,assignees"],
            capture_output=True, text=True, timeout=15
        )
        if r.returncode != 0:
            lead.is_open = False
            lead.note = "not found"
            return lead
        info = json.loads(r.stdout)
        lead.is_open = info.get("state") == "OPEN"
        if info.get("title"):
            lead.title = info["title"]
        if info.get("assignees"):
            lead.is_assigned = True
            lead.note = f"assigned:{','.join(a['login'] for a in info['assignees'])}"
        if not lead.is_open:
            lead.note = "closed"
            return lead
    except Exception as e:
        lead.note = f"error: {e}"
        return lead

    # 2. Count open PRs that reference this issue number
    try:
        r = subprocess.run(
            ["gh", "api",
             f"repos/{lead.repo}/pulls?state=open&per_page=50"],
            capture_output=True, text=True, timeout=15
        )
        if r.returncode == 0:
            prs = json.loads(r.stdout)
            ref = f"#{lead.issue_number}"
            lead.gh_prs = sum(
                1 for pr in prs
                if ref in (pr.get("body") or "") or ref in (pr.get("title") or "")
            )
    except Exception:
        lead.gh_prs = 0

    return lead


# ── Scorer & filters ──────────────────────────────────────────────────────────

def score(lead: Lead) -> float:
    if not lead.is_open or lead.amount_usd <= 0 or lead.is_assigned:
        return 0.0
    # GitHub PRs are hard evidence; fall back to Opire count if not yet checked
    competition = lead.gh_prs if lead.gh_prs >= 0 else lead.opire_trying // 2
    return lead.amount_usd / (1.0 + competition * 2.5)


def is_blocked(repo: str) -> tuple[bool, str]:
    if repo in BLOCKED_REPOS:
        return True, "blocked repo"
    org = repo.split("/")[0]
    if org in BLOCKED_ORGS:
        return True, f"blocked org"
    if org in HIGH_SATURATION_ORGS:
        return True, "high-saturation org"
    return False, ""


# ── Helpers ───────────────────────────────────────────────────────────────────

def _warn(msg: str):
    print(f"  ⚠  {msg}", file=sys.stderr)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Bounty hunter — scan, verify, rank")
    parser.add_argument("--fast", action="store_true",
                        help="skip GitHub verification (faster, less accurate)")
    parser.add_argument("--json", dest="json_out", action="store_true",
                        help="output machine-readable JSON")
    args = parser.parse_args()

    print("🔍  Scanning bounty platforms...")

    # Gather
    print("    → Opire (bot-installed filter)...", end=" ", flush=True)
    opire_leads = fetch_opire()
    print(f"{len(opire_leads)} with payout bot")

    print("    → Algora (GitHub badge search)...", end=" ", flush=True)
    algora_leads = fetch_algora_github()
    print(f"{len(algora_leads)} found")

    # Deduplicate by repo+issue
    seen: dict[tuple, Lead] = {}
    for lead in opire_leads + algora_leads:
        k = lead.key
        if k not in seen:
            seen[k] = lead
        else:
            seen[k].amount_usd = max(seen[k].amount_usd, lead.amount_usd)
    candidates = list(seen.values())

    # Filter blocklist
    clean: list[Lead] = []
    blocked_count = 0
    for c in candidates:
        blocked, reason = is_blocked(c.repo)
        if blocked:
            blocked_count += 1
        else:
            clean.append(c)

    print(f"\n📋  {len(clean)} candidates  ({blocked_count} blocked by rules)")

    # Verify or fast-rank
    if not args.fast:
        print(f"    Verifying against live GitHub state...")
        verified: list[Lead] = []
        assigned_count = 0
        for i, lead in enumerate(clean):
            sys.stdout.write(
                f"\r    [{i+1:>2}/{len(clean)}] {lead.repo}#{lead.issue_number:<6}          "
            )
            sys.stdout.flush()
            lead = verify(lead)
            lead.score = score(lead)
            if lead.is_open and not lead.is_assigned:
                verified.append(lead)
            elif lead.is_assigned:
                assigned_count += 1
        print(f"\r" + " " * 70 + f"\r    {assigned_count} already assigned, {len(verified)} open & unclaimed")
    else:
        for lead in clean:
            lead.is_open = True
            lead.score = lead.amount_usd / (1.0 + lead.opire_trying * 1.5)
        verified = clean

    verified.sort(key=lambda x: x.score, reverse=True)

    # Output
    if args.json_out:
        print(json.dumps([
            {
                "rank": i + 1,
                "source": l.source,
                "repo": l.repo,
                "issue": l.issue_number,
                "title": l.title,
                "url": l.url,
                "amount_usd": l.amount_usd,
                "gh_prs": l.gh_prs,
                "opire_trying": l.opire_trying,
                "score": round(l.score, 2),
                "langs": l.langs,
            }
            for i, l in enumerate(verified[:20])
        ], indent=2))
        return

    if not verified:
        print("\n❌  No viable leads found.")
        return

    print(f"\n{'═' * 72}")
    print(f"  🎯  TOP OPPORTUNITIES  ({len(verified)} viable, top 10 shown)")
    print(f"{'═' * 72}")

    for i, lead in enumerate(verified[:10]):
        if lead.gh_prs >= 0:
            comp = f"{lead.gh_prs} open PR(s) on GitHub"
        else:
            comp = f"~{lead.opire_trying} trying (Opire estimate)"
        lang_str = ", ".join(lead.langs[:3]) if lead.langs else "unknown"

        print(f"\n  #{i+1}  [{lead.source.upper()}]  ${lead.amount_usd:.0f}  —  "
              f"{lead.repo}#{lead.issue_number}")
        print(f"       {lead.title[:68]}")
        print(f"       Competition: {comp}  |  Score: {lead.score:.1f}  |  Lang: {lang_str}")
        print(f"       {lead.url}")

    print(f"\n{'─' * 72}")
    print("  To attempt a fix:  python3 attempt.py <repo> <issue#>")
    print(f"  Example:           python3 attempt.py {verified[0].repo} {verified[0].issue_number}")
    print(f"{'─' * 72}\n")


if __name__ == "__main__":
    main()
