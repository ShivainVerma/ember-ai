#!/usr/bin/env python3
"""Ember AI rules engine.

Claude does the thinking: research, writing, reading replies. This file does
everything that must never depend on judgement: scoring, the do-not-contact
list, the approval gate, send limits and the record of what happened.

Each client lives in <home>/<client>/ with config.json, brief.md and ember.db.
Standard library only. Every command prints JSON.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request

SEQUENCE_DAYS = [1, 4, 8, 14]
MAX_AUTO_ANSWERS = 2
HARD_DAILY_LIMIT = 50
FIELDS = {
    "first": ["first name", "firstname", "first"],
    "last": ["last name", "lastname", "last"],
    "full": ["full name", "fullname", "name", "person name"],
    "email": ["work email", "email", "email address", "work_email"],
    "title": ["job title", "title", "position", "role"],
    "company": ["company", "company name", "company table data", "organization", "account name",
                "company name for emails"],
    "industry": ["industry", "company industry", "sector"],
    "size": ["employee count", "employees", "# employees", "company size", "size", "headcount"],
    "country": ["country", "company country", "location country", "person country", "location"],
    "website": ["website", "domain", "company domain", "company website"],
    "linkedin": ["linkedin", "linkedin url", "linkedin profile", "person linkedin", "person linkedin url"],
}
REPLY_CATEGORIES = ["interested", "not_now", "wrong_person", "not_interested",
                    "unsubscribe", "out_of_office", "bounced", "unclear"]
# Automatic messages. They are not counted as replies from a person.
NOT_A_PERSON = ("out_of_office", "bounced")
BOUNCE_RE = (r"mailer-daemon|delivery status notification|address not found|undeliverable|delivery (has )?failed|"
             r"could not be delivered|couldn.?t be delivered|recipient address rejected|user unknown|mailbox not found")
GENERIC_NOUNS = ["your company", "your organisation", "your organization", "your business",
                 "the university", "the company", "a company"]
OPT_OUT_RE = (r"unsubscribe|remove me|take me off|stop (emailing|contacting|sending)|"
              r"don.?t (email|contact|message)|do not (email|contact|message)")
EMAIL_RE = r"[^@\s,;<>()\"']+@[^@\s,;<>()\"']+\.[a-z]{2,}"
SIGN_OFF_RE = (r"(best regards|kind regards|warm regards|best wishes|best|regards|many thanks|thanks|thank you|"
               r"cheers|sincerely)[,!.]?$")
DNS_API = "https://dns.google/resolve"  # Google Public DNS, JSON API, free, no key
RECHECK_DAYS = 30
ICP_KEYS = ["buyer_titles", "manager_words", "never", "best_size", "ok_size", "industries", "countries"]
SCHEMA = """
CREATE TABLE IF NOT EXISTS leads(
 id INTEGER PRIMARY KEY, first TEXT, last TEXT, email TEXT, title TEXT, company TEXT,
 industry TEXT, size TEXT, country TEXT, website TEXT, linkedin TEXT,
 score INTEGER, why TEXT, stage TEXT NOT NULL DEFAULT 'new', fact TEXT, fact_url TEXT,
 attempts INTEGER NOT NULL DEFAULT 0, thread_id TEXT, remind_on TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS emails(
 id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL, step INTEGER NOT NULL, subject TEXT, body TEXT,
 status TEXT NOT NULL, batch TEXT, due TEXT, sent_on TEXT, sent_to TEXT, message_id TEXT,
 UNIQUE(lead_id, step));
CREATE TABLE IF NOT EXISTS replies(
 id INTEGER PRIMARY KEY, lead_id INTEGER, received TEXT, category TEXT, snippet TEXT,
 message_id TEXT UNIQUE, answer TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS suppress(value TEXT PRIMARY KEY, reason TEXT, added TEXT);
CREATE TABLE IF NOT EXISTS domains(domain TEXT PRIMARY KEY, mail TEXT, detail TEXT, checked TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, day TEXT, lead_id INTEGER, action TEXT, detail TEXT);
"""


class EmberError(Exception):
    pass


# Text rules ---------------------------------------------------------------

def has_word(text, word):
    pattern = r"(^|[^a-z0-9])" + r"\s+".join(map(re.escape, word.lower().split())) + r"($|[^a-z0-9])"
    return re.search(pattern, (text or "").lower()) is not None


def any_word(text, words):
    return any(has_word(text, w) for w in words)


def size_number(value):
    m = re.search(r"(\d+(?:\.\d+)?)\s*(k)?", str(value or "").lower().replace(",", ""))
    if not m:
        return None
    return float(m.group(1)) * (1000 if m.group(2) else 1)


def short_company(name):
    return re.sub(r"[,.]?\s+(private limited|pvt\.? ltd\.?|pvt\.?|private|limited|ltd\.?|llc|llp|inc\.?|corp\.?)$",
                  "", (name or "").strip(), flags=re.I).strip()


def score_lead(lead, icp):
    why, title, size, industry, country = [], 0, 0, 0, 0
    n = size_number(lead.get("size"))
    job = lead.get("title")
    if not job:
        why.append("no job title")
    elif any_word(job, icp["never"]):
        why.append("not a buyer title")
    elif any_word(job, icp["buyer_titles"]):
        title = 25
    elif any_word(job, icp["manager_words"]):
        title = 10
        why.append("manager level")
    else:
        why.append("not a buyer title")
    if n is None:
        why.append("size unknown")
    elif icp["best_size"][0] <= n <= icp["best_size"][1]:
        size = 15
    elif icp["ok_size"][0] <= n <= icp["ok_size"][1]:
        size = 8
        why.append("larger than ideal")
    else:
        why.append("company size outside target")
    if not lead.get("industry"):
        why.append("industry unknown")
    elif any_word(lead["industry"], icp["industries"]):
        industry = 5
    else:
        why.append("industry outside target")
    if not lead.get("country"):
        why.append("country unknown")
    elif any_word(lead["country"], icp["countries"]):
        country = 5
    else:
        why.append("country outside target")
    return title + size + industry + country, why


def syllables(word):
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 0
    if len(w) < 4:
        return 1
    w = re.sub(r"^y", "", re.sub(r"(?:[^laeiouy]es|ed|[^laeiouy]e)$", "", w))
    return len(re.findall(r"[aeiouy]{1,2}", w)) or 1


def core_of(body):
    kept = []
    for i, line in enumerate(body.split("\n")):
        text = line.strip()
        if re.match(SIGN_OFF_RE, text, re.I):
            break
        if i < 2 and re.match(r"(hi|hello|hey|dear)\b", text, re.I):
            greeting = re.match(r"(hi|hello|hey|dear)\b[^,:\n]{0,40}[,:]", text, re.I)
            if greeting:
                line = text[greeting.end():]
            elif len(text.split()) <= 4:
                continue
        kept.append(line)
    return "\n".join(kept).strip()


def sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", re.sub(r"\n+", " ", text)) if re.search(r"[a-z]", s, re.I)]


def reading_grade(text):
    sents, words = sentences(text), re.findall(r"[A-Za-z']+", text)
    if not sents or not words:
        return 0.0
    return max(0.0, .39 * len(words) / len(sents) + 11.8 * sum(map(syllables, words)) / len(words) - 15.59)


def check_email(subject, body, lead, follow_up=False):
    """Returns (name, level, tip) rows. 'bad' blocks the email, 'warn' does not."""
    core, rows = core_of(body), []

    def add(level, name, tip=""):
        rows.append({"check": name, "level": level, "tip": tip})

    words = len(core.split())
    add("ok" if 25 <= words <= 75 else "bad", "Length: %d words" % words, "Keep it 25 to 75 words.")
    grade = reading_grade(core)
    add("ok" if grade <= 5.5 else "warn" if grade <= 8 else "bad", "Reading grade %.1f" % grade,
        "Aim for grade 3 to 5.")
    long_paras = [p for p in re.split(r"\n\s*\n", core) if p.strip() and len(sentences(p)) > 2]
    add("warn" if long_paras else "ok", "Short paragraphs", "1 to 2 sentences each.")
    plain_subject = re.sub(r"^(re|fwd?):\s*", "", subject, flags=re.I)
    n = len(plain_subject.split())
    add("ok" if 1 <= n <= 3 and not re.search(r"[?!\d]", plain_subject) else "bad",
        "Subject: %d words" % n, "1 to 3 boring words, no numbers or questions.")
    named = bool(lead.get("first")) and has_word(plain_subject, lead["first"])
    add("bad" if named else "ok", "No name in subject", "Leave their first name out of the subject.")
    q = core.count("?")
    add("ok" if q == 1 else "bad", "%d questions" % q, "Ask exactly one easy question.")
    meeting = r"\b(book|schedule|set up|hop on|jump on|grab)\s+(a|an|some)?\s*(quick\s+|short\s+|\d+\s*min\w*\s+)?(call|meeting|demo|chat|time)\b|\bcalendar\b|\bavailable (on|this|next)\b"
    meeting += (r"|\b(open to|up for|free for|time for|worth)\s+(a|an)\s+(quick\s+|short\s+|brief\s+)?(call|chat|meeting|demo)\b"
                r"|\b\d+[- ]?min\w*\s+(call|chat|meeting|demo)\b"
                r"|\b(can|could|shall) we (talk|speak|meet|connect)\b|\blet'?s (talk|meet|connect|chat)\b")
    add("bad" if re.search(meeting, core, re.I) else "ok", "No meeting ask", "Ask for a reply, not a meeting.")
    links = r"https?:|www\.|\b[a-z0-9-]+\.(com|io|co|ai|org|net|in)\b|<img"
    link_text = core
    for name in {lead.get("company") or "", short_company(lead.get("company"))}:
        if name:
            link_text = re.sub(re.escape(name), " ", link_text, flags=re.I)
    add("bad" if re.search(links, link_text, re.I) else "ok", "No links or images", "They hurt delivery.")
    add("ok" if re.search(r"\b(might|could|maybe|perhaps|seems?|probably|curious|wondering)\b", core, re.I) else "warn",
        "Hedge words", "Soft words invite a reply.")
    add("warn" if re.search(r"hope (this|you)|finds you well|touch base|circle back|just wanted", core, re.I) else "ok",
        "No cliches", "Cut stock phrases.")
    add("bad" if "{{" in subject + body else "ok", "No unfilled fields", "Every merge field must be filled in.")
    add("bad" if "\u2014" in subject + body else "ok", "No em dashes", "Use a comma or a full stop.")
    add("bad" if any(has_word(core, g) for g in GENERIC_NOUNS) else "ok", "No generic nouns",
        "Use the prospect's own company name.")
    company = short_company(lead.get("company"))
    add("ok" if not company or company.lower() in body.lower() else "bad", "Names their company",
        "Write %s in the email." % company)
    first = lead.get("first") or ""
    if not follow_up or first:
        add("ok" if not first or re.search(r"\b" + re.escape(first) + r"\b", body) else "bad", "Uses first name",
            "Greet %s by name." % first)
    return rows


def suggest_reply_category(text):
    s = (text or "").lower()
    if re.search(BOUNCE_RE, s):
        return "bounced"
    if re.search(OPT_OUT_RE, s):
        return "unsubscribe"
    if re.search(r"out of (the )?office|on leave|on vacation|on holiday|away until|automatic reply|auto.?reply", s):
        return "out_of_office"
    if re.search(r"wrong person|not the right person|not my (area|department|team)|doesn.?t handle|speak to|talk to|handles this|"
                 r"no longer (with|works|at)|left the (company|team|firm)", s):
        return "wrong_person"
    if re.search(r"not (really |that |very )?interest(ed|ing)|no thanks|no thank you|not for us|don.?t need|not looking", s):
        return "not_interested"
    if re.search(r"not now|not right now|later|next (quarter|year|month)|no budget|maybe in", s):
        return "not_now"
    if re.search(r"interest(ed|ing)|tell me more|sounds good|sounds great|send (it|me|over)|\byes\b|\bsure\b|how much|pricing|more info|"
                 r"\b(does|can|will|would) (it|this|that)\b|how does (it|this|that)", s):
        return "interested"
    return "unclear"


# Dates --------------------------------------------------------------------

def lookup_mail_servers(domain):
    """Ask Google's public DNS API if a domain can receive email.

    Sends GET https://dns.google/resolve?name=<domain>&type=MX and reads the JSON answer.
    Returns ("yes" | "no" | "unknown", reason). "unknown" means the API could not be reached
    or gave an odd answer: the lead is then left alone, never blocked on a guess.
    """
    url = DNS_API + "?" + urllib.parse.urlencode({"name": domain, "type": "MX"})
    req = urllib.request.Request(url, headers={"Accept": "application/dns-json", "User-Agent": "ember-ai"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return "unknown", "DNS API not reachable (%s)" % type(e).__name__
    status = data.get("Status")
    if status == 3:
        return "no", "domain does not exist"
    if status != 0:
        return "unknown", "DNS API answered with status %s" % status
    servers = [a.get("data", "").split() for a in data.get("Answer", []) if a.get("type") == 15]
    real = [s[-1].rstrip(".") for s in servers if s and s[-1] != "."]
    if real:
        return "yes", "mail server " + real[0]
    if servers:
        return "no", "domain says it accepts no email"
    return "no", "no mail server listed"


# The check-mail command calls this. Tests swap it for a fake so they never touch the network.
MAIL_LOOKUP = lookup_mail_servers


def working_day(day):
    while day.weekday() >= 5:
        day += dt.timedelta(days=1)
    return day


def pretty(day):
    return day.strftime("%a ") + str(day.day) + day.strftime(" %b %Y")


# Storage ------------------------------------------------------------------

class Client:
    def __init__(self, home, name):
        self.dir = os.path.join(home, name)
        path = os.path.join(self.dir, "config.json")
        if not os.path.exists(path):
            raise EmberError("No client '%s'. Run init first." % name)
        with open(path) as f:
            self.cfg = json.load(f)
        self.db = sqlite3.connect(os.path.join(self.dir, "ember.db"))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if "answer" not in [r[1] for r in self.db.execute("PRAGMA table_info(replies)")]:
            self.db.execute("ALTER TABLE replies ADD COLUMN answer TEXT NOT NULL DEFAULT ''")

    @property
    def live(self):
        return self.cfg["mode"] == "live"

    def today(self):
        fake = os.environ.get("EMBER_TODAY")
        if fake and not self.live:
            return dt.date.fromisoformat(fake)
        return dt.date.today()

    def save_cfg(self):
        with open(os.path.join(self.dir, "config.json"), "w") as f:
            json.dump(self.cfg, f, indent=2)

    def log(self, lead_id, action, detail=""):
        self.db.execute("INSERT INTO events(day,lead_id,action,detail) VALUES(?,?,?,?)",
                        (self.today().isoformat(), lead_id, action, detail))

    def lead(self, lead_id):
        row = self.db.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
        if not row:
            raise EmberError("No lead %s." % lead_id)
        return row

    def suppressed(self, email):
        email = (email or "").lower()
        domain = email.split("@")[-1]
        return self.db.execute("SELECT 1 FROM suppress WHERE value IN (?,?)", (email, domain)).fetchone() is not None

    def pause(self, reason):
        self.cfg["paused"] = reason
        self.save_cfg()


def cmd_init(args):
    path = os.path.join(args.home, args.client)
    os.makedirs(path, exist_ok=True)
    cfg_path = os.path.join(path, "config.json")
    if os.path.exists(cfg_path):
        raise EmberError("Client already exists.")
    with open(args.config) as f:
        cfg = json.load(f)
    cfg.setdefault("mode", "test")
    cfg.setdefault("daily_limit", 50)
    cfg.setdefault("min_score", 35)
    cfg.setdefault("paused", "")
    for key in ("sender", "icp"):
        if key not in cfg:
            raise EmberError("Config needs '%s'." % key)
    if not 1 <= int(cfg["daily_limit"]) <= HARD_DAILY_LIMIT:
        raise EmberError("daily_limit must be 1 to %d." % HARD_DAILY_LIMIT)
    missing = [k for k in ICP_KEYS if k not in cfg["icp"]]
    if missing:
        raise EmberError("The icp needs: " + ", ".join(missing))
    if cfg["mode"] != "test":
        raise EmberError("New clients always start in test mode.")
    if not cfg.get("test_inbox"):
        raise EmberError("Test mode needs test_inbox.")
    with open(cfg_path, "w") as f:
        json.dump(cfg, f, indent=2)
    Client(args.home, args.client)
    return {"created": path, "mode": "test"}


def cmd_import(c, args):
    with open(args.file, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    if len(rows) < 2:
        raise EmberError("That file has no lead rows.")
    low = [h.strip().lower() for h in rows[0]]
    at = {}
    for field, names in FIELDS.items():
        at[field] = next((low.index(n) for n in names if n in low), -1)
    if at["company"] < 0 or at["title"] < 0:
        raise EmberError("Could not find company and job title columns in: " + ", ".join(rows[0]))
    added = duplicate = blocked = bad_email = 0
    for r in rows[1:]:
        def get(k):
            return r[at[k]].strip() if 0 <= at[k] < len(r) else ""
        first, last, full = get("first"), get("last"), get("full")
        if full and not first:
            if "," in full:
                full = " ".join(reversed(full.split(","))).strip()
            first, _, last = full.partition(" ")
        email = get("email").lower()
        if email and not re.fullmatch(EMAIL_RE, email):
            email = ""
            bad_email += 1
        if not (first or email):
            continue
        if email and c.suppressed(email):
            blocked += 1
            continue
        same = c.db.execute("SELECT 1 FROM leads WHERE (email<>'' AND lower(email)=?) OR "
                            "(?<>'' AND lower(first)=? AND lower(last)=? AND lower(company)=?)",
                            (email, first, first.lower(), last.lower(), get("company").lower())).fetchone()
        if same:
            duplicate += 1
            continue
        c.db.execute("INSERT INTO leads(first,last,email,title,company,industry,size,country,website,linkedin,created) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (first, last, email, get("title"), get("company"), get("industry"), get("size"),
                      get("country"), get("website"), get("linkedin"), c.today().isoformat()))
        added += 1
    c.db.commit()
    return {"rows": len(rows) - 1, "added": added, "duplicates": duplicate, "blocked": blocked,
            "bad_emails": bad_email}


def cmd_score(c, args):
    done = fit = 0
    for row in c.db.execute("SELECT * FROM leads WHERE stage='new'").fetchall():
        score, why = score_lead(dict(row), c.cfg["icp"])
        if not row["email"]:
            why.append("no email")
        stage = "fit" if score >= c.cfg["min_score"] and row["email"] else "below_line"
        c.db.execute("UPDATE leads SET score=?, why=?, stage=? WHERE id=?", (score, "; ".join(why), stage, row["id"]))
        done += 1
        fit += stage == "fit"
    c.db.commit()
    return {"scored": done, "fit": fit}


def cmd_check_mail(c, args):
    """Before anyone writes to a lead, check through the DNS API that their email domain takes email."""
    today = c.today()
    fresh = (today - dt.timedelta(days=RECHECK_DAYS)).isoformat()
    rows = c.db.execute("SELECT id, email FROM leads WHERE stage='fit' AND email<>''").fetchall()
    asked, held, unknown, ok = 0, [], 0, 0
    for row in rows:
        domain = row["email"].split("@")[-1].lower()
        known = c.db.execute("SELECT mail, detail FROM domains WHERE domain=? AND checked>=? AND mail<>'unknown'",
                             (domain, fresh)).fetchone()
        if known:
            mail, detail = known["mail"], known["detail"]
        else:
            mail, detail = MAIL_LOOKUP(domain)
            asked += 1
            c.db.execute("INSERT OR REPLACE INTO domains(domain,mail,detail,checked) VALUES(?,?,?,?)",
                         (domain, mail, detail, today.isoformat()))
        if mail == "no":
            c.db.execute("UPDATE leads SET stage='no_mail', why=trim(coalesce(why,'') || '; ' || ?, '; ') WHERE id=?",
                         ("email domain: " + detail, row["id"]))
            c.log(row["id"], "mail_check", domain + ": " + detail)
            held.append({"lead": row["id"], "domain": domain, "reason": detail})
        elif mail == "unknown":
            unknown += 1
        else:
            ok += 1
    c.db.commit()
    return {"checked": len(rows), "api_calls": asked, "can_receive": ok, "held_no_mail": held,
            "could_not_check": unknown}


def cmd_todo(c, args):
    rows = c.db.execute("SELECT * FROM leads WHERE stage IN ('fit','researched') ORDER BY score DESC, id LIMIT ?",
                        (args.limit,)).fetchall()
    return {"leads": [{k: r[k] for k in r.keys() if k not in ("created", "remind_on", "thread_id")} for r in rows],
            "sequence_days": SEQUENCE_DAYS}


def cmd_research(c, args):
    c.lead(args.lead)
    c.db.execute("UPDATE leads SET fact=?, fact_url=?, stage='researched' WHERE id=? AND stage IN ('fit','researched')",
                 (args.fact, args.url, args.lead))
    c.db.commit()
    return {"lead": args.lead, "stage": c.lead(args.lead)["stage"]}


def cmd_write(c, args):
    lead = c.lead(args.lead)
    if lead["stage"] not in ("fit", "researched"):
        raise EmberError("Lead %s is at stage %s, so it cannot be rewritten." % (args.lead, lead["stage"]))
    with open(args.file) as f:
        emails = json.load(f)
    if sorted(e["step"] for e in emails) != list(range(1, len(SEQUENCE_DAYS) + 1)):
        raise EmberError("Send exactly %d emails, steps 1 to %d." % (len(SEQUENCE_DAYS), len(SEQUENCE_DAYS)))
    failed, warnings = [], []
    for e in emails:
        for row in check_email(e["subject"], e["body"], dict(lead), e["step"] > 1):
            if row["level"] == "bad":
                failed.append({"step": e["step"], **row})
            elif row["level"] == "warn":
                warnings.append({"step": e["step"], **row})
    if len({re.sub(r"\s+", " ", e["body"]).strip().lower() for e in emails}) < len(emails):
        failed.append({"step": 0, "check": "Four different emails", "level": "bad",
                       "tip": "Each follow-up needs its own wording and a new angle."})
    first_subject = next(e["subject"] for e in emails if e["step"] == 1).strip()
    for e in emails:
        if e["step"] > 1 and e["subject"].strip().lower() != ("re: " + first_subject).lower():
            failed.append({"step": e["step"], "check": "Follow-up subject", "level": "bad",
                           "tip": 'Use "Re: %s".' % first_subject})
    if failed:
        attempts = lead["attempts"] + 1
        stage = "needs_human" if attempts >= 3 else lead["stage"]
        c.db.execute("UPDATE leads SET attempts=?, stage=? WHERE id=?", (attempts, stage, args.lead))
        c.log(args.lead, "write_failed", json.dumps(failed))
        c.db.commit()
        return {"passed": False, "failed": failed, "attempts": attempts, "stage": stage}
    c.db.execute("DELETE FROM emails WHERE lead_id=?", (args.lead,))
    for e in emails:
        c.db.execute("INSERT INTO emails(lead_id,step,subject,body,status) VALUES(?,?,?,?,'ready')",
                     (args.lead, e["step"], e["subject"], e["body"]))
    c.db.execute("UPDATE leads SET stage='written' WHERE id=?", (args.lead,))
    c.log(args.lead, "written")
    c.db.commit()
    return {"passed": True, "warnings": warnings}


def waiting_batches(c):
    return [{"batch": r[0], "leads": r[1]} for r in c.db.execute(
        "SELECT e.batch, count(DISTINCT e.lead_id) FROM emails e JOIN leads l ON l.id=e.lead_id "
        "WHERE e.status='ready' AND l.stage='written' AND e.batch IS NOT NULL GROUP BY e.batch ORDER BY min(e.id)")]


def cmd_review(c, args):
    """Puts newly written leads in a new batch. A batch keeps its ID until it is approved."""
    new = c.db.execute("SELECT DISTINCT l.id FROM leads l JOIN emails e ON e.lead_id=l.id "
                       "WHERE l.stage='written' AND e.status='ready' AND e.batch IS NULL").fetchall()
    if new:
        numbers = [int(m.group(1)) for m in (re.search(r"-(\d+)$", r[0] or "") for r in
                                             c.db.execute("SELECT DISTINCT batch FROM emails")) if m]
        batch = "B%s-%d" % (c.today().strftime("%m%d"), max(numbers or [0]) + 1)
        for row in new:
            c.db.execute("UPDATE emails SET batch=? WHERE lead_id=?", (batch, row["id"]))
        c.db.commit()
    waiting = waiting_batches(c)
    if not waiting:
        return {"batch": None, "leads": [], "waiting_batches": []}
    batch = waiting[-1]["batch"]
    leads = c.db.execute("SELECT DISTINCT l.* FROM leads l JOIN emails e ON e.lead_id=l.id "
                         "WHERE l.stage='written' AND e.status='ready' AND e.batch=? ORDER BY l.score DESC, l.id",
                         (batch,)).fetchall()
    out = []
    for lead in leads:
        first = c.db.execute("SELECT subject, body FROM emails WHERE lead_id=? AND step=1", (lead["id"],)).fetchone()
        out.append({"lead": lead["id"], "name": "%s %s" % (lead["first"], lead["last"]), "company": lead["company"],
                    "score": lead["score"], "notes": lead["why"], "fact": lead["fact"], "fact_url": lead["fact_url"],
                    "subject": first["subject"], "body": first["body"]})
    return {"batch": batch, "mode": c.cfg["mode"], "leads": out, "waiting_batches": waiting}


def cmd_approve(c, args):
    leads = [r[0] for r in c.db.execute(
        "SELECT DISTINCT e.lead_id FROM emails e JOIN leads l ON l.id=e.lead_id "
        "WHERE e.batch=? AND e.status='ready' AND l.stage='written'", (args.batch,)).fetchall()]
    if not leads:
        raise EmberError("Nothing is waiting in batch %s." % args.batch)
    start = working_day(c.today())
    for lead_id in leads:
        for step, offset in enumerate(SEQUENCE_DAYS, 1):
            due = working_day(start + dt.timedelta(days=offset - 1))
            c.db.execute("UPDATE emails SET status='approved', due=? WHERE lead_id=? AND step=?",
                         (due.isoformat(), lead_id, step))
        c.db.execute("UPDATE leads SET stage='in_sequence' WHERE id=?", (lead_id,))
        c.log(lead_id, "approved", args.batch)
    c.db.commit()
    return {"approved_leads": len(leads), "batch": args.batch}


def cmd_reopen(c, args):
    """Sends a lead that is waiting for approval back to be written again."""
    lead = c.lead(args.lead)
    if lead["stage"] not in ("written", "needs_human"):
        raise EmberError("Lead %s is at stage %s, so it cannot be reopened." % (args.lead, lead["stage"]))
    if c.db.execute("SELECT 1 FROM emails WHERE lead_id=? AND status NOT IN ('ready','cancelled')", (args.lead,)).fetchone():
        raise EmberError("Lead %s already has emails approved or sent." % args.lead)
    if c.db.execute("SELECT 1 FROM replies WHERE lead_id=?", (args.lead,)).fetchone():
        raise EmberError("Lead %s has replied, so the owner handles it." % args.lead)
    c.db.execute("DELETE FROM emails WHERE lead_id=?", (args.lead,))
    c.db.execute("UPDATE leads SET stage='researched', attempts=0 WHERE id=?", (args.lead,))
    c.log(args.lead, "reopened", args.reason or "")
    c.db.commit()
    return {"lead": args.lead, "stage": "researched"}


def cmd_reject(c, args):
    c.lead(args.lead)
    c.db.execute("UPDATE emails SET status='cancelled' WHERE lead_id=? AND status IN ('ready','approved')", (args.lead,))
    c.db.execute("UPDATE leads SET stage='skipped' WHERE id=?", (args.lead,))
    c.log(args.lead, "rejected", args.reason or "")
    c.db.commit()
    return {"lead": args.lead, "stage": "skipped"}


def cmd_claim(c, args):
    """Hands over emails that may go out now. Each one is locked so it cannot be handed over twice."""
    if c.cfg.get("paused"):
        raise EmberError("Client is paused: %s" % c.cfg["paused"])
    if c.live and not c.cfg.get("live_confirmed"):
        raise EmberError("Live mode has not been confirmed.")
    today = c.today()
    if today.weekday() >= 5:
        return {"emails": [], "note": "No sending at the weekend."}
    c.db.execute("BEGIN IMMEDIATE")
    used = c.db.execute("SELECT count(*) FROM emails WHERE sent_on=? OR status='sending'", (today.isoformat(),)).fetchone()[0]
    room = max(0, min(int(c.cfg["daily_limit"]), HARD_DAILY_LIMIT) - used)
    out = []
    rows = c.db.execute(
        "SELECT e.*, l.email address, l.thread_id, l.stage FROM emails e JOIN leads l ON l.id=e.lead_id "
        "WHERE e.status='approved' AND e.due<=? AND l.stage='in_sequence' ORDER BY e.step DESC, e.due, e.id", (today.isoformat(),)).fetchall()
    for r in rows:
        if len(out) >= min(room, args.limit):
            break
        if c.suppressed(r["address"]):
            c.db.execute("UPDATE emails SET status='cancelled' WHERE lead_id=? AND status='approved'", (r["lead_id"],))
            c.log(r["lead_id"], "blocked_at_send", "on do-not-contact list")
            continue
        earlier = c.db.execute("SELECT count(*) FROM emails WHERE lead_id=? AND step<? AND status<>'sent'",
                               (r["lead_id"], r["step"])).fetchone()[0]
        if earlier:
            continue
        subject = r["subject"]
        to = r["address"]
        if not c.live:
            to = c.cfg["test_inbox"]
            subject = "[L%d] %s" % (r["lead_id"], subject)
        if not c.db.execute("UPDATE emails SET status='sending' WHERE id=? AND status='approved'", (r["id"],)).rowcount:
            continue
        out.append({"email_id": r["id"], "lead": r["lead_id"], "step": r["step"], "to": to,
                    "subject": subject, "body": r["body"], "thread_id": r["thread_id"]})
    c.db.commit()
    return {"mode": c.cfg["mode"], "emails": out, "room_left_today": room - len(out)}


def cmd_sent(c, args):
    row = c.db.execute("SELECT e.*, l.email address FROM emails e JOIN leads l ON l.id=e.lead_id WHERE e.id=?",
                       (args.email,)).fetchone()
    if not row or row["status"] != "sending":
        raise EmberError("Email %s was not claimed for sending." % args.email)
    allowed = row["address"] if c.live else c.cfg["test_inbox"]
    if args.to.strip().lower() != allowed.lower():
        c.pause("Email %s went to an address outside the plan." % args.email)
        c.log(row["lead_id"], "ALERT_wrong_address", args.to)
        c.db.commit()
        raise EmberError("Wrong address. Sending is paused until a person looks at this.")
    c.db.execute("UPDATE emails SET status='sent', sent_on=?, sent_to=?, message_id=? WHERE id=?",
                 (c.today().isoformat(), args.to, args.message_id, args.email))
    if args.thread_id:
        c.db.execute("UPDATE leads SET thread_id=? WHERE id=?", (args.thread_id, row["lead_id"]))
    for later in range(row["step"] + 1, len(SEQUENCE_DAYS) + 1):
        gap = SEQUENCE_DAYS[later - 1] - SEQUENCE_DAYS[row["step"] - 1]
        earliest = working_day(c.today() + dt.timedelta(days=gap)).isoformat()
        c.db.execute("UPDATE emails SET due=? WHERE lead_id=? AND step=? AND status='approved' AND due<?",
                     (earliest, row["lead_id"], later, earliest))
    if row["step"] == len(SEQUENCE_DAYS):
        c.db.execute("UPDATE leads SET stage='finished' WHERE id=? AND stage='in_sequence'", (row["lead_id"],))
    c.log(row["lead_id"], "sent", "step %d" % row["step"])
    c.db.commit()
    return {"email": args.email, "status": "sent"}


def cmd_send_failed(c, args):
    c.db.execute("UPDATE emails SET status='approved' WHERE id=? AND status='sending'", (args.email,))
    c.log(None, "send_failed", "email %s: %s" % (args.email, args.reason or ""))
    c.db.commit()
    return {"email": args.email, "status": "approved"}


def cmd_threads(c, args):
    """Lists every lead that has been emailed and could still write back, so the run knows what to search for."""
    rows = c.db.execute(
        "SELECT l.id, l.first, l.last, l.company, l.email, l.stage, l.thread_id, max(e.sent_on) last_sent "
        "FROM leads l JOIN emails e ON e.lead_id=l.id WHERE e.status='sent' "
        "AND l.stage NOT IN ('unsubscribed','suppressed','bounced') GROUP BY l.id ORDER BY l.id").fetchall()
    out = []
    for r in rows:
        last = c.db.execute("SELECT max(received) FROM replies WHERE lead_id=?", (r["id"],)).fetchone()[0]
        out.append({"lead": r["id"], "name": ("%s %s" % (r["first"], r["last"])).strip(), "company": r["company"],
                    "stage": r["stage"], "thread_id": r["thread_id"], "last_sent": r["last_sent"], "last_reply": last,
                    "reply_from": r["email"] if c.live else c.cfg["test_inbox"],
                    "subject_tag": "" if c.live else "[L%d]" % r["id"]})
    return {"mode": c.cfg["mode"], "threads": out}


def cmd_match(c, args):
    row = None
    m = re.search(r"\[L(\d+)\]", args.subject or "")
    if m and not c.live:
        row = c.db.execute("SELECT id FROM leads WHERE id=?", (int(m.group(1)),)).fetchone()
    address = re.search(EMAIL_RE, (args.sender or "").lower())
    if not row and address:
        row = c.db.execute("SELECT id FROM leads WHERE lower(email)=?", (address.group(0),)).fetchone()
    if not row and args.thread_id:
        row = c.db.execute("SELECT id FROM leads WHERE thread_id=?", (args.thread_id,)).fetchone()
    return {"lead": row["id"] if row else None}


def cmd_reply(c, args):
    lead = c.lead(args.lead)
    if args.message_id and c.db.execute("SELECT 1 FROM replies WHERE message_id=?", (args.message_id,)).fetchone():
        return {"lead": args.lead, "duplicate": True}
    snippet = (args.text or "")[:280]
    if not args.message_id and snippet and c.db.execute(
            "SELECT 1 FROM replies WHERE lead_id=? AND snippet=?", (args.lead, snippet)).fetchone():
        return {"lead": args.lead, "duplicate": True}
    category = args.category
    # An opt-out is honoured even if the reply was read as something else.
    if category != "bounced" and re.search(OPT_OUT_RE, (args.text or "").lower()):
        category = "unsubscribe"
    today = c.today()
    cancelled = 0
    stage = lead["stage"]
    remind = lead["remind_on"]
    opted_out = bool(lead["email"]) and c.suppressed(lead["email"])
    in_meeting = lead["stage"] == "meeting"
    auto_answer = category in ("interested", "wrong_person") and not opted_out and not in_meeting
    if category == "out_of_office":
        until = dt.date.fromisoformat(args.until) if args.until else today + dt.timedelta(days=7)
        shift = max(dt.timedelta(0), until - today)
        for e in c.db.execute("SELECT id, due FROM emails WHERE lead_id=? AND status='approved'", (args.lead,)).fetchall():
            shifted = dt.date.fromisoformat(e["due"]) + shift
            c.db.execute("UPDATE emails SET due=? WHERE id=?", (working_day(shifted).isoformat(), e["id"]))
        action = "Sequence paused until %s." % pretty(until)
    else:
        cancelled = c.db.execute("UPDATE emails SET status='cancelled' WHERE lead_id=? AND status IN ('approved','ready')",
                                 (args.lead,)).rowcount
        # A newer reply replaces any answer that was still waiting to go out.
        c.db.execute("UPDATE replies SET answer='skipped' WHERE lead_id=? AND answer='due'", (args.lead,))
        remind = None
        if category == "bounced":
            stage = "bounced"
            if lead["email"]:
                c.db.execute("INSERT OR IGNORE INTO suppress VALUES(?,?,?)", (lead["email"].lower(), "bounced", today.isoformat()))
            action = "The address does not work. Nothing more is sent. Find a new address if this lead matters."
        elif opted_out and category != "unsubscribe":
            if category in ("interested", "wrong_person", "unclear"):
                stage = "needs_human"
                action = "They opted out before. The owner decides whether to write back."
            else:
                action = "Already on the do-not-contact list. No reply."
        elif in_meeting and category in ("interested", "wrong_person", "not_now", "unclear"):
            action = "A meeting is already booked. The owner answers this one."
        elif category == "unsubscribe":
            stage = "unsubscribed"
            if lead["email"]:
                c.db.execute("INSERT OR IGNORE INTO suppress VALUES(?,?,?)", (lead["email"].lower(), "unsubscribed", today.isoformat()))
            action = "On the do-not-contact list. Do not reply."
        elif category == "interested":
            stage = "interested"
            action = "Answer them now."
        elif category == "not_now":
            stage = "later"
            remind = working_day(today + dt.timedelta(days=30)).isoformat()
            action = "Check in on %s." % pretty(dt.date.fromisoformat(remind))
        elif category == "wrong_person":
            stage = "wrong_person"
            action = "Answer with a short thank you that asks who owns this."
        elif category == "not_interested":
            stage = "closed"
            action = "Closed. No reply needed."
        else:
            stage = "needs_human"
            action = "Could not sort this one. The owner should read it."
    c.db.execute("UPDATE leads SET stage=?, remind_on=? WHERE id=?", (stage, remind, args.lead))
    c.db.execute("INSERT INTO replies(lead_id,received,category,snippet,message_id) VALUES(?,?,?,?,?)",
                 (args.lead, today.isoformat(), category, snippet, args.message_id))
    c.log(args.lead, "reply", category)
    reply_id = c.db.execute("SELECT max(id) FROM replies").fetchone()[0]
    if auto_answer:
        answered = c.db.execute("SELECT count(*) FROM replies WHERE lead_id=? AND answer='sent'", (args.lead,)).fetchone()[0]
        if answered >= MAX_AUTO_ANSWERS:
            c.db.execute("UPDATE leads SET stage='needs_human' WHERE id=?", (args.lead,))
            stage, action = "needs_human", "This conversation has gone far enough. The owner takes over."
        else:
            c.db.execute("UPDATE replies SET answer='due' WHERE id=?", (reply_id,))
    c.db.commit()
    return {"lead": args.lead, "reply": reply_id, "category": category, "stage": stage,
            "cancelled_emails": cancelled, "action": action}


def cmd_answers(c, args):
    rows = c.db.execute("SELECT r.id, r.lead_id, r.category, r.snippet, l.first, l.company, l.thread_id "
                        "FROM replies r JOIN leads l ON l.id=r.lead_id WHERE r.answer='due' "
                        "AND l.stage IN ('interested','wrong_person') ORDER BY r.id").fetchall()
    return {"due": [dict(r) for r in rows]}


def cmd_answer(c, args):
    """Checks an answer and locks it, so a reply is only ever answered once."""
    if c.cfg.get("paused"):
        raise EmberError("Client is paused: %s" % c.cfg["paused"])
    row = c.db.execute("SELECT r.*, l.email address, l.thread_id, l.first, l.company, l.stage FROM replies r "
                       "JOIN leads l ON l.id=r.lead_id WHERE r.id=?", (args.reply,)).fetchone()
    if not row or row["answer"] != "due":
        raise EmberError("Reply %s has no answer due." % args.reply)
    if row["stage"] not in ("interested", "wrong_person"):
        c.db.execute("UPDATE replies SET answer='skipped' WHERE id=?", (args.reply,))
        c.db.commit()
        raise EmberError("Lead %s is now at stage %s, so no answer is sent." % (row["lead_id"], row["stage"]))
    if c.suppressed(row["address"]):
        raise EmberError("This person is on the do-not-contact list.")
    with open(args.file) as f:
        text = f.read().strip()
    problems = []
    if len(text.split()) > 120:
        problems.append("Keep it under 120 words.")
    if "{{" in text or "\u2014" in text:
        problems.append("Remove unfilled fields and em dashes.")
    if row["first"] and row["first"] not in text:
        problems.append("Use their first name.")
    if problems:
        return {"passed": False, "problems": problems}
    locked = c.db.execute("UPDATE replies SET answer='sending' WHERE id=? AND answer='due'", (args.reply,)).rowcount
    c.db.commit()
    if not locked:
        raise EmberError("Reply %s is already being answered." % args.reply)
    return {"passed": True, "to": row["address"] if c.live else c.cfg["test_inbox"],
            "thread_id": row["thread_id"], "message_id": row["message_id"], "body": text}


def cmd_answered(c, args):
    row = c.db.execute("SELECT r.*, l.email address FROM replies r JOIN leads l ON l.id=r.lead_id WHERE r.id=?",
                       (args.reply,)).fetchone()
    if not row or row["answer"] != "sending":
        raise EmberError("Reply %s was not locked for answering." % args.reply)
    allowed = row["address"] if c.live else c.cfg["test_inbox"]
    if args.to.strip().lower() != allowed.lower():
        c.pause("The answer to reply %s went outside the plan." % args.reply)
        c.log(row["lead_id"], "ALERT_wrong_address", args.to)
        c.db.commit()
        raise EmberError("Wrong address. Sending is paused until a person looks at this.")
    c.db.execute("UPDATE replies SET answer='sent' WHERE id=?", (args.reply,))
    c.log(row["lead_id"], "answered", args.message_id)
    c.db.commit()
    return {"reply": args.reply, "answer": "sent"}


def cmd_answer_failed(c, args):
    c.db.execute("UPDATE replies SET answer='due' WHERE id=? AND answer='sending'", (args.reply,))
    c.log(None, "answer_failed", "reply %s: %s" % (args.reply, args.reason or ""))
    c.db.commit()
    return {"reply": args.reply, "answer": "due"}


def cmd_suppress(c, args):
    value = args.value.strip().lower().lstrip("@")
    if not value:
        raise EmberError("Give an email address or a domain.")
    c.db.execute("INSERT OR IGNORE INTO suppress VALUES(?,?,?)", (value, args.reason or "manual", c.today().isoformat()))
    cancelled = 0
    for r in c.db.execute("SELECT id, email, stage FROM leads").fetchall():
        if r["email"] and c.suppressed(r["email"]):
            cancelled += c.db.execute("UPDATE emails SET status='cancelled' WHERE lead_id=? AND status IN ('approved','ready')", (r["id"],)).rowcount
            c.db.execute("UPDATE replies SET answer='skipped' WHERE lead_id=? AND answer='due'", (r["id"],))
            if r["stage"] != "unsubscribed":
                c.db.execute("UPDATE leads SET stage='suppressed', remind_on=NULL WHERE id=?", (r["id"],))
                c.log(r["id"], "suppressed", value)
    c.db.commit()
    return {"suppressed": value, "cancelled_emails": cancelled}


def cmd_meeting(c, args):
    c.lead(args.lead)
    c.db.execute("UPDATE leads SET stage='meeting' WHERE id=?", (args.lead,))
    c.log(args.lead, "meeting")
    c.db.commit()
    return {"lead": args.lead, "stage": "meeting"}


def cmd_resume(c, args):
    c.cfg["paused"] = ""
    c.save_cfg()
    return {"paused": False}


def cmd_report(c, args):
    today = c.today()
    iso = today.isoformat()

    def one(sql, *params):
        return c.db.execute(sql, params).fetchone()[0]

    stages = {r[0]: r[1] for r in c.db.execute("SELECT stage, count(*) FROM leads GROUP BY stage")}
    replies = {r[0]: r[1] for r in c.db.execute("SELECT category, count(*) FROM replies GROUP BY category")}
    attention = [dict(r) for r in c.db.execute(
        "SELECT id, first, last, company, stage FROM leads WHERE stage='needs_human' ORDER BY id")]
    talking = [dict(r) for r in c.db.execute(
        "SELECT id, first, last, company, stage FROM leads WHERE stage IN ('interested','wrong_person') ORDER BY id")]
    reminders = [dict(r) for r in c.db.execute(
        "SELECT id, first, last, company, remind_on FROM leads WHERE stage='later' AND remind_on<=?", (iso,))]
    sending = one("SELECT count(*) FROM emails WHERE status='sending'")
    sent_total = one("SELECT count(*) FROM emails WHERE status='sent'")
    return {"date": pretty(today), "client": c.cfg.get("name", ""), "mode": c.cfg["mode"], "paused": c.cfg.get("paused", ""),
            "leads_total": sum(stages.values()), "stages": stages,
            "waiting_for_approval": one("SELECT count(DISTINCT lead_id) FROM emails WHERE status='ready'"),
            "sent_today": one("SELECT count(*) FROM emails WHERE sent_on=?", iso), "sent_total": sent_total,
            "due_now": one("SELECT count(*) FROM emails WHERE status='approved' AND due<=?", iso),
            "stuck_mid_send": sending, "stuck_mid_answer": one("SELECT count(*) FROM replies WHERE answer='sending'"),
            "waiting_batches": waiting_batches(c), "replies": replies,
            "reply_rate_percent": round(100.0 * one("SELECT count(DISTINCT lead_id) FROM replies WHERE category NOT IN ('out_of_office','bounced')") / max(1, one("SELECT count(DISTINCT lead_id) FROM emails WHERE status='sent'")), 1),
            "answers_sent": one("SELECT count(*) FROM replies WHERE answer='sent'"),
            "meetings": stages.get("meeting", 0), "needs_owner": attention, "ember_is_answering": talking,
            "reminders_due": reminders}


def cmd_lead(c, args):
    lead = dict(c.lead(args.lead))
    lead["emails"] = [dict(r) for r in c.db.execute("SELECT step,subject,body,status,due,sent_on FROM emails WHERE lead_id=? ORDER BY step", (args.lead,))]
    lead["events"] = [dict(r) for r in c.db.execute("SELECT day,action,detail FROM events WHERE lead_id=? ORDER BY id", (args.lead,))]
    return lead


def main(argv=None):
    p = argparse.ArgumentParser(prog="ember")
    p.add_argument("--home", default=os.environ.get("EMBER_HOME", "~/EmberAI"))
    p.add_argument("--client", required=True)
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name, *params):
        s = sub.add_parser(name)
        for flags, kw in params:
            s.add_argument(*flags, **kw)
        return s

    lead = (("--lead",), {"type": int, "required": True})
    email = (("--email",), {"type": int, "required": True})
    cmd("init", (("--config",), {"required": True}))
    cmd("import", (("--file",), {"required": True}))
    cmd("score")
    cmd("check-mail")
    cmd("todo", (("--limit",), {"type": int, "default": 10}))
    cmd("research", lead, (("--fact",), {"default": ""}), (("--url",), {"default": ""}))
    cmd("write", lead, (("--file",), {"required": True}))
    cmd("review")
    cmd("approve", (("--batch",), {"required": True}))
    cmd("reject", lead, (("--reason",), {}))
    cmd("reopen", lead, (("--reason",), {}))
    cmd("threads")
    cmd("claim", (("--limit",), {"type": int, "default": 50}))
    cmd("sent", email, (("--to",), {"required": True}), (("--message-id",), {"default": ""}), (("--thread-id",), {"default": ""}))
    cmd("send-failed", email, (("--reason",), {}))
    cmd("match", (("--subject",), {"default": ""}), (("--sender",), {"default": ""}), (("--thread-id",), {"default": ""}))
    cmd("suggest", (("--text",), {"required": True}))
    cmd("reply", lead, (("--category",), {"required": True, "choices": REPLY_CATEGORIES}), (("--text",), {"default": ""}),
        (("--until",), {}), (("--message-id",), {}))
    cmd("answers")
    cmd("answer", (("--reply",), {"type": int, "required": True}), (("--file",), {"required": True}))
    cmd("answered", (("--reply",), {"type": int, "required": True}), (("--to",), {"required": True}), (("--message-id",), {"default": ""}))
    cmd("answer-failed", (("--reply",), {"type": int, "required": True}), (("--reason",), {}))
    cmd("suppress", (("--value",), {"required": True}), (("--reason",), {}))
    cmd("meeting", lead)
    cmd("resume")
    cmd("report")
    cmd("lead", lead)
    args = p.parse_args(argv)
    args.home = os.path.expanduser(args.home)
    try:
        if args.cmd == "init":
            result = cmd_init(args)
        elif args.cmd == "suggest":
            result = {"category": suggest_reply_category(args.text)}
        else:
            result = globals()["cmd_" + args.cmd.replace("-", "_")](Client(args.home, args.client), args)
    except EmberError as e:
        print(json.dumps({"error": str(e)}))
        return 1
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as e:
        # Bad input must still come back as JSON, so the run stops cleanly.
        print(json.dumps({"error": "%s: %s" % (type(e).__name__, e)}))
        return 1
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
