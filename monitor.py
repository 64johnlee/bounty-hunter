#!/usr/bin/env python3
"""
monitor.py — bounty monitor
Watches Opire + GitHub for new bounty issues (last 90 min).
Writes hits to inbox.md + new_leads.jsonl.

Usage:
  python3 monitor.py           # one-shot scan
  python3 monitor.py --dry-run # scan without updating state
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pyfiglet

from rich.console import Console
from rich.panel import Panel
from rich.align import Align
from rich.rule import Rule
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich import box

# ── Config ────────────────────────────────────────────────────────────────────

HERE        = Path(__file__).parent
STATE_FILE  = HERE / ".monitor_state.json"
INBOX_FILE  = HERE / "inbox.md"
LEADS_FILE  = HERE / "new_leads.jsonl"
LOG_FILE    = HERE / "monitor.log"

OPIRE_API   = "https://api.opire.dev/rewards"
HEADERS     = {"User-Agent": "bounty-monitor/1.0"}
LOOKBACK_MINUTES = 90

BLOCKED_REPOS: set[str] = {
    "archestra-ai/archestra", "tscircuit/cli",
    "lingdojo/kana-dojo", "orchestration-agent/AgentOrchestration",
}
BLOCKED_ORGS: set[str] = {
    "bolivian-peru", "SolFoundry", "SecureBananaLabs",
    "UnsafeLabs", "kcolbchain", "Expensify",
}

LABEL_QUERIES = [
    "bounty",
    "%F0%9F%92%8E%20Bounty",   # 💎 Bounty
    "%F0%9F%92%8E%20.",         # 💎 .  (coolify)
    "%24250",                   # $250  (zio)
    "%24500",
    "%24100",
]

# ── Console (force color even when piped; file= for cron stderr safety) ───────
IS_TTY   = sys.stdout.isatty()
console  = Console(highlight=False)
err_con  = Console(stderr=True, highlight=False)

# ── State ─────────────────────────────────────────────────────────────────────

def load_state() -> set[str]:
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text()).get("seen", []))
        except Exception:
            pass
    return set()


def save_state(seen: set[str]):
    STATE_FILE.write_text(json.dumps({"seen": list(seen)}, indent=2))


# ── Logging ───────────────────────────────────────────────────────────────────

def _log(msg: str):
    ts   = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    line = f"[{ts}] {msg}"
    with LOG_FILE.open("a") as f:
        f.write(line + "\n")
    if not IS_TTY:          # cron: only log file, no console spam
        return
    err_con.print(f"[dim]{line}[/dim]")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _cutoff_str() -> str:
    dt = datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _cutoff_ts() -> float:
    return (datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)).timestamp()


def _gh(path: str, timeout: int = 15) -> dict | list | None:
    r = subprocess.run(
        ["gh", "api", path],
        capture_output=True, text=True, timeout=timeout
    )
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def _is_blocked(repo: str) -> bool:
    if repo in BLOCKED_REPOS:
        return True
    return repo.split("/")[0] in BLOCKED_ORGS


def _extract_amount(title: str, body: str) -> float:
    for pattern in (
        r"\[Bounty\s+\$(\d[\d,]*)\]",
        r"\[\$(\d[\d,]*)\]",
        r"\$(\d[\d,]*)\s*[-–—]",
        r"^\$(\d[\d,]*)\b",
        r"\b(\d[\d,]+)\$\b",
        r"/bounty\s+\$(\d[\d,]+)",
        r"\$(\d[\d,]+)",
    ):
        m = re.search(pattern, title, re.IGNORECASE)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    for pattern in (r"message=%24(\d[\d,]*)", r"amount=(\d[\d,]*)"):
        m = re.search(pattern, body)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
    return 0.0


def _has_payout(text: str) -> bool:
    t = (text or "").lower()
    return "opire" in t or "algora" in t


def _pr_count(repo: str, issue_num: int) -> int:
    prs = _gh(f"repos/{repo}/pulls?state=open&per_page=50", timeout=15)
    if not prs:
        return 0
    ref = f"#{issue_num}"
    return sum(
        1 for pr in prs
        if ref in (pr.get("body") or "") or ref in (pr.get("title") or "")
    )


# ── Fetchers ──────────────────────────────────────────────────────────────────

def fetch_opire_new(cutoff_ts: float) -> list[dict]:
    leads: list[dict] = []
    page = 1
    while True:
        try:
            req = urllib.request.Request(f"{OPIRE_API}?page={page}", headers=HEADERS)
            with urllib.request.urlopen(req, timeout=20) as resp:
                rewards = json.loads(resp.read())
        except Exception as e:
            _log(f"WARN Opire page {page}: {e}")
            break
        if not rewards:
            break

        any_new = False
        for r in rewards:
            raw_ts  = r.get("createdAt", 0)
            ts      = raw_ts / 1000 if raw_ts > 1e10 else raw_ts
            if ts < cutoff_ts:
                continue
            any_new = True

            project = r.get("project") or {}
            if not project.get("isBotInstalled"):
                continue

            repo = project.get("url", "").replace("https://github.com/", "").strip("/")
            if not repo or "/" not in repo or _is_blocked(repo):
                continue

            issue_url = r.get("url", "")
            m = re.search(r"/issues/(\d+)$", issue_url)
            if not m:
                continue

            price  = r.get("pendingPrice") or {}
            amount = price.get("value", 0) / 100.0
            if amount <= 0:
                continue
            leads.append({
                "source":  "opire",
                "repo":    repo,
                "issue":   int(m.group(1)),
                "title":   r.get("title", ""),
                "url":     issue_url,
                "amount":  amount,
                "langs":   r.get("programmingLanguages") or [],
                "created": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })

        if not any_new or len(rewards) < 30:
            break
        page += 1
    return leads


def fetch_github_new(cutoff: str) -> list[dict]:
    leads: list[dict] = []
    date_str = cutoff[:10]
    for label_enc in LABEL_QUERIES:
        q    = f"label:{label_enc}+is:issue+is:open+created:>{date_str}"
        data = _gh(f"search/issues?q={q}&per_page=30&sort=created&order=desc", timeout=20)
        if not data:
            continue
        for item in data.get("items", []):
            repo = item.get("repository_url", "").replace("https://api.github.com/repos/", "")
            if not repo or _is_blocked(repo):
                continue
            body  = item.get("body") or ""
            title = item.get("title", "")
            if not _has_payout(body) and not _has_payout(title):
                continue
            amount = _extract_amount(title, body)
            if amount < 10:
                continue
            leads.append({
                "source":  "github",
                "repo":    repo,
                "issue":   item.get("number", 0),
                "title":   title,
                "url":     item.get("html_url", ""),
                "amount":  amount,
                "langs":   [],
                "created": item.get("created_at", ""),
            })
    return leads


# ── Verifier ──────────────────────────────────────────────────────────────────

def verify_lead(lead: dict) -> dict:
    repo = lead["repo"]
    num  = lead["issue"]
    data = _gh(f"repos/{repo}/issues/{num}", timeout=10)
    if not data or data.get("state") != "open":
        lead["skip"] = "closed"
        return lead
    if data.get("assignees"):
        lead["skip"] = "assigned"
        return lead
    if not _has_payout(data.get("body") or ""):
        lead["skip"] = "no_payout"
        return lead
    lead["prs"]   = _pr_count(repo, num)
    lead["score"] = lead["amount"] / (1.0 + lead["prs"] * 2.5)
    return lead


# ── Output helpers ────────────────────────────────────────────────────────────

def _threat_bar(prs: int) -> tuple[str, str]:
    if prs == 0:
        return "[bold green]░░░░░░░░░░[/]", "[bold green]CLEAR[/]"
    filled = min(10, prs * 2)
    bar    = "█" * filled + "░" * (10 - filled)
    if prs <= 2:
        return f"[yellow]{bar}[/]", f"[yellow]LOW  {prs}PR[/]"
    if prs <= 5:
        return f"[orange3]{bar}[/]", f"[orange3]MED  {prs}PR[/]"
    return f"[bold red]{bar}[/]", f"[bold red]HOT  {prs}PR[/]"


def _score_bar(score: float) -> tuple[str, str]:
    filled = min(10, int(score / 50))
    bar    = "█" * filled + "░" * (10 - filled)
    if score >= 200:
        return f"[bold green]{bar}[/]", f"[bold green]{score:.0f}[/]"
    if score >= 50:
        return f"[yellow]{bar}[/]", f"[yellow]{score:.0f}[/]"
    return f"[dim]{bar}[/]", f"[dim]{score:.0f}[/]"


def _source_tag(source: str) -> str:
    if source == "opire":
        return "[bold black on cyan] OPIRE [/]"
    return "[bold black on bright_magenta] ALGORA [/]"


# ── Display ───────────────────────────────────────────────────────────────────

def print_banner(cutoff: str):
    try:
        art = pyfiglet.figlet_format("BOUNTY", font="doom").rstrip()
    except Exception:
        art = "  B O U N T Y"
    sub  = "H U N T E R   //   O S S   B O U N T Y   S C A N N E R"
    ts   = f"window › last {LOOKBACK_MINUTES} min   ·   since {cutoff[11:16]} UTC"

    lines = [f"[bold green]{line}[/]" for line in art.splitlines()]
    lines.append(f"\n  [bold bright_cyan]{sub}[/]")
    lines.append(f"  [dim]{ts}[/]")

    console.print()
    console.print(Panel(
        "\n".join(lines),
        border_style="green",
        box=box.DOUBLE_EDGE,
        padding=(0, 2),
    ))
    console.print()


def print_hud(opire_n: int, gh_n: int, unseen_n: int):
    console.print(
        f"  [dim]▸ OPIRE[/]  [cyan]{opire_n:>3}[/]   "
        f"[dim]▸ GITHUB[/]  [cyan]{gh_n:>3}[/]   "
        f"[dim]▸ UNSEEN[/]  [bold white]{unseen_n:>3}[/]"
    )
    console.print()


def _mission_card(lead: dict, rank: int) -> Panel:
    repo   = lead["repo"]
    num    = lead["issue"]
    title  = lead["title"][:72]
    url    = lead["url"]
    amt    = lead["amount"]
    prs    = lead.get("prs", 0)
    score  = lead.get("score", 0.0)

    t_bar, t_label = _threat_bar(prs)
    s_bar, s_label = _score_bar(score)
    src_tag        = _source_tag(lead["source"])

    body = (
        f"  [bold cyan]{repo}[/][dim]#{num}[/]\n"
        f"  [white]{title}[/]\n"
        f"\n"
        f"  [dim]THREAT [/]{t_bar}  {t_label}\n"
        f"  [dim]SCORE  [/]{s_bar}  {s_label}\n"
        f"\n"
        f"  [dim link={url}]{url[:70]}[/]\n"
        f"  [bold green]▸ python3 attempt.py {repo} {num}[/]"
    )

    payout_color = "bold green" if amt >= 200 else ("yellow" if amt >= 50 else "white")
    title_str = (
        f" #{rank:02d}  {src_tag}  "
        f"[{payout_color}]${amt:.0f}[/] "
    )
    border = "green" if score >= 200 else ("yellow" if score >= 50 else "bright_black")

    return Panel(
        body,
        title=title_str,
        title_align="left",
        border_style=border,
        box=box.ROUNDED,
        padding=(0, 1),
    )


def print_leads(leads: list[dict]):
    if not leads:
        console.print(Align.center(Panel(
            "\n"
            "[bold red]  ╳  NO TARGETS DETECTED  ╳[/]\n\n"
            f"[dim]  Next scan fires in ~{30 - (datetime.now(timezone.utc).minute % 30)} min.[/]\n"
            "[dim]  Stay frosty.[/]\n",
            border_style="red",
            box=box.HEAVY,
            expand=False,
            padding=(0, 4),
        )))
        console.print()
        return

    console.print(Rule(
        f"[bold green]  {len(leads)} TARGET{'S' if len(leads) != 1 else ''} ACQUIRED  ",
        style="green",
    ))
    console.print()

    for i, lead in enumerate(leads):
        console.print(_mission_card(lead, i + 1))
        if i < len(leads) - 1:
            console.print()

    console.print()
    console.print(Rule(style="bright_black"))
    console.print(
        f"  [dim]inbox →[/] [white]{INBOX_FILE}[/]   "
        f"[dim]log →[/] [white]{LOG_FILE}[/]"
    )
    console.print()


def write_inbox(leads: list[dict]):
    ts    = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    block = f"\n## {ts} — {len(leads)} new lead(s)\n\n"
    for l in leads:
        block += (
            f"### ${l['amount']:.0f}  [{l['source'].upper()}]"
            f"  {l['repo']}#{l['issue']}\n"
            f"**{l['title']}**\n"
            f"Competition: {l.get('prs','?')} PR(s)  |  Score: {l.get('score',0):.1f}\n"
            f"{l['url']}\n\n"
            f"```\npython3 attempt.py {l['repo']} {l['issue']}\n```\n\n"
        )
    with INBOX_FILE.open("a") as f:
        f.write(block)


def write_leads_jsonl(leads: list[dict]):
    with LEADS_FILE.open("a") as f:
        for l in leads:
            f.write(json.dumps(l) + "\n")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Real-time bounty monitor")
    parser.add_argument("--dry-run", action="store_true",
                        help="scan without updating state or writing files")
    args = parser.parse_args()

    cutoff    = _cutoff_str()
    cutoff_ts = _cutoff_ts()

    if IS_TTY:
        print_banner(cutoff)

    _log(f"Scan start — window since {cutoff}")

    seen = load_state()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
        transient=True,
        disable=not IS_TTY,
    ) as prog:
        t1 = prog.add_task("Checking Opire...", total=None)
        opire_raw = fetch_opire_new(cutoff_ts)
        prog.update(t1, description=f"[dim]Opire[/] [cyan]{len(opire_raw)}[/] new")

        t2 = prog.add_task("Checking GitHub labels...", total=None)
        gh_raw = fetch_github_new(cutoff)
        prog.update(t2, description=f"[dim]GitHub[/] [cyan]{len(gh_raw)}[/] new")

    # Dedup + filter seen
    combined: list[dict] = []
    for lead in opire_raw + gh_raw:
        key = f"{lead['repo']}#{lead['issue']}"
        if key in seen:
            continue
        seen.add(key)
        combined.append(lead)

    if IS_TTY:
        print_hud(len(opire_raw), len(gh_raw), len(combined))

    _log(f"Raw: {len(opire_raw)} Opire + {len(gh_raw)} GitHub → {len(combined)} unseen")

    # Verify
    new_leads: list[dict] = []
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
        transient=True,
        disable=not IS_TTY,
    ) as prog:
        task = prog.add_task(f"Verifying {len(combined)} candidates...", total=None)
        for lead in combined:
            prog.update(task, description=f"  verifying [cyan]{lead['repo']}#{lead['issue']}[/]")
            lead = verify_lead(lead)
            if "skip" in lead:
                _log(f"  skip {lead['repo']}#{lead['issue']}: {lead['skip']}")
                continue
            new_leads.append(lead)
            _log(f"  NEW ${lead['amount']:.0f} {lead['repo']}#{lead['issue']} ({lead.get('prs',0)} PRs)")

    new_leads.sort(key=lambda x: x.get("score", 0), reverse=True)

    if not args.dry_run:
        save_state(seen)
        if new_leads:
            write_inbox(new_leads)
            write_leads_jsonl(new_leads)

    if IS_TTY:
        print_leads(new_leads)
    else:
        # Cron mode: compact plain-text to log
        if new_leads:
            _log(f"ALERT {len(new_leads)} lead(s):")
            for l in new_leads:
                _log(f"  ${l['amount']:.0f} {l['repo']}#{l['issue']} score={l.get('score',0):.1f}")
        else:
            _log("No new leads.")

    _log(f"Done. {len(new_leads)} actionable lead(s).")


if __name__ == "__main__":
    main()
