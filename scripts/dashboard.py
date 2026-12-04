#!/usr/bin/env python3
"""The dashboard of scripts/formalize.sh, which `scripts/formalize.sh ui` serves on localhost.

It shows the rounds and their slots, the commits, the paper's pull requests to LMLExplore, the
Tau Ceti workers, the costs and the progress of the paper, on one timeline, and follows a run
live. It changes nothing: it reads

- .tauceti/ of the main checkout: the round logs, events.jsonl and formalize.log (which
  formalize.sh writes), the slots and their claims, the workers' state and logs;
- the Claude Code transcripts of the rounds, of the workers and of your own sessions in the
  folder (~/.claude/projects/, or $CLAUDE_CONFIG_DIR/projects/): their cost, tokens and activity;
- git: the commits of the main checkout, and the history of formalization.yaml;
- PAPER_ROADMAP.md, and with gh, the paper's pull requests to LMLExplore.

The costs are those Claude Code records for each session: what the tokens would cost at API
prices, also on a subscription. A session still running has no recorded cost yet; its cost is
estimated from its output tokens, at the paper's average price per output token.

Usage: scripts/dashboard.py [--root DIR] [--port N] [--host ADDR] [--no-open]
"""

import argparse
import glob
import http.server
import json
import os
import re
import shlex
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = ["Tag", "Refresh", "Refactor pull request", "Advance", "Decide", "Bump", "Phase 1"]


def run(cmd, cwd=None, timeout=60):
    """The output of a command, or None when it fails."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def iso_epoch(s):
    """Seconds since the epoch of an ISO 8601 time, such as a transcript's timestamp."""
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def local_epoch(s, fmt):
    try:
        return time.mktime(time.strptime(s, fmt))
    except ValueError:
        return None


def read(path, limit=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read() if limit is None else f.read(limit)
    except OSError:
        return None


def tail(path, nbytes):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    return data if size <= nbytes else data.split("\n", 1)[-1]


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def job_kind(text):
    """The job of a claim's first line or a commit's subject: `Advance: Theorem 1` is Advance."""
    if not text:
        return None
    head = text.split(":", 1)[0].strip()
    for j in JOBS:
        if head.lower() == j.lower():
            return j
    return None


def short(s, n):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


# Transcripts ------------------------------------------------------------------------------------

def tool_desc(name, inp):
    """A short description of a tool call, as Claude Code shows it."""
    if not isinstance(inp, dict):
        return name
    for key in ("description", "file_path", "pattern", "skill", "prompt", "command", "url", "query"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            if key == "file_path":
                v = v.rsplit("/", 2)
                v = "/".join(v[-2:])
            return short(v, 160)
    return name


COMMIT_RE = re.compile(
    r"git(?:\s+-C\s+\S+)?\s+commit\b[^\n]*?(?:-m\s+|--message[= ])(?:\"\$\(cat <<'?(\w+)'?\n(.*?)\n|\"([^\"\n]+)|'([^'\n]+))",
    re.S,
)
HEREDOC_F_RE = re.compile(r"git(?:\s+-C\s+\S+)?\s+commit\b[^\n]*?-F\s*-[^\n]*<<\s*'?(\w+)'?\n(.*?)\n", re.S)
# A round writing its claim: `cat > .tauceti/claim <<'EOF'`, `cat <<'EOF' > .tauceti/claim`, or
# `echo '…' > .tauceti/claim`; the first line is the job.
CLAIM_RES = [
    re.compile(r">\s*\S*\.tauceti/claim\b\S*\s*<<-?\s*['\"]?\w+['\"]?[^\n]*\n(?P<first>[^\n]*)"),
    re.compile(r"<<-?\s*['\"]?\w+['\"]?\s*>\s*\S*\.tauceti/claim\b[^\n]*\n(?P<first>[^\n]*)"),
]


def echoed_claim(cmd):
    """The first line that `echo … > .tauceti/claim` or `printf … > .tauceti/claim` writes."""
    for line in cmd.splitlines():
        if ".tauceti/claim" not in line:
            continue
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=True)
            lex.whitespace_split = True
            toks = list(lex)
        except ValueError:
            continue
        for i, tok in enumerate(toks):
            if tok not in (">", ">|") or i + 1 >= len(toks) or not toks[i + 1].endswith(".tauceti/claim"):
                continue
            j = i - 1
            while j >= 0 and toks[j] not in ("&&", "||", ";", "|", "(", ")"):
                j -= 1
            args = toks[j + 1: i]
            if len(args) < 2:
                continue
            if args[0] == "echo":
                text = " ".join(a for a in args[1:] if not re.fullmatch(r"-[neE]+", a))
            elif args[0] == "printf":
                text = args[2] if args[1].startswith("%s") and len(args) > 2 else args[1]
            else:
                continue
            first = text.replace("\\n", "\n").split("\n")[0].strip()
            if first:
                return first
    return None


class Transcript:
    """A Claude Code session, read incrementally from its .jsonl file."""

    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.session = os.path.basename(path)[:-6]
        self.cwd = None
        self.prompt = None
        self.start = None
        self.end = None
        self.cost = None
        self.model_usage = None
        self.usage = {}  # message id -> usage
        self.models = {}
        self.tools = []  # (time, tool, description)
        self.last_text = None
        self.claim = None
        self.commits = []
        self.task_prompt = None

    def update(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:
            self.__init__(self.path)
        if size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        end = data.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        for line in data[: end + 1].splitlines():
            try:
                self.record(json.loads(line))
            except (ValueError, TypeError, AttributeError):
                continue

    def record(self, o):
        t = iso_epoch(o.get("timestamp")) if o.get("timestamp") else None
        if t:
            self.start = self.start or t
            self.end = max(self.end or t, t)
        if o.get("cwd") and not self.cwd:
            self.cwd = o["cwd"]
        typ = o.get("type")
        if typ == "cost-state":
            self.cost = o.get("totalCostUSD")
            self.model_usage = o.get("modelUsage")
        elif typ == "queue-operation" and not self.task_prompt and isinstance(o.get("content"), str):
            self.task_prompt = o["content"]
        elif typ == "user" and self.prompt is None:
            c = (o.get("message") or {}).get("content")
            if isinstance(c, list):
                c = " ".join(b.get("text", "") for b in c if isinstance(b, dict))
            if isinstance(c, str) and not o.get("isMeta"):
                m = re.search(r"<command-name>(.*?)</command-name>.*?<command-args>(.*?)</command-args>", c, re.S)
                if m:
                    self.prompt = (m.group(1) + " " + m.group(2)).strip()
                elif "<task-notification>" not in c and "<local-command" not in c and c.strip():
                    self.prompt = short(c, 200)
        elif typ == "assistant":
            msg = o.get("message") or {}
            if msg.get("id") and msg.get("usage"):
                self.usage[msg["id"]] = msg["usage"]
                self.models[msg["id"]] = msg.get("model")
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    self.last_text = b["text"]
                elif b.get("type") == "tool_use":
                    inp = b.get("input") or {}
                    self.tools.append((t, b.get("name"), tool_desc(b.get("name"), inp)))
                    if len(self.tools) > 2000:
                        del self.tools[:500]
                    self.scan_tool(inp)

    def scan_tool(self, inp):
        """A claim written to .tauceti/claim, and the subjects of the commits made."""
        if not isinstance(inp, dict):
            return
        fp = inp.get("file_path")
        if isinstance(fp, str) and fp.endswith(".tauceti/claim") and isinstance(inp.get("content"), str):
            self.claim = inp["content"].strip().splitlines()[0] if inp["content"].strip() else None
        cmd = inp.get("command")
        if isinstance(cmd, str):
            if ".tauceti/claim" in cmd:
                for pat in CLAIM_RES:
                    m = pat.search(cmd)
                    if m and m.group("first").strip():
                        self.claim = m.group("first").strip()
                        break
                else:
                    self.claim = echoed_claim(cmd) or self.claim
            if "git" in cmd and "commit" in cmd:
                for m in COMMIT_RE.finditer(cmd):
                    s = m.group(2) or m.group(3) or m.group(4)
                    if s:
                        self.commits.append(s.strip().splitlines()[0])
                for m in HEREDOC_F_RE.finditer(cmd):
                    self.commits.append(m.group(2).strip().splitlines()[0])

    @property
    def finished(self):
        return self.cost is not None

    def tokens(self):
        t = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        if self.model_usage:
            for v in self.model_usage.values():
                t["input"] += v.get("inputTokens", 0)
                t["output"] += v.get("outputTokens", 0)
                t["cache_read"] += v.get("cacheReadInputTokens", 0)
                t["cache_write"] += v.get("cacheCreationInputTokens", 0)
            return t
        for u in self.usage.values():
            t["input"] += u.get("input_tokens", 0) or 0
            t["output"] += u.get("output_tokens", 0) or 0
            t["cache_read"] += u.get("cache_read_input_tokens", 0) or 0
            t["cache_write"] += u.get("cache_creation_input_tokens", 0) or 0
        return t

    def kind(self):
        p = self.prompt or self.task_prompt or ""
        if p.startswith("/lml:formalize-paper round"):
            return "round"
        if p.startswith("/lml:formalize-paper bump"):
            return "bump"
        return "session"

    def summary(self, price):
        tok = self.tokens()
        cost, est = self.cost, False
        if cost is None and price:
            cost, est = tok["output"] * price, True
        return {
            "session": self.session,
            "start": self.start,
            "end": self.end,
            "cost": cost,
            "estimated": est,
            "finished": self.finished,
            "tokens": tok,
            "prompt": self.prompt or self.task_prompt,
            "cwd": self.cwd,
        }

    def activity(self, n):
        return [{"time": t, "tool": name, "desc": d} for t, name, d in self.tools[-n:]]


# The dashboard's data ---------------------------------------------------------------------------

class Paper:
    def __init__(self, root):
        self.root = root
        self.state = os.path.join(root, ".tauceti")
        self.lock = threading.Lock()
        self.transcripts = {}
        self.cache = {}
        self.gh_data = None
        self.gh_time = 0
        self.gh_busy = False
        self.gh_error = None
        self.repo = None
        text = read(os.path.join(root, "PAPER_ROADMAP.md")) or ""
        m = re.search(r"^Paper: (\S+)", text, re.M)
        self.repo = m.group(1) if m else None
        m = re.search(r'^name = "(.*)"$', read(os.path.join(root, "lakefile.toml")) or "", re.M)
        self.lib = m.group(1) if m else None
        m = re.search(r"^# Paper roadmap: (.*)$", text, re.M)
        self.title = m.group(1).strip() if m else os.path.basename(root)

    # -- helpers with caches

    def cached(self, key, ttl, fn):
        now = time.time()
        hit = self.cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        val = fn()
        self.cache[key] = (now, val)
        return val

    def transcript(self, path):
        t = self.transcripts.get(path)
        if t is None:
            t = self.transcripts[path] = Transcript(path)
        t.update()
        return t

    def projects_dir(self, home=None):
        if home:
            return os.path.join(home, ".claude", "projects")
        base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        return os.path.join(base, "projects")

    def sessions(self):
        """The Claude Code sessions run in the main checkout or a slot."""
        enc = re.sub(r"[^A-Za-z0-9]", "-", self.root)
        out = []
        for d in glob.glob(os.path.join(glob.escape(self.projects_dir()), glob.escape(enc) + "*")):
            for f in glob.glob(os.path.join(glob.escape(d), "*.jsonl")):
                t = self.transcript(f)
                cwd = t.cwd or ""
                if cwd == self.root or cwd.startswith(os.path.join(self.root, ".tauceti", "slots") + os.sep):
                    out.append(t)
        return out

    # -- the pieces

    def loop(self):
        pid = None
        try:
            pid = int((read(os.path.join(self.state, "loop.pid")) or "").strip())
        except ValueError:
            pass
        alive = bool(pid) and pid_alive(pid)
        try:
            agents = int((read(os.path.join(self.state, "agents")) or "1").strip())
        except ValueError:
            agents = 1
        formalized = (read(os.path.join(self.state, "formalized")) or "").strip() or None
        return {"running": alive, "pid": pid if alive else None, "agents": agents, "formalized": formalized}

    def events(self):
        out = []
        for line in (read(os.path.join(self.state, "events.jsonl")) or "").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def commits(self):
        def get():
            fmt = "%H%x1f%ct%x1f%an%x1f%s"
            out = run(["git", "log", "--first-parent", "-n", "1000", "--format=" + fmt, "HEAD"], cwd=self.root) or ""
            res = []
            for line in out.splitlines():
                p = line.split("\x1f")
                if len(p) == 4:
                    res.append({"sha": p[0], "time": int(p[1]), "author": p[2], "subject": p[3], "kind": job_kind(p[3])})
            return res
        head = run(["git", "rev-parse", "HEAD"], cwd=self.root)
        return self.cached(("commits", head), 3600, get)

    def headline(self, text):
        """The sorry count and the statuses of the headline results of a formalization.yaml."""
        m = re.search(r"^\s*sorry_count:\s*(\d+)", text, re.M)
        statuses = {}
        sec = re.search(r"^\s*statements:\s*\n(.*?)(?=^\S|\Z)", text, re.M | re.S)
        if sec:
            for s in re.findall(r'^\s+status:\s*"?([\w-]+)"?', sec.group(1), re.M):
                statuses[s] = statuses.get(s, 0) + 1
        return {"sorry_count": int(m.group(1)) if m else None, "statuses": statuses}

    def progress(self):
        def get():
            out = run(["git", "log", "--first-parent", "-n", "400", "--format=%H %ct", "HEAD", "--", "formalization.yaml"],
                      cwd=self.root) or ""
            shas = [line.split() for line in out.splitlines() if line.strip()]
            if not shas:
                return []
            inp = "".join(f"{s}:formalization.yaml\n" for s, _ in shas)
            try:
                p = subprocess.run(["git", "cat-file", "--batch"], cwd=self.root, input=inp.encode(),
                                   capture_output=True, timeout=60)
                data = p.stdout
            except (OSError, subprocess.TimeoutExpired):
                return []
            res, pos = [], 0
            for sha, t in shas:
                nl = data.find(b"\n", pos)
                if nl < 0:
                    break
                header = data[pos:nl].split()
                if len(header) < 3 or header[1] != b"blob":
                    pos = nl + 1
                    continue
                size = int(header[2])
                text = data[nl + 1: nl + 1 + size].decode("utf-8", errors="replace")
                pos = nl + 1 + size + 1
                h = self.headline(text)
                res.append({"time": int(t), "sha": sha, **h})
            res.reverse()
            return res
        head = run(["git", "rev-parse", "HEAD"], cwd=self.root)
        return self.cached(("progress", head), 3600, get)

    def sorry_now(self):
        def get():
            n = files = 0
            paths = []
            if self.lib:
                paths = glob.glob(os.path.join(self.root, self.lib, "**", "*.lean"), recursive=True)
                paths.append(os.path.join(self.root, self.lib + ".lean"))
            for p in paths:
                text = read(p)
                if text:
                    k = len(re.findall(r"\bsorry\b", text))
                    n += k
                    files += k > 0
            return {"sorries": n, "files": files}
        return self.cached("sorry", 20, get)

    def items(self):
        rows = []
        for line in (read(os.path.join(self.root, "PAPER_ROADMAP.md")) or "").splitlines():
            if not re.match(r"^\|\s*R\d+\s*\|", line):
                continue
            c = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(c) >= 5:
                rows.append({"id": c[0], "item": c[1], "tag": c[2], "link": c[3], "status": c[4],
                             "files": c[5] if len(c) > 5 else ""})
        return rows

    def prs(self):
        """The paper's pull requests to LMLExplore, refreshed in the background every 2 minutes."""
        if self.repo and not self.gh_busy and time.time() - self.gh_time > 120:
            self.gh_busy = True
            threading.Thread(target=self.fetch_prs, daemon=True).start()
        return self.gh_data, self.gh_error

    def fetch_prs(self):
        try:
            fields = "number,title,state,url,createdAt,mergedAt,closedAt,author,body,isDraft,reviewDecision"
            out = run(["gh", "pr", "list", "-R", "LeanMachineLearning/LMLExplore", "--state", "all", "--limit", "200",
                       "--search", f'"Paper: {self.repo}" in:body', "--json", fields], timeout=60)
            if out is None:
                self.gh_error = "gh could not list the pull requests (offline, or not logged in?)"
                return
            res = []
            for p in json.loads(out):
                m = re.search(r"^Item:\s*(R\d+)", (p.get("body") or "").replace("\r", ""), re.M)
                res.append({
                    "number": p["number"], "title": p["title"], "state": p["state"], "url": p["url"],
                    "created": iso_epoch(p.get("createdAt")), "merged": iso_epoch(p.get("mergedAt")),
                    "closed": iso_epoch(p.get("closedAt")), "author": (p.get("author") or {}).get("login"),
                    "draft": p.get("isDraft"), "review": p.get("reviewDecision"), "item": m.group(1) if m else None,
                    "refactor": p["title"].lower().startswith("refactor"),
                })
            res.sort(key=lambda p: p["number"])
            self.gh_data, self.gh_error = res, None
        except (ValueError, KeyError) as e:
            self.gh_error = f"could not read gh's answer: {e}"
        finally:
            self.gh_time = time.time()
            self.gh_busy = False

    def slots(self, nslots):
        def get():
            res = []
            d = os.path.join(self.state, "slots")
            ks = sorted({int(k) for k in os.listdir(d) if k.isdigit()} if os.path.isdir(d) else set())
            for k in sorted(set(ks) | set(range(1, nslots + 1 if nslots > 1 else 1))):
                sd = os.path.join(d, str(k))
                exists = os.path.exists(os.path.join(sd, ".git"))
                claim = (read(os.path.join(sd, ".tauceti", "claim")) or "").strip() if exists else ""
                changes = bool((run(["git", "status", "--porcelain"], cwd=sd, timeout=20) or "").strip()) if exists else False
                ahead = run(["git", "rev-list", "--count", f"HEAD..round/{k}"], cwd=self.root, timeout=20) if exists else None
                res.append({"slot": k, "exists": exists, "claim": claim or None, "changes": changes,
                            "unlanded": int(ahead.strip()) if ahead and ahead.strip().isdigit() else 0})
            return res
        return self.cached(("slots", nslots), 15, get)

    def workers(self, price):
        res = []
        wdir = os.path.join(self.state, "workers")
        for f in sorted(glob.glob(os.path.join(glob.escape(wdir), "*.json"))):
            try:
                st = json.loads(read(f) or "{}")
            except ValueError:
                continue
            wid = st.get("id") or os.path.basename(f)[:-5]
            runs, home = [], None
            for log in sorted(glob.glob(os.path.join(glob.escape(wdir), "logs", glob.escape(wid), "work-*.log"))):
                cur = None
                for line in (read(log) or "").splitlines():
                    m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) tauceti: (.*)$", line)
                    if not m:
                        continue
                    t, msg = local_epoch(m.group(1), "%Y-%m-%d %H:%M:%S"), m.group(2)
                    h = re.match(r"isolated HOME=(\S+)", msg)
                    if h:
                        home = h.group(1)
                    if msg.startswith("→ "):
                        cur = {"start": t, "end": None, "job": short(re.sub(r"\s+\[.*\]$", "", msg[2:]), 120),
                               "outcome": "running", "agent_log": None, "notes": []}
                        runs.append(cur)
                    elif cur is None:
                        continue
                    elif msg.startswith("agent-claude: output → "):
                        cur["agent_log"] = msg[len("agent-claude: output → "):].split()[0]
                    elif msg.startswith("resources:"):
                        cur["end"] = t
                        cur["outcome"] = "done"
                    elif "nothing landed" in msg or "no progress" in msg:
                        cur["outcome"] = "nothing"
                        cur["notes"].append(short(msg, 200))
                    elif msg.startswith("loop terminated") and cur["end"] is None:
                        cur["end"] = t
                        cur["outcome"] = "stopped"
            for r in runs:
                r["session"] = None
                r["cost"] = None
                r["estimated"] = False
                r["tokens"] = None
                if r["agent_log"]:
                    first = read(r["agent_log"], 400) or ""
                    m = re.match(r"\[session\] \w+ ([0-9a-f-]{36})", first)
                    if m:
                        r["session"] = m.group(1)
                        tr = None
                        if home:
                            hits = glob.glob(os.path.join(glob.escape(self.projects_dir(home)), "*", m.group(1) + ".jsonl"))
                            tr = self.transcript(hits[0]) if hits else None
                        if tr:
                            s = tr.summary(price)
                            r["cost"], r["estimated"], r["tokens"] = s["cost"], s["estimated"], s["tokens"]
                            if r["end"] is None and r["outcome"] == "running":
                                r["activity"] = tr.activity(8)
                if r["end"] is not None and not r["agent_log"] and r["outcome"] == "done":
                    r["outcome"] = "nothing"
                    r["notes"].append("no agent started")
                if r["end"] is None and not st.get("alive"):
                    r["outcome"] = "stopped" if r["outcome"] == "running" else r["outcome"]
                    r["end"] = st.get("stopped_at") or r["start"]
            res.append({
                "id": wid, "state": st.get("state"), "alive": st.get("alive"), "detail": st.get("detail"),
                "wait_reason": st.get("wait_reason"), "wait_detail": st.get("wait_detail"),
                "failure_reason": st.get("failure_reason"),
                "enabled": (st.get("applied_spec") or {}).get("enabled"),
                "runs": runs,
            })
        return res

    # -- rounds

    def rounds(self, loop, events, commits, price):
        sessions = self.sessions()
        by_id = {t.session: t for t in sessions}
        ev_start, ev_end = {}, {}
        for e in events:
            if e.get("event") in ("round", "bump") and e.get("log"):
                ev_start[e["log"]] = e
            elif e.get("event") == "end" and e.get("log"):
                ev_end[e["log"]] = e
        logs = []
        for f in glob.glob(os.path.join(glob.escape(self.state), "round-*.log")):
            m = re.match(r"round-(\d{8}-\d{6})(?:-(\d+))?\.log$", os.path.basename(f))
            if m:
                logs.append((local_epoch(m.group(1), "%Y%m%d-%H%M%S"), int(m.group(2)) if m.group(2) else None, f))
        for f in glob.glob(os.path.join(glob.escape(self.state), "bump*.log")):
            e = ev_start.get(os.path.basename(f))
            logs.append((e["time"] if e else os.path.getmtime(f), "bump", f))
        logs.sort(key=lambda x: (x[0] or 0))
        latest = {}
        for t, slot, f in logs:
            latest[slot] = f
        used = set()
        by_sha = {c["sha"]: c for c in commits}
        by_subject = {}
        for c in commits:
            by_subject.setdefault(c["subject"], c)
        res = []
        for t, slot, f in logs:
            name = os.path.basename(f)
            es, ee = ev_start.get(name), ev_end.get(name)
            tr = by_id.get(es.get("session")) if es and es.get("session") else None
            if tr is None and not es:
                # A run of formalize.sh without events: the session of this slot started just after the log.
                cwd = self.root if slot in (None, "bump") else os.path.join(self.root, ".tauceti", "slots", str(slot))
                want = "bump" if slot == "bump" else "round"
                best = None
                for s in sessions:
                    if s.session in used or s.cwd != cwd or s.kind() != want or s.start is None:
                        continue
                    d = s.start - t
                    if -15 <= d <= 900 and (best is None or d < best[0]):
                        best = (d, s)
                tr = best[1] if best else None
            if tr:
                used.add(tr.session)
            text = read(f) or ""
            body = "\n".join(l for l in text.splitlines()
                             if not l.startswith(("Warning: this sign-in", "Ignoring ")) and l.strip())
            info = tr.summary(price) if tr else None
            is_latest = latest.get(slot) == f
            if ee:
                running = False
            elif es:
                running = loop["running"] and is_latest
            else:
                running = loop["running"] and is_latest and (
                    (tr is not None and not tr.finished) or (tr is None and time.time() - os.path.getmtime(f) < 300))
            end = ee.get("time") if ee else (info["end"] if info and info["end"] else os.path.getmtime(f))
            blocked = re.findall(r"^Blocked:\s*(.*)$", text, re.M)
            setup = re.findall(r"^Setup problem:\s*(.*)$", text, re.M)
            # The commit of the round.
            commit = None
            if ee and ee.get("commit"):
                commit = by_sha.get(ee["commit"])
            if commit is None and tr:
                for subj in reversed(tr.commits):
                    c = by_subject.get(subj)
                    if c is None:
                        c = next((c for c in commits if c["subject"].startswith(subj[:60]) and len(subj) > 20), None)
                    if c and c["time"] >= t - 60:
                        commit = c
                        break
            # What happened.
            if running:
                outcome = "running"
            elif setup or "has not been trusted" in text:
                outcome = "setup"
            elif ee and ee.get("outcome"):
                outcome = ee["outcome"]
            elif re.search(r"^[\s>*_`-]*(Nothing to do|No free area)", body, re.M):
                outcome = "nothing"
            elif commit:
                outcome = "landed"
            elif not body or body.strip() == "Execution error" or (tr and not tr.finished):
                outcome = "failed"
            else:
                outcome = "idle"
            if slot == "bump" and outcome in ("idle", "landed"):
                outcome = "done" if outcome == "idle" else outcome
            claim = (ee.get("job") if ee else None) or (tr.claim if tr else None)
            if slot == "bump":
                job = "Bump"
            elif claim:
                job = claim
            elif commit:
                job = commit["subject"]
            elif re.search(r"No free area", body):
                job = "No free area"
            elif re.search(r"Nothing to do", body):
                job = "Nothing to do"
            else:
                job = None
            res.append({
                "id": name, "slot": slot, "start": t, "end": None if running else end, "running": running,
                "outcome": outcome, "exit": ee.get("exit") if ee else None, "job": job,
                "kind": "Bump" if slot == "bump" else (job_kind(job) or ("None" if outcome == "nothing" else None)),
                "summary": short(body, 600), "blocked": blocked, "setup": setup,
                "commit": {"sha": commit["sha"], "subject": commit["subject"]} if commit else None,
                "session": info["session"] if info else None, "cost": info["cost"] if info else None,
                "estimated": info["estimated"] if info else False, "tokens": info["tokens"] if info else None,
                "activity": tr.activity(8) if (tr and running) else None,
                "last_text": short(tr.last_text, 400) if (tr and running and tr.last_text) else None,
            })
        # The other sessions of the folder: yours (phase 1, decide, …), and rounds run by hand.
        others = []
        for s in sessions:
            if s.session in used or s.start is None:
                continue
            info = s.summary(price)
            k = s.kind()
            others.append({
                "id": s.session, "kind": "Manual round" if k == "round" else ("Bump" if k == "bump" else "Your session"),
                "start": s.start, "end": s.end, "running": not s.finished and time.time() - (s.end or 0) < 600,
                "prompt": short(s.prompt or s.task_prompt or "", 200), "cost": info["cost"],
                "estimated": info["estimated"], "tokens": info["tokens"], "cwd": s.cwd,
            })
        others.sort(key=lambda x: x["start"])
        return res, others

    def price(self):
        """The paper's average cost per output token, from its finished sessions."""
        cost = out = 0
        for t in self.transcripts.values():
            if t.finished and t.cost:
                o = t.tokens()["output"]
                if o > 1000:
                    cost += t.cost
                    out += o
        return cost / out if out else 6e-5

    def round_detail(self, rid, price):
        """Everything about one round: its log, and the tool calls of its session."""
        loop = self.loop()
        events = self.events()
        rounds, others = self.rounds(loop, events, self.commits(), price)
        r = next((x for x in rounds if x["id"] == rid), None) or next((x for x in others if x["id"] == rid), None)
        if r is None:
            return None
        r = dict(r)
        if rid.endswith(".log"):
            r["log"] = read(os.path.join(self.state, os.path.basename(rid)))
        tr = next((t for t in self.transcripts.values() if t.session == r.get("session", rid)), None)
        if tr:
            r["tools"] = tr.activity(2000)
            r["last_text"] = tr.last_text
            r["claim"] = tr.claim
            r["prompt"] = tr.prompt or tr.task_prompt
            r["models"] = sorted({m for m in tr.models.values() if m})
            r["transcript"] = tr.path
        return r

    def snapshot(self):
        with self.lock:
            now = time.time()
            loop = self.loop()
            events = self.events()
            commits = self.commits()
            price = self.price()
            rounds, others = self.rounds(loop, events, commits, price)
            workers = self.workers(price)
            prs, gh_error = self.prs()
            try:
                yaml_now = self.headline(read(os.path.join(self.root, "formalization.yaml")) or "")
            except re.error:
                yaml_now = {}
            last_run = next((e for e in reversed(events) if e.get("event") == "run"), None)
            waits = [e for e in events if e.get("event") == "wait" and float(e.get("until") or 0) > now
                     and loop["running"] and last_run and e["time"] >= last_run["time"]]
            last_stop = next((e for e in reversed(events) if e.get("event") in ("stuck", "milestone", "done", "stop", "interrupted")), None)
            console = tail(os.path.join(self.state, "formalize.log"), 20000)
            return {
                "now": now, "root": self.root, "repo": self.repo, "lib": self.lib, "title": self.title,
                "loop": loop, "last_run": last_run, "last_stop": last_stop,
                "waiting": waits[-1] if waits else None,
                "slots": self.slots(loop["agents"]),
                "rounds": rounds, "others": others, "workers": workers,
                "commits": commits[:400], "progress": self.progress(), "headline": yaml_now,
                "sorry": self.sorry_now(), "items": self.items(),
                "prs": prs, "gh_error": gh_error, "price_per_output_token": price,
                "events": events[-300:], "console": console,
                "has_events": bool(events),
            }


# The server -------------------------------------------------------------------------------------

def serve(paper, host, port, open_browser):
    page = os.path.join(HERE, "dashboard.html")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, body, ctype):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            try:
                if u.path == "/":
                    html = read(page)
                    if html is None:
                        return self.send(500, "scripts/dashboard.html is missing", "text/plain")
                    return self.send(200, html, "text/html; charset=utf-8")
                if u.path == "/api/state":
                    return self.send(200, json.dumps(paper.snapshot()), "application/json")
                if u.path == "/api/round":
                    with paper.lock:
                        d = paper.round_detail(q.get("id", [""])[0], paper.price())
                    if d is None:
                        return self.send(404, "{}", "application/json")
                    return self.send(200, json.dumps(d), "application/json")
                return self.send(404, "not found", "text/plain")
            except (BrokenPipeError, ConnectionResetError):
                pass

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = None
    for p in range(port, port + 20) if port else [0]:
        try:
            srv = Server((host, p), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit(f"no free port from {port} to {port + 19}")
    url = f"http://{'localhost' if host in ('127.0.0.1', '::1') else host}:{srv.server_address[1]}/"
    print(f"The dashboard of {paper.root}: {url}  (Ctrl-C stops it; formalize.sh goes on)", flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print()


def main():
    ap = argparse.ArgumentParser(description="The dashboard of scripts/formalize.sh.")
    ap.add_argument("--root", help="the paper's main checkout (default: the repository of the current folder)")
    ap.add_argument("--port", type=int, default=8765, help="the first port to try (default 8765)")
    ap.add_argument("--host", default="127.0.0.1", help="the address to listen on (default 127.0.0.1)")
    ap.add_argument("--no-open", action="store_true", help="do not open a browser")
    args = ap.parse_args()
    root = args.root or (run(["git", "rev-parse", "--show-toplevel"]) or "").strip()
    if not root:
        sys.exit("not in a git repository: run it in the paper's folder, or pass --root")
    root = os.path.realpath(root)
    # In a slot, the paper is the main checkout.
    m = re.match(r"^(.*)/\.tauceti/slots/\d+$", root)
    if m:
        root = m.group(1)
    serve(Paper(root), args.host, args.port, not args.no_open)


if __name__ == "__main__":
    main()
