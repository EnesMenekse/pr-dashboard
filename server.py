#!/usr/bin/env python3
"""Local dashboard: my open PRs grouped by Jira task, with what each task needs next.

GitHub is read live through the `gh` CLI and Jira through its REST API while a page is open.
Without JIRA_EMAIL and JIRA_TOKEN, Jira and Vision data come from a snapshot that a headless
`claude -p` run (Atlassian + Zoe MCP) writes on demand.
"""
import base64
import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8790"))
SNAPSHOT = HERE / "snapshot.json"


def env_set(name, default=""):
    return {v.strip() for v in os.environ.get(name, default).split(",") if v.strip()}


JIRA_NAME = os.environ.get("JIRA_NAME", "")  # empty: the token owner, read at start
JIRA_SITE = os.environ.get("JIRA_SITE", "")  # yourcompany.atlassian.net
CLOUD_ID = JIRA_API = ""  # read from the site at start
JIRA_EMAIL = os.environ.get("JIRA_EMAIL", "")
JIRA_TOKEN = os.environ.pop("JIRA_TOKEN", "")  # popped so that gh and claude do not inherit it
JIRA_ERRORS = {401: "Giriş kabul edilmedi, e-postayı, token'ı ve read:jira-work yetkisini kontrol et",
               403: "Token'ın bu veriyi okuma yetkisi yok", 429: "İstek sınırı doldu, bir dakika sonra yeniden denenecek"}
JIRA_BROWSE = f"https://{JIRA_SITE}/browse/"
# Repositories that must run these statuses although their base branch does not require them.
AUTOMATION_REPOS = env_set("AUTOMATION_REPOS")
AUTOMATION_STATUSES = {"qa/smoke", "Automation Result"}
# GitHub's merge button is on; UNSTABLE means only checks the branch does not require failed.
MERGE_BUTTON_ON = {"CLEAN", "UNSTABLE", "HAS_HOOKS"}
KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
GH_TIMEOUT = 60
GITHUB_EVERY = 10
JIRA_EVERY = 15
JIRA_TIMEOUT = 20
FULL_EVERY = 300
RETRY_EVERY = 60
CLAUDE_TIMEOUT = 300
PARALLEL = 4
HIDDEN_STATUSES = {"rejected"}
STATE_ORDER = {"fail": 0, "unknown": 1, "wait": 2, "pass": 3, "na": 4}
COLUMNS = [("comments", "Yorumlar"), ("review", "Review"), ("ci", "CI"), ("merge", "Merge"),
           ("manual", "Manual test"), ("automation", "Otomasyon")]
MANUAL_LABELS = {"PASS": "Geçti", "FAIL": "Kaldı", "BLOCKED": "Bloklu", "WORKFLOW-FAIL": "Yarıda kaldı"}
# Jira comment texts the manual-tester plugin and Automation for Jira write.
REPORT_FOOTER = "Posted by manual-tester agent"
REPORT_RE = re.compile(r"^Result: (NOT APPLICABLE|[A-Z-]+)", re.M)
COUNTS_RE = re.compile(r"^Result: .*?(\d+) passed, (\d+) failed, (\d+) blocked, (\d+) mocked \((\d+) total\)", re.M)
# A note the developer writes by hand when there is nothing to test; a report outranks it.
NOT_NEEDED_RE = re.compile(r"\W*(manual test(ing)? is not (needed|required)|not required \|)", re.I)
PENDING_RE = re.compile(r"Manual check required before Ready To Test: (\d+) case")
AUTOMATION_RE = re.compile(r"^Automation (Started|Finished):", re.M)
AUTOMATION_LIMIT = timedelta(hours=8)  # a run that never reports its end
PAST_TESTING = {"in testing", "in auto testing", "design uat", "uat reporter", "uat", "in security check", "pending for release",
                "awaiting release", "ready for release", "waiting for release", "released on prod", "done"}
JIRA_ROBOTS = env_set("JIRA_BOTS", "Automation for Jira")
AI_MARKS = (REPORT_FOOTER, "Root-Cause Analysis (AI)")
ADF_INLINE = {"mention", "emoji", "status", "date", "inlineCard"}
STALE_AFTER = timedelta(hours=12)
CHECK_OK = {"SUCCESS", "SKIPPED", "NEUTRAL"}
CHECK_RUNNING = {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED", "EXPECTED"}

SEARCH = "query($q:String!,$after:String){search(query:$q,type:ISSUE,first:25,after:$after){pageInfo{hasNextPage endCursor} nodes{... on PullRequest{%s}}}}"
DETAILS = "query($ids:[ID!]!){nodes(ids:$ids){... on PullRequest{%s}}}"
# What tells that a pull request changed. A push, comment or review moves updatedAt; resolved threads and checks may not.
# No mergeStateStatus here: GitHub computes it per PR, the search then nears its 10 s limit and answers 502.
MARK_FIELDS = """
 id updatedAt isDraft title mergeable headRefOid reviewThreads(last:50){totalCount nodes{isResolved}}
 commits(last:1){nodes{commit{status{contexts{context state createdAt}}
  statusCheckRollup{state contexts(first:1){checkRunCountsByState{state count}}}}}}
"""
PR_FIELDS = """
 id number title url isDraft headRefName baseRefName mergeable mergeStateStatus reviewDecision
 repository{nameWithOwner name}
 reviewRequests(first:10){nodes{requestedReviewer{__typename ... on User{login} ... on Team{name} ... on Bot{login}}}}
 latestOpinionatedReviews(first:30){nodes{state submittedAt author{login __typename}}}
 reviews(last:60){nodes{state submittedAt body author{login __typename}}}
 reviewThreads(last:50){totalCount nodes{isResolved comments(last:1){nodes{author{login __typename} createdAt}}}}
 comments(last:50){nodes{author{login __typename} createdAt body}}
 commits(last:1){nodes{commit{committedDate statusCheckRollup{contexts(first:100){totalCount nodes{
   __typename ... on CheckRun{name conclusion status startedAt checkSuite{workflowRun{workflow{name}}}}
   ... on StatusContext{context state createdAt}}}}}}}
 history:commits(last:15){nodes{commit{committedDate status{
   smoke:context(name:"qa/smoke"){state createdAt description}
   auto:context(name:"Automation Result"){state createdAt description}}}}}
"""

SNAPSHOT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["key", "jira_ok", "jira_status", "issue_title", "manual_test", "manual_checks_pending",
                 "jira_gate", "last_other_comment", "vision_ok", "vision"],
    "properties": {
        "key": {"type": "string"},
        "jira_ok": {"type": "boolean"},
        "jira_status": {"type": ["string", "null"]},
        "issue_title": {"type": ["string", "null"]},
        "manual_test": {
            "type": "object", "additionalProperties": False, "required": ["result", "at"],
            "properties": {
                "result": {"type": "string",
                           "enum": ["PASS", "FAIL", "WORKFLOW-FAIL", "BLOCKED", "NOT APPLICABLE", "OTHER", "NONE"]},
                "at": {"type": ["string", "null"]},
            },
        },
        "manual_checks_pending": {"type": "integer"},
        "jira_gate": {"type": ["string", "null"]},
        "last_other_comment": {
            "type": ["object", "null"], "additionalProperties": False,
            "required": ["author", "at", "excerpt"],
            "properties": {"author": {"type": "string"}, "at": {"type": "string"},
                           "excerpt": {"type": "string"}},
        },
        "vision_ok": {"type": "boolean"},
        "vision": {
            "type": "object", "additionalProperties": False,
            "required": ["found", "request_type", "status", "created_at"],
            "properties": {"found": {"type": "boolean"}, "request_type": {"type": ["string", "null"]},
                           "status": {"type": ["string", "null"]},
                           "created_at": {"type": ["string", "null"]}},
        },
    },
}

PROMPT = """Collect status for Jira issue {key}. Load the tools with ToolSearch first, then make exactly these calls:
1. mcp__plugin_atlassian_atlassian__getJiraIssue: cloudId "{cloud}", issueIdOrKey "{key}", fields ["status", "summary"].
2. mcp__plugin_atlassian_atlassian__listJiraIssueComments: same cloudId and key, orderBy "-created", maxResults 25.
3. mcp__plugin_zoe_zoe__platform_vision: action "call", tool "vision__vision_get_task", arguments {{"task_id": "{key}", "compact": false}}.
Then fill the schema:
- key: "{key}".
- jira_ok: true only if calls 1 and 2 both succeeded.
- jira_status: the status name.
- issue_title: the value of the issue's "summary" field from call 1, copied verbatim (it is the ticket title). Never write your own description of the findings here.
- manual_test: the newest comment containing a manual-tester report ("Result: PASS", "Result: FAIL", "Result: WORKFLOW-FAIL", "Result: BLOCKED", "Result: NOT APPLICABLE", ...). result is that word (OTHER if it is something else); at is that comment's created time, copied as returned. NONE and null if there is no such comment.
- manual_checks_pending: number of cases listed in the newest "Manual check required" comment, or 0 if there is none or a newer comment says those checks were done.
- jira_gate: one short English sentence naming a transition an "Automation for Jira" comment blocks, ONLY if that block still applies now. It does not apply (use null) when the current status is already past the blocked transition (for example the issue is In Code Review, In Review, Ready To Test or later and the comment blocked starting development), when a newer comment shows the condition was met (for example a later task score of 70 or more, or a newer manual test report), or when nothing blocks. Otherwise null.
- last_other_comment: newest comment written by a person other than "{me}"; skip automated accounts (Automation for Jira, any bot or AI reviewer). author, created time copied as returned, and a plain-text excerpt of at most 200 characters. null if none.
- vision_ok: true only if call 3 succeeded (a "not found" answer is a success).
- vision: from call 3. found=false and nulls if the task was not found. created_at copied as returned.
Do not guess. If a call fails, set its *_ok flag to false and leave the fields it feeds empty (null, NONE, 0)."""

_refresh = {"running": False, "done": 0, "total": 0, "errors": [], "started_at": None, "finished_at": None}
_lock = threading.Lock()
_github = {"marks": {}, "prs": {}}
_required = {}  # (repo, base branch) -> required check names, read again on every full read
_jira = {}
_last_keys = []
_me = None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_time(value):
    if not value:
        return None
    value = str(value)
    if value.isdigit():
        return datetime.fromtimestamp(int(value), timezone.utc)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_time(value):
    dt = parse_time(value)
    return dt.astimezone().strftime("%d.%m %H:%M") if dt else "?"


def failure_text(out, err):
    """`claude -p` reports its errors as JSON on stdout and leaves stderr empty."""
    try:
        text = str(json.loads(out)["result"])
    except (ValueError, KeyError, TypeError):
        text = err.strip() or out.strip()
    if "rate limit exceeded" in text:
        return "GitHub kotası doldu, en geç bir saat içinde kendiliğinden açılır"
    if "Failed to authenticate" in text:
        return "Claude oturumu kapanmış, terminalde 'claude auth login' çalıştır"
    return text[-300:]


def run(argv, timeout):
    """Run argv with a hard deadline; on timeout kill the whole process group (claude spawns MCP children)."""
    with subprocess.Popen(argv, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, text=True, start_new_session=True) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise RuntimeError(f"{argv[0]} {timeout} sn içinde bitmedi") from None
            raise
    if proc.returncode != 0:
        raise RuntimeError(f"{argv[0]} hata verdi ({proc.returncode}): {failure_text(out, err)}")
    return out


def github_login():
    global _me
    if _me is None:
        _me = run(["gh", "api", "user", "--jq", ".login"], GH_TIMEOUT).strip()
    return _me


def graphql(query, *variables):
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    for variable in variables:
        argv += ["-f", variable]
    return json.loads(run(argv, GH_TIMEOUT))["data"]


def search_marks():
    marks, cursor = {}, None
    while True:
        search = graphql(SEARCH % MARK_FIELDS, "q=is:pr is:open author:@me archived:false",
                         *([f"after={cursor}"] if cursor else []))["search"]
        marks.update({n["id"]: n for n in search["nodes"] if n})
        if not search["pageInfo"]["hasNextPage"]:
            return marks
        cursor = search["pageInfo"]["endCursor"]


def read_details(ids):
    chunks = [ids[i:i + 5] for i in range(0, len(ids), 5)]
    with ThreadPoolExecutor(PARALLEL) as pool:
        pages = pool.map(lambda chunk: graphql(DETAILS % PR_FIELDS, *(f"ids[]={i}" for i in chunk))["nodes"], chunks)
        prs = {pr["id"]: pr for page in pages for pr in page if pr}
    for pr in prs.values():
        pr["required"] = required_checks(pr["repository"]["nameWithOwner"], pr["baseRefName"])
    return prs


def required_checks(repo, base):
    """The branch endpoint lists the required checks without admin rights; GraphQL's branchProtectionRule needs them."""
    if (repo, base) not in _required:
        try:
            out = run(["gh", "api", f"repos/{repo}/branches/{base}", "--jq", ".protection.required_status_checks.contexts // []"], GH_TIMEOUT)
            _required[repo, base] = json.loads(out)
        except (RuntimeError, ValueError):
            return []  # unknown this time, asked again on the next read
    return _required[repo, base]


def read_prs(full):
    """GitHub's quota is shared with every other gh call: one point finds out what changed, only that is read in full."""
    github_login()
    if full:
        _required.clear()
    marks = search_marks()
    known = {} if full else _github["prs"]
    prs = {i: known[i] for i, mark in marks.items() if i in known and mark == _github["marks"].get(i)}
    prs.update(read_details([i for i in marks if i not in prs]))
    _github.update(marks=marks, prs=prs)
    return [prs[i] for i in marks if i in prs]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):  # urllib would send the Authorization header to the new host
        return None


JIRA_HTTP = urllib.request.build_opener(NoRedirect)


def jira_call(path, body=None):
    auth = base64.b64encode(f"{JIRA_EMAIL}:{JIRA_TOKEN}".encode()).decode()
    request = urllib.request.Request(JIRA_API + path, data=json.dumps(body).encode() if body else None, headers={
        "Authorization": f"Basic {auth}", "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with JIRA_HTTP.open(request, timeout=JIRA_TIMEOUT) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RuntimeError(JIRA_ERRORS.get(exc.code, f"Jira {exc.code} döndürdü")) from None
    except OSError as exc:
        raise RuntimeError(f"Bağlantı kurulamadı ({getattr(exc, 'reason', exc)})") from None


def token_owner():
    """The token owner's Jira name, from their newest assigned issue: /myself needs a scope beyond read:jira-work."""
    found = jira_call("/search/jql", {"jql": "assignee = currentUser() ORDER BY updated DESC", "fields": ["assignee"], "maxResults": 1})
    return found["issues"][0]["fields"]["assignee"]["displayName"] if found["issues"] else ""


def adf_text(node):
    """Plain text of a Jira document, one line per block."""
    kind, attrs = node["type"], node.get("attrs") or {}
    if kind == "text":
        return node["text"]
    if kind == "hardBreak":
        return "\n"
    text = "".join(map(adf_text, node.get("content") or [])) or str(attrs.get("text") or attrs.get("url") or "")
    return text if kind in ADF_INLINE else text + "\n"


LIVE_ONLY = {"fetched_at": None, "error": None, "vision": None}  # drops what the snapshot says once Jira is live


def report_counts(text):
    """Cases of a report; the ones in its total and in no other counter were never run (Untested in BrowserStack)."""
    if not (m := COUNTS_RE.search(text)):
        return None
    *run, total = map(int, m.groups())
    return dict(zip(("pass", "fail", "blocked", "mocked", "untested"), (*run, max(0, total - sum(run)))))


def jira_entry(fields, comments):
    """What one issue says; `comments` are newest first."""
    said = [(c["created"], c["author"], adf_text(c["body"])) for c in comments]
    reports = [(at, m.group(1), report_counts(text)) for at, _, text in said if REPORT_FOOTER in text and (m := REPORT_RE.search(text))]
    tested_at, result, counts = reports[0] if reports else (None, "NONE", None)
    after_test = [(author["displayName"], text) for at, author, text in said
                  if not tested_at or parse_time(at) > parse_time(tested_at)]
    pending = next((int(m.group(1)) for _, text in after_test if (m := PENDING_RE.search(text))), 0)
    status = fields["status"]["name"]
    blocked = status.lower() not in PAST_TESTING and any(
        name == "Automation for Jira" and "cannot be moved to Testing" in text for name, text in after_test)
    note = next((at for at, author, text in said if author["displayName"] == JIRA_NAME and NOT_NEEDED_RE.match(text)), None)
    if note and not reports:
        tested_at, result = note, "NOT NEEDED"
    atlas = next(((at, m.group(1)) for at, _, text in said if (m := AUTOMATION_RE.search(text))), (None, None))
    other = next(({"author": author["displayName"], "at": at, "excerpt": " ".join(text.split())[:200]}
                  for at, author, text in said if author.get("accountType") == "atlassian"
                  and author["displayName"] not in JIRA_ROBOTS | {JIRA_NAME} and not any(m in text for m in AI_MARKS)), None)
    return {"jira_ok": True, "jira_status": status, "issue_title": fields["summary"],
            "manual_test": {"result": result, "at": tested_at}, "manual_counts": counts, "manual_checks_pending": pending,
            "jira_gate": "Manual tester koşulmadığı için Testing'e alınamıyor." if blocked else None,
            "last_other_comment": other, "automation_started": atlas[0] if atlas[1] == "Started" else None, **LIVE_ONLY}


def read_jira(full):
    """One call finds out which issues changed; only their comments are read."""
    keys = list(_last_keys)
    found = jira_call("/issue/bulkfetch", {"issueIdsOrKeys": keys, "fields": ["summary", "status", "updated"]})["issues"]
    issues = {issue["key"]: issue["fields"] for issue in found}
    changed = [k for k, fields in issues.items() if full or _jira.get(k, (None,))[0] != fields]
    with ThreadPoolExecutor(PARALLEL) as pool:
        pages = pool.map(lambda k: jira_call(f"/issue/{k}/comment?orderBy=-created&maxResults=100")["comments"], changed)
        _jira.update({k: (issues[k], jira_entry(issues[k], comments)) for k, comments in zip(changed, pages)})
    missing = {"jira_ok": False, "manual_test": {"result": "NONE", "at": None}, **LIVE_ONLY}
    return {k: _jira[k][1] if k in issues else missing for k in keys}


class Source:
    """Reads in the background while a page keeps asking; only the very first page waits for a read."""

    def __init__(self, read, every):
        self.read, self.every = read, every
        self.data = self.at = self.error = self.thread = None
        self.due, self.full_due, self.lock = 0.0, 0.0, threading.Lock()

    def get(self):
        with self.lock:
            if time.monotonic() >= self.due and not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self.refresh, daemon=True)
                self.thread.start()
        if self.data is None and self.error is None:
            self.thread.join()
        return self.data, self.at, self.error

    def refresh(self):
        wait, full = RETRY_EVERY, time.monotonic() >= self.full_due
        try:
            self.data, self.at, self.error = self.read(full), now_iso(), None
            wait = self.every
            if full:
                self.full_due = time.monotonic() + FULL_EVERY
        except Exception as exc:  # pages keep the last good data and show the reason
            self.error = str(exc)
        self.due = time.monotonic() + wait


def is_human(author, me):
    return bool(author) and author.get("__typename") != "Bot" and author.get("login") != me


def login(author):
    return (author or {}).get("login", "?")


def chk(cid, state, label, detail=""):
    return {"id": cid, "state": state, "label": label, "detail": detail}


def ci_check(pr):
    commits = pr["commits"]["nodes"]
    rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
    contexts = rollup["contexts"] if rollup else {"totalCount": 0, "nodes": []}
    latest = {}
    for c in contexts["nodes"]:
        if (c.get("name") or c.get("context")) in AUTOMATION_STATUSES:
            continue
        if c["__typename"] == "CheckRun":
            workflow = ((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}
            key, state = (workflow.get("name"), c["name"]), c.get("conclusion") or c.get("status")
            # An unfinished run is the current one, whatever its start time says ("~" sorts after dates).
            at = (c.get("startedAt") or "") if c.get("conclusion") else "~"
        else:
            key, state, at = ("status", c["context"]), c.get("state"), c.get("createdAt") or ""
        if key not in latest or at >= latest[key][0]:
            latest[key] = (at, state)
    states = {}
    for (_, name), (_, state) in latest.items():
        states.setdefault(state, set()).add(name)
    cancelled = states.get("CANCELLED", set())
    running = set().union(*(n for s, n in states.items() if s in CHECK_RUNNING))
    failed = set().union(*(n for s, n in states.items() if s not in CHECK_OK | CHECK_RUNNING | {"CANCELLED"}))
    # GitHub reports a required check only once it runs; until then the pull request cannot be merged.
    missing = set(pr.get("required", ())) - AUTOMATION_STATUSES - {name for _, name in latest}
    parts = [f"{title}: {', '.join(sorted(names))}." for title, names in
             (("Kırık", failed), ("İptal edilmiş, tekrar çalıştır", cancelled), ("Bekleyen", running),
              ("Zorunlu ama sonuç gelmedi", missing)) if names]
    detail = " ".join(parts)
    if failed:
        return chk("ci", "fail", f"{len(failed)} kırık", detail)
    if cancelled:
        return chk("ci", "fail", f"{len(cancelled)} iptal", detail)
    if running or missing:
        return chk("ci", "wait", f"{len(running | missing)} bekliyor", detail)
    if contexts["totalCount"] > len(contexts["nodes"]):
        return chk("ci", "unknown", "Bilinmiyor", f"{contexts['totalCount']} check'in yalnızca {len(contexts['nodes'])} tanesi okundu.")
    if not latest:
        return chk("ci", "na", "Check yok")
    return chk("ci", "pass", "Geçti", "Bütün check'ler geçti.")


def review_check(pr, me):
    opinions = {r["author"]["login"]: r["state"] for r in pr["latestOpinionatedReviews"]["nodes"]
                if is_human(r["author"], me)}
    approvers = ", ".join(sorted(w for w, s in opinions.items() if s == "APPROVED"))
    changers = ", ".join(sorted(w for w, s in opinions.items() if s == "CHANGES_REQUESTED"))
    requested = ", ".join(r["requestedReviewer"].get("login") or r["requestedReviewer"].get("name")
                          for r in pr["reviewRequests"]["nodes"] if r["requestedReviewer"])
    decision = pr["reviewDecision"]
    if changers or decision == "CHANGES_REQUESTED":
        return chk("review", "fail", "Değişiklik istendi", f"{changers or 'Bir reviewer'} değişiklik istedi.")
    if approvers and decision != "REVIEW_REQUIRED":
        return chk("review", "pass", "Onaylı", f"{approvers} onayladı.")
    if pr["isDraft"]:
        return chk("review", "na", "Draft")
    waiting = f" Beklenen: {requested}." if requested else ""
    if approvers:
        return chk("review", "wait", "Onay eksik", f"{approvers} onayladı ama zorunlu review tamamlanmadı.{waiting}")
    if decision == "APPROVED":
        return chk("review", "wait", "Sadece bot", f"GitHub onaylı sayıyor ama insan onayı yok.{waiting}")
    if requested:
        return chk("review", "wait", "Bekliyor", f"Review beklenen: {requested}.")
    return chk("review", "fail", "İstenmemiş", "İnsan onayı da review isteği de yok, reviewer ekle.")


def comment_check(pr, me):
    threads = [t["comments"]["nodes"][-1] for t in pr["reviewThreads"]["nodes"]
               if not t["isResolved"] and t["comments"]["nodes"]]
    open_threads = [c for c in threads if login(c["author"]) != me]
    reviews = [r for r in pr["reviews"]["nodes"] if r["submittedAt"]]
    spoken = [(c["author"], c["createdAt"], c["body"]) for c in pr["comments"]["nodes"]]
    spoken += [(r["author"], r["submittedAt"], r["body"]) for r in reviews if r["state"] != "APPROVED" and r["body"].strip()]
    mine = [parse_time(at) for author, at, _ in spoken if login(author) == me]
    mine += [parse_time(r["submittedAt"]) for r in reviews if login(r["author"]) == me]
    last_mine = max(mine, default=None)
    approved_at = {login(r["author"]): parse_time(r["submittedAt"]) for r in pr["latestOpinionatedReviews"]["nodes"]
                   if r["state"] == "APPROVED"}
    unanswered = []
    for author, at, body in spoken:
        when, approved = parse_time(at), approved_at.get(login(author))
        if is_human(author, me) and (not last_mine or when > last_mine) and not (approved and approved >= when):
            unanswered.append((when, login(author), at, " ".join(body.split())[:160]))
    parts = []
    if open_threads:
        who = ", ".join(sorted({login(c["author"]) for c in open_threads}))
        parts.append(f"{len(open_threads)} çözülmemiş review yorumu cevap bekliyor ({who}).")
    if unanswered:
        _, who, at, text = max(unanswered)
        parts.append(f"{who} ({fmt_time(at)}): {text}")
    if (parts or threads) and review_check(pr, me)["state"] == "pass":
        left = " ".join(parts) or f"{len(threads)} review yorumu resolve edilmedi."
        return chk("comments", "pass", "Onaylı", f"{left} PR onaylı ve değişiklik istenmedi, cevap şart değil.")
    if parts:
        return chk("comments", "fail", f"{len(open_threads) + len(unanswered)} cevap bekliyor", " ".join(parts))
    unread = pr["reviewThreads"]["totalCount"] - len(pr["reviewThreads"]["nodes"])
    if unread > 0:
        return chk("comments", "unknown", "Bilinmiyor", f"{unread} review yorumu okunmadı, GitHub'da bak.")
    if threads:
        return chk("comments", "wait", f"{len(threads)} resolve bekliyor", f"{len(threads)} review yorumu cevaplandı, resolve edilmedi.")
    return chk("comments", "pass", "Cevapsız yok", "Cevap bekleyen yorum yok.")


def merge_check(pr):
    if pr["mergeable"] == "CONFLICTING":
        return chk("merge", "fail", "Conflict", "Base branch ile conflict var." + (" PR draft." if pr["isDraft"] else ""))
    if pr["isDraft"]:
        return chk("merge", "wait", "Draft", "Hazır olunca 'Ready for review' yap.")
    if pr["mergeable"] != "MERGEABLE":
        return chk("merge", "unknown", "Hesaplanıyor", "GitHub conflict durumunu henüz hesaplamadı.")
    return chk("merge", "pass", "Conflict yok", "Base branch ile conflict yok.")


def automation_results(commit):
    status = commit["status"] or {}
    return {label: status[key] for key, label in (("smoke", "Smoke"), ("auto", "Otomasyon")) if status.get(key)}


def automation_check(pr, snap):
    required = AUTOMATION_STATUSES & set(pr.get("required", ()))
    listed = pr["repository"]["name"] in AUTOMATION_REPOS
    needed = "fail" if required or listed else "wait"
    # A base branch that requires only one of the suites does not wait for the other.
    labels = [label for status, label in (("qa/smoke", "Smoke"), ("Automation Result", "Otomasyon"))
              if listed or not required or status in required]
    commits = [n["commit"] for n in pr["history"]["nodes"]]
    head = automation_results(commits[-1]) if commits else {}
    states = {r["state"] for r in head.values()}
    detail = " ".join(f"{label}: {r['state']} ({fmt_time(r['createdAt'])}), {r['description'] or 'açıklama yok'}."
                      for label, r in head.items())
    if states & {"FAILURE", "ERROR"}:
        return chk("automation", "fail", "Kaldı", detail)
    if states & {"PENDING", "EXPECTED"}:
        return chk("automation", "wait", "Koşuyor", detail)
    missing = [label for label in labels if label not in head]
    if not missing:
        return chk("automation", "pass", "Geçti", detail)
    if head:
        return chk("automation", needed, f"{missing[0]} eksik", f"{detail} {missing[0]} sonucu son commit'te yok.")
    vision = (snap or {}).get("vision") or {}
    raised, committed = parse_time(vision.get("created_at")), parse_time(commits[-1]["committedDate"]) if commits else None
    # Repositories outside the mandatory list may never get these statuses, so a machine promises them nothing.
    if needed == "fail" and vision.get("request_type") == "automation" and raised and committed and raised > committed:
        return chk("automation", "wait", "Sonuç bekleniyor", f"Otomasyon makinesi kaldırılmış ({fmt_time(vision['created_at'])}), PR'a sonuç gelmemiş.")
    started = parse_time((snap or {}).get("automation_started"))
    if needed == "fail" and started and committed and started > committed and datetime.now(timezone.utc) - started < AUTOMATION_LIMIT:
        return chk("automation", "wait", "Koşuyor", f"Otomasyon başladı ({fmt_time(snap['automation_started'])}), sonucu bekleniyor.")
    earlier = next((r for r in map(automation_results, reversed(commits[:-1])) if r), None)
    if earlier and all(label in earlier for label in labels) and all(r["state"] == "SUCCESS" for r in earlier.values()):
        when = fmt_time(max(r["createdAt"] for r in earlier.values()))
        return chk("automation", needed, "Tekrar koş", f"Önceki commit'te geçmişti ({when}), sonrasında PR'a commit geldi.")
    if earlier:
        return chk("automation", needed, "Koşulacak", "Önceki commit'te geçmemişti, son commit'te sonuç yok.")
    if needed == "fail":
        return chk("automation", "fail", "Koşulacak", f"Son commit'te {' ve '.join(labels).lower()} sonucu yok.")
    return chk("automation", "na", "Gerekmiyor")


def pr_checks(pr, me, snap):
    return [comment_check(pr, me), review_check(pr, me), ci_check(pr), merge_check(pr), automation_check(pr, snap)]


def last_commit_time(prs):
    times = [parse_time(p["commits"]["nodes"][0]["commit"]["committedDate"]) for p in prs if p["commits"]["nodes"]]
    return max((t for t in times if t), default=None)


def manual_check(snap, prs):
    check, counts = manual_result(snap, prs), (snap or {}).get("manual_counts") or {}
    if any(counts.values()):
        check["detail"] += f" {', '.join(f'{n} {name}' for name, n in counts.items())}."
    return {**check, "sub": ", ".join(f"{n}\u00a0{name}" for name, n in counts.items() if n)}


def manual_result(snap, prs):
    if not snap or "manual_test" not in snap:
        reason = (snap or {}).get("error")
        return chk("manual", "unknown", "Bilinmiyor", f"Jira okunamadı: {reason}" if reason else "Jira verisi yok, yenile.")
    if not snap["jira_ok"]:
        return chk("manual", "unknown", "Bilinmiyor", "Task Jira'da bulunamadı ya da okunamadı.")
    result, at = snap["manual_test"]["result"], snap["manual_test"]["at"]
    when = fmt_time(at)
    if result == "NONE":
        return chk("manual", "fail", "Koşulmadı", "Jira'da manual tester raporu yok.")
    if result == "NOT APPLICABLE":
        return chk("manual", "na", "Gerekmiyor", f"Manual tester test edilecek yüzey bulmadı ({when}).")
    if result == "NOT NEEDED":
        return chk("manual", "na", "Gerekmiyor", f"Jira'ya manuel test gerekmediğini yazmışsın ({when}).")
    if result not in MANUAL_LABELS:
        return chk("manual", "unknown", "Sonuç belirsiz", f"Rapor var ama sonucu okunamadı ({when}).")
    state = "fail" if result == "FAIL" or (snap.get("manual_counts") or {}).get("fail") else "wait"
    if result != "PASS":
        return chk("manual", state, MANUAL_LABELS[result], f"Son manual test sonucu {result} ({when}).")
    tested, committed = parse_time(at), last_commit_time(prs)
    if tested and committed and committed > tested:
        return chk("manual", state, "Tekrar koş", f"PASS ({when}), ama sonrasında PR'a commit geldi.")
    if snap["manual_checks_pending"] > 0:
        n = snap["manual_checks_pending"]
        return chk("manual", state, f"{n} case bekliyor", f"PASS ({when}), ama Jira'ya göre {n} manuel case bir kişinin kontrolünü bekliyor.")
    return chk("manual", "pass", "Geçti", f"PASS ({when}).")


def worst(checks):
    return min(checks, key=lambda c: STATE_ORDER[c["state"]])


def pr_column(checks):
    w = worst(checks)
    same = sum(c["state"] == w["state"] for c in checks)
    show = len(checks) > 1 and w["state"] not in ("pass", "na")
    return {**w, "sub": f"{same}/{len(checks)} PR" if show else ""}


def merge_ready(group, pr_list, manual):
    """GitHub lets every PR merge, reviews are done and the tests passed, if not on the last commit then on an earlier one."""
    if not all(p.get("mergeStateStatus") in MERGE_BUTTON_ON and not p["isDraft"] for p in group):
        return False
    done = lambda c: c["state"] in ("pass", "na")
    passed_before = lambda c: c["label"] == "Tekrar koş"
    for p in pr_list:
        comments, review, _, _, automation = p["checks"]
        if not (done(comments) and done(review) and (done(automation) or passed_before(automation))):
            return False
    # A PASS report that still lists failed cases is red, rerun or not.
    return done(manual) or passed_before(manual) and manual["state"] == "wait"


def task_key(pr):
    m = KEY_RE.search(pr["title"]) or KEY_RE.search(pr["headRefName"])
    return m.group(1) if m else None


def build_tasks(prs, snapshot, me):
    groups = {}
    for pr in prs:
        groups.setdefault(task_key(pr), []).append(pr)
    tasks, hidden = [], 0
    for key, group in groups.items():
        snap = snapshot.get(key) if key else None
        if ((snap or {}).get("jira_status") or "").lower() in HIDDEN_STATUSES:
            hidden += 1
            continue
        pr_list = [{"repo": p["repository"]["name"], "number": p["number"], "url": p["url"],
                    "title": p["title"], "checks": pr_checks(p, me, snap)} for p in group]
        own = [manual_check(snap, group) if key else chk("manual", "na", "Task yok")]
        fetched = parse_time((snap or {}).get("fetched_at"))
        stale = bool(fetched) and datetime.now(timezone.utc) - fetched > STALE_AFTER
        columns = [pr_column(checks) for checks in zip(*(p["checks"] for p in pr_list))]
        columns[4:4] = [{**c, "sub": f"{fetched.astimezone():%d.%m} verisi" if stale and c["state"] != "na" else c.get("sub", "")} for c in own]
        gate = (snap or {}).get("jira_gate")
        states = {c["state"] for c in columns} | ({"fail"} if gate else set())
        tasks.append({
            "key": key or "Task'sız",
            "title": (snap or {}).get("issue_title") or re.sub(r"^\s*[A-Z][A-Z0-9]+-\d+\s*\|\s*", "", group[0]["title"]),
            "jira_url": JIRA_BROWSE + key if key else None,
            "jira_status": (snap or {}).get("jira_status"), "jira_gate": gate,
            "last_comment": (snap or {}).get("last_other_comment"),
            "error": (snap or {}).get("error"), "fetched_at": (snap or {}).get("fetched_at"),
            "group": "ready" if not gate and merge_ready(group, pr_list, own[0])
            else "problem" if "fail" in states else "waiting" if states & {"wait", "unknown"} else "ready",
            "columns": columns, "own": own, "prs": pr_list,
        })
    tasks.sort(key=lambda t: (-sum(c["state"] == "fail" for c in t["columns"]), t["key"]))
    return tasks, hidden


def with_live_jira(snapshot, live):
    return {key: {**snapshot.get(key, {}), **live.get(key, {})} for key in snapshot.keys() | live.keys()}


def load_snapshot():
    try:
        return json.loads(SNAPSHOT.read_text())
    except FileNotFoundError:
        return {}


def save_snapshot(snap):
    tmp = SNAPSHOT.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1) + "\n")
    os.replace(tmp, SNAPSHOT)


def validate_entry(entry, key):
    """Model output crosses a trust boundary: reject anything that does not match the schema shape."""
    if not isinstance(entry, dict) or entry.get("key") != key:
        raise ValueError(f"unexpected key in model output: {entry.get('key') if isinstance(entry, dict) else entry!r}")
    missing = [f for f in SNAPSHOT_SCHEMA["required"] if f not in entry]
    if missing:
        raise ValueError(f"model output missing {missing}")
    if entry["manual_test"].get("result") not in SNAPSHOT_SCHEMA["properties"]["manual_test"]["properties"]["result"]["enum"]:
        raise ValueError(f"bad manual_test.result {entry['manual_test'].get('result')!r}")
    if not isinstance(entry["manual_checks_pending"], int) or entry["manual_checks_pending"] < 0:
        raise ValueError("bad manual_checks_pending")
    return entry


def fetch_jira_vision(key):
    out = run(["claude", "-p", PROMPT.format(key=key, cloud=CLOUD_ID, me=JIRA_NAME),
               "--model", "haiku", "--output-format", "json",
               "--json-schema", json.dumps(SNAPSHOT_SCHEMA),
               "--no-session-persistence", "--disable-slash-commands",
               "--allowedTools", "ToolSearch mcp__plugin_atlassian_atlassian__getJiraIssue "
               "mcp__plugin_atlassian_atlassian__listJiraIssueComments mcp__plugin_zoe_zoe__platform_vision"],
              CLAUDE_TIMEOUT)
    result = json.loads(out)
    if result.get("is_error"):
        raise RuntimeError(str(result.get("result"))[:300])
    return validate_entry(result.get("structured_output"), key)


def refresh_worker(keys):
    snap = load_snapshot()
    try:
        with ThreadPoolExecutor(PARALLEL) as pool:
            futures = {pool.submit(fetch_jira_vision, k): k for k in keys}
            for fut in as_completed(futures):
                key = futures[fut]
                try:
                    snap[key] = {**fut.result(), "fetched_at": now_iso()}
                except Exception as exc:  # keep the previous data, flag it as stale
                    snap[key] = {**snap.get(key, {}), "error": str(exc)[:300]}
                    with _lock:
                        _refresh["errors"].append(f"{key}: {str(exc)[:200]}")
                save_snapshot(snap)
                with _lock:
                    _refresh["done"] += 1
    finally:
        with _lock:
            _refresh.update(running=False, finished_at=now_iso())


def start_refresh(keys):
    with _lock:
        if _refresh["running"]:
            return False
        _refresh.update(running=True, done=0, total=len(keys), errors=[], started_at=now_iso(), finished_at=None)
    threading.Thread(target=refresh_worker, args=(keys,), daemon=True).start()
    return True


GITHUB = Source(read_prs, GITHUB_EVERY)
JIRA = Source(read_jira, JIRA_EVERY)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:  # the page was closed or reloaded before its answer
            pass

    def _host_ok(self):
        # Blocks DNS-rebinding pages from reading the API.
        return self.headers.get("Host") in {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

    def do_GET(self):
        global _last_keys
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        if self.path == "/":
            return self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/tasks":
            prs, read_at, github_error = GITHUB.get()
            if prs is None:
                return self._send(502, {"error": f"GitHub okunamadı: {github_error}"})
            # Hidden (Rejected) tasks stay in the refresh so they reappear once they move on.
            _last_keys = sorted({k for k in map(task_key, prs) if k})
            live, jira_at, jira_error = JIRA.get() if JIRA_TOKEN else (None, None, None)
            tasks, hidden = build_tasks(prs, with_live_jira(load_snapshot(), live or {}), _me)
            with _lock:
                status = dict(_refresh)
            return self._send(200, {
                "generated_at": read_at, "github_error": github_error, "refresh": status, "hidden": hidden, "tasks": tasks,
                "jira": {"live": bool(JIRA_TOKEN), "at": jira_at, "error": jira_error},
                "columns": [{"id": c, "label": label} for c, label in COLUMNS]})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        # The custom header forces a CORS preflight, so other sites cannot trigger paid refreshes.
        if not self._host_ok() or self.headers.get("X-Requested-With") != "pr-dashboard":
            return self._send(403, {"error": "forbidden"})
        if self.path != "/api/refresh":
            return self._send(404, {"error": "not found"})
        if not _last_keys:
            return self._send(409, {"error": "Önce sayfayı yükle"})
        started = start_refresh(list(_last_keys))
        return self._send(202 if started else 409, {"started": started})


if __name__ == "__main__":
    if not JIRA_SITE:
        raise SystemExit("JIRA_SITE eksik, settings.sh içine yaz (README'ye bak).")
    with urllib.request.urlopen(f"https://{JIRA_SITE}/_edge/tenant_info", timeout=10) as reply:
        CLOUD_ID = json.load(reply)["cloudId"]
    JIRA_API = f"https://api.atlassian.com/ex/jira/{CLOUD_ID}/rest/api/3"
    if JIRA_TOKEN and not JIRA_NAME:
        try:
            JIRA_NAME = token_owner()
        except RuntimeError as exc:
            print(f"Jira adın okunamadı ({exc}), JIRA_NAME ile verebilirsin.")
    print(f"PR dashboard: http://127.0.0.1:{PORT}  (Jira: {'canlı' if JIRA_TOKEN else 'token yok, tuşla yenilenir'}, ad: {JIRA_NAME or '?'})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
