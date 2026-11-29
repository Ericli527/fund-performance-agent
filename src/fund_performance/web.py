""" The Gradio front end (step 11): upload the fund's documents, run the review, download the PDF

Plain code around the intake (intake.py) and the workflow controller. The main route: a price file and the
factsheet (optionally the KID or prospectus and peer funds' factsheets; without them the approved peers in
config/peers.yaml are used). The Extractor and Mandate agents read the
documents and the review runs straight on: code checks every value against the documents (intake.self_check) and
flags what it cannot confirm; a required value it cannot find stops the run with a clear message. JSON files are an optional "Advanced" route that skips the reading step. Public data only: the page says
so first.

The login: when APP_USERNAME and APP_PASSWORD are set, the page asks for them before it opens (Gradio's own
login). On a server with no login set up (PORT is set but no credentials), AI runs are switched off and only the
offline demo works; on your own computer no login is needed. Limits in config/settings.yaml also protect the API
key: a daily number of AI reviews, and at most one AI review at a time. Offline runs (no AI) are not limited.

There is no Offline switch on the page. Code decides: the unchanged demo files always run offline (deterministic, no
AI); every other review uses the AI workflow. For development and testing, FUND_REVIEW_OFFLINE=1 in the environment
runs every review offline (the command line keeps --offline).

The input page (UX redesign, stage 1): what to analyse (three cards that fill in the review question; all four
ratings are always calculated), the review question, the two required documents with a check of each file, the
report audience (recorded only: both audiences get the same report in this version), additional options (KID, peer
factsheets, JSON files), one main action and the demo, the public-data note and a closed Help & methodology section.
"""
import asyncio
from dataclasses import dataclass
from datetime import date
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import traceback
import uuid
from typing import Awaitable, Callable
import zipfile
from html import escape
import gradio as gr
from fund_performance.config import WebSettings, load_settings
from fund_performance.dashboard import dashboard_data, dashboard_html, dashboard_sections, technical_html
from fund_performance.controller import (DEFAULT_QUESTION, DOCUMENTS_STAGE, RunResult, RunStopped, completion_time, progress_line,
                                         run_review)
from fund_performance.plain import verdict_meaning, verdict_name
from agents import trace
from fund_performance.agents.base import AI_CALLS, api_key_present
from fund_performance.presentation import MISSING_MEANING, download_copy, missing_evidence, summary_parts
from fund_performance.demos import (UPLOAD_OWN, Demo, find_demo, matching_demo, return_checks, selectable_cases,
                                    shown_demos)
from fund_performance.report import ANGLE_WORDS, JUDGE_WORDS, REPORT_TYPE_WORDS
from fund_performance.intake import read_documents, self_check, write_inputs

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "runs"
DEMO = ROOT / "demo" / "sample_index_fund"
PRICE_TYPES = [".csv", ".xlsx", ".xls"]
DOC_TYPES = [".pdf", ".docx"]
NAVY = "#1f3a5f"
RATING_WORDS = {"GREEN": "🟢 Green", "AMBER": "🟠 Amber", "RED": "🔴 Red", "CHECK DATA": "🟣 Check data",
                "MANUAL CHECK": "⚪ Manual check"}

LIMIT_REACHED = "Today’s AI run limit is reached. You can still run the offline demo."
BUSY = "A review is already running, please try again in 2 minutes."
AI_OFF = ("AI runs are switched off here (AI_RUNS_ENABLED, and on a server the login APP_USERNAME and APP_PASSWORD). "
          "You can still run the Quick Demo and other reviews that need no AI.")
NEEDS_AI = ("Reading the documents uses AI, which is switched off in this setup. Pick the Synthetic Demo or a Quick "
            "run under **Choose a test case**, or add complete JSON inputs under **Additional options**.")
NEED_FILES = ("Please add the fund price data and the fund factsheet (the agents read it), or add complete JSON inputs "
              "under **Additional options**, or pick a case under **Choose a test case**.")
FACTSHEET_LABEL = "Fund factsheet · PDF or Word · Required for AI reading (not needed with complete JSON or a Quick Demo)"
JSON_NEEDED = {"fund_profile": "fund_profile.json", "factsheet_performance": "factsheet_performance.json"}
OFFLINE_ENV = "FUND_REVIEW_OFFLINE"         # development and testing only: every review runs without AI

PUBLIC_DATA = ("**Public data only.** Files and figures may be sent to OpenAI, which has data sharing on for this "
               "service. Never upload confidential client data or internal company documents: use published "
               "factsheets, KIDs and price histories only.")
PUBLIC_DATA_HTML = PUBLIC_DATA.replace("**Public data only.**", "<b>Public data only.</b>")
INSTRUCTIONS = """### How to use it
1. **Choose a test case:** the Synthetic Demo (made-up data, no AI, seconds), Fidelity Index US P Acc GBP or Vanguard FTSE Global All Cap Index Fund GBP Acc (real funds: the full Live AI workflow where AI runs are on, else their prevalidated Quick inputs), or Upload Your Own Fund. Picking a case fills in its files; edit the review question if you like, then **Run Fund Review**.
2. **Test a real fund:** download the fund's public price history (CSV or Excel), latest factsheet and KID from the provider's website. Upload the prices and the factsheet; add the KID (and any peer factsheets) under **Additional options**. The agents read them in 1–2 minutes and the page shows each step as it runs.
3. **Let the agent check itself:** code checks every value the AI read against the documents and the prices, and flags anything it cannot confirm. Takes 1–2 minutes.
4. **Read the evidence:** the suggested verdict, conclusion, ratings and charts; download the PDF.
5. **Make the judgement:** the verdict is a suggestion. The analyst decides and signs the approval box."""
FILES_TABLE = """### Which files do I need?
| File | Needed? | What it's used for |
|---|---|---|
| Price file (CSV or Excel) | Required | Monthly fund prices: risk and cross-checks |
| Factsheet (PDF or Word) | Required | Official returns vs the index, fees, benchmark |
| KID or prospectus (PDF or Word) | Optional | Objective, time horizon, risk |
| Peer fund factsheets (PDF or Word) | Optional (approved peers are built in) | Value for investors and fees |
| JSON files | Advanced, optional | Pre-typed data that skips AI reading |"""
TAGS = {"Code": "#1f3a5f", "AI": "#6d4c9f", "Person": "#2e7d32"}
HOW_STEPS = [
    (["Person", "AI"], "You provide public documents, a price file and a question; the Task Planner turns the question "
                       "into tasks (which questions come first, what to research, who the summary is for)."),
    (["AI", "Code"], "<b>Read and check:</b> the Extractor reads the documents; code finds every value in the "
                     "documents and flags any it cannot, then checks currency, pricing time (noon vs close), gaps, "
                     "repeated prices and factsheet cross-checks."),
    (["AI", "Code"], "<b>Understand the fund:</b> the Mandate Agent reads the objective; a decision tree chooses how "
                     "to judge it."),
    (["Code"], "<b>Measure:</b> returns, risk, gaps to the index and peers, and statistical tests."),
    (["Code"], "<b>Score:</b> four questions rated Green, Amber or Red → suggested verdict."),
    (["AI"], "<b>Research:</b> the Task Planner proposes up to 5 web searches; one Search Agent reads approved pages and "
             "runs them alongside the calculations; code keeps only dated, relevant sources whose figures agree."),
    (["AI", "Code"], "<b>Draft and judge:</b> Reporting Agents draft the conclusion for different readers (board, "
                     "analyst, manager meeting) with a cited market context; code checks every figure and citation, the Judge "
                     "checks facts, reasoning, prompt injection and clarity, and one targeted rewrite is allowed."),
    (["Person"], "<b>Judge and decide:</b> the analyst reviews the evidence, adds comments and signs."),
]
HOW_END = ("Code decides every number and rating. AI reads documents and writes the market context, and everything "
           "it writes is checked twice. The analyst makes the final judgement.")


def how_it_works_html() -> str:
    def tag(name: str) -> str:
        return (f"<span style='background:{TAGS[name]};color:white;border-radius:4px;padding:1px 6px;"
                f"font-size:0.8em;margin-right:4px'>{name}</span>")
    items = "".join(f"<li style='margin-bottom:6px'>{''.join(tag(t) for t in tags)} {text}</li>" for tags, text in HOW_STEPS)
    return f"<ol>{items}</ol><p><b>{HOW_END}</b></p>"


# --- What to analyse, the audience and offline runs ----------------------------------------------------------------

REVIEW_TYPES = {      # value: (title, subtitle, the review question it fills in)
    "overall": ("Overall Review", "Complete fund analysis",
                "Is the fund meeting its mandate and delivering value? Assess benchmark performance, material risks, "
                "fees and relevant peers, and identify the next steps."),
    "performance": ("Performance", "Returns and benchmark tracking",
                    "How has the fund performed against its benchmark in light of its mandate, portfolio and risks? "
                    "Explain material trends, evidence limitations and oversight priorities."),
    "fees_value": ("Fees & Value", "Costs and peer comparison",
                   "Do the fund's fees represent value given its strategy, outcomes and comparable peers? "
                   "Explain relevant eligibility limits, uncertainties and follow-up actions."),
    "custom": ("Custom Question", "Ask your own question", "What would you like to know about this fund?"),
}
DEFAULT_REVIEW = "overall"
UI_QUESTION = REVIEW_TYPES[DEFAULT_REVIEW][2]
REVIEW_HELP = ("Fills in the review question below, which tells the agents what to focus on. All four ratings "
               "(mandate, performance, value and fees) are always calculated the same way.")
AUDIENCES = {"analyst": "Investment Analyst", "management": "Management"}
AUDIENCE_HELP = ("Changes what the on-screen results show first: Investment Analyst gives the full detail, Management "
                 "a summary and the decisions. The figures, ratings and PDF are the same for both.")


def question_for(review_type: str, current: str) -> str:
    """ The question a review-type card fills in. A question the user has written themselves is kept """
    current = (current or "").strip()
    if current and current not in {q for _, _, q in REVIEW_TYPES.values()}:
        return current
    return REVIEW_TYPES.get(review_type, REVIEW_TYPES[DEFAULT_REVIEW])[2]


def _same_bytes(path: str | None, reference: Path) -> bool:
    try:
        return bool(path) and Path(path).read_bytes() == reference.read_bytes()
    except OSError:
        return False


def uses_demo_files(price, json_files) -> bool:
    """ True when the price file and the JSON files are exactly the demo's (checked byte for byte) """
    json_files = [p for p in (json_files or []) if p]
    demo_json = [DEMO / n for n in ("fund_profile.json", "factsheet_performance.json", "peer.json")]
    return (_same_bytes(_one(price), DEMO / "prices.csv") and len(json_files) == len(demo_json)
            and all(any(_same_bytes(p, ref) for p in json_files) for ref in demo_json))


def run_offline(price, json_files) -> bool:
    """ Code decides, not the user: the demo runs offline (deterministic); FUND_REVIEW_OFFLINE=1 runs every review
    offline, for development and testing; every other review uses the AI workflow """
    if os.getenv(OFFLINE_ENV, "").strip().lower() in ("1", "true", "yes"):
        return True
    return uses_demo_files(price, json_files) or matching_demo(price, json_files) is not None


def _size(path: Path) -> str:
    n = path.stat().st_size
    return f"{n / 1024:.1f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def missing_json(json_files) -> list[str]:
    """ What complete JSON inputs still lack (a fund profile and the factsheet figures; peer.json is optional), so
    they can replace the factsheet document. An unreadable file counts as missing """
    from fund_performance.io import detect_file_type
    kinds = set()
    for p in [p for p in (json_files or []) if p]:
        try:
            kinds.add(detect_file_type(p))
        except (OSError, ValueError):
            continue
    return [name for kind, name in JSON_NEEDED.items() if kind not in kinds]


def factsheet_status(factsheet, json_files) -> str:
    """ The line under the factsheet field: the file, or whether it is needed given the JSON inputs """
    if _one(factsheet):
        return file_status(factsheet, DOC_TYPES, "PDF or Word")
    json_files = [p for p in (json_files or []) if p]
    if not json_files:
        return ""
    missing = missing_json(json_files)
    if not missing:
        return ("<span class='fp-ok'>✓ Not needed: the JSON inputs already hold the fund profile and the factsheet "
                "figures (no AI reading).</span>")
    return (f"<span class='fp-bad'>✗ The JSON inputs are incomplete (missing {', '.join(missing)}): add them, or "
            "remove the JSON files and add the factsheet.</span>")


def file_status(value, allowed: list[str], kinds: str) -> str:
    """ The line under an upload area: the file's name and size, or why it cannot be used """
    paths = _many(value)
    if not paths:
        return ""
    lines = []
    for p in paths:
        path = Path(p)
        if path.suffix.lower() not in allowed:
            lines.append(f"<span class='fp-bad'>✗ {path.name}: not a {kinds} file. Please upload {kinds}.</span>")
        else:
            lines.append(f"<span class='fp-ok'>✓ {path.name} · {_size(path)}</span>")
    return "<br>".join(lines)


# --- Login and limits on AI runs (config/settings.yaml, web) -----------------------------------------------------

def login() -> tuple[str, str] | None:
    """ The page's username and password from the environment (.env locally, Render's settings online) """
    username, password = os.getenv("APP_USERNAME"), os.getenv("APP_PASSWORD")
    return (username, password) if username and password else None


def on_server() -> bool:
    """ Hosts such as Render set PORT """
    return "PORT" in os.environ


AI_ENV = "AI_RUNS_ENABLED"


def ai_enabled_by_setting() -> bool:
    """ The independent AI switch: AI runs happen only when AI_RUNS_ENABLED is true (off when unset) """
    return os.getenv(AI_ENV, "").strip().lower() in ("1", "true", "yes")


def ai_switched_off() -> bool:
    """ AI runs need the switch on, and on a server also the login; offline reviews never need either """
    return not ai_enabled_by_setting() or (on_server() and login() is None)


def prune_runs(root: Path, keep_hours: float, now: float | None = None) -> list[str]:
    """ Delete review folders older than keep_hours (reports and logs are kept for downloading, not stored). Only
    folders named like a run are touched; the AI-run counter file stays """
    import re as _re
    import time as _time
    now = now or _time.time()
    gone = []
    for path in root.glob("*") if root.is_dir() else []:
        if path.is_dir() and _re.fullmatch(r"\d{8}-\d{6}(-[0-9a-f]{8})?", path.name) and \
                now - path.stat().st_mtime > keep_hours * 3600:
            shutil.rmtree(path, ignore_errors=True)
            gone.append(path.name)
    return gone


class AiLimits:
    """ A daily count of AI reviews (kept in a small file, so a restart does not reset it) and how many run now """

    def __init__(self, settings: WebSettings, path: Path = RUNS / "ai_runs_today.json"):
        self.settings, self.path, self.active = settings, path, 0

    def used_today(self) -> int:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return 0
        return data.get("count", 0) if data.get("date") == date.today().isoformat() else 0

    def start(self, count: bool = True) -> str | None:
        """ Why an AI review cannot start now, or None (and it is counted and marked running) """
        if ai_switched_off():
            return AI_OFF
        if count and self.used_today() >= self.settings.max_ai_runs_per_day:
            return LIMIT_REACHED
        if self.active >= self.settings.max_ai_runs_at_once:
            return BUSY
        if count:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"date": date.today().isoformat(), "count": self.used_today() + 1}))
        self.active += 1
        return None

    def finish(self) -> None:
        self.active = max(0, self.active - 1)


# --- What was uploaded --------------------------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    """ A plain file name: no folders, only letters, digits, dot, dash and underscore """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._") or "file"
    return cleaned[:120]


def prepare_inputs(paths: list[str], dest: Path) -> list[str]:
    """ Copy files into dest, keeping their names (made safe and unique); returns the names used """
    dest.mkdir(parents=True, exist_ok=True)
    used: list[str] = []
    for p in paths:
        src = Path(p)
        if not src.is_file():
            continue
        name = _safe_name(src.name)
        stem, suffix, n = Path(name).stem, Path(name).suffix, 2
        while name in used:
            name, n = f"{stem}_{n}{suffix}", n + 1
        shutil.copy(src, dest / name)
        used.append(name)
    return used


def _one(value) -> str | None:
    if isinstance(value, list):
        return value[0] if value else None
    return value or None


def _many(value) -> list[str]:
    if not value:
        return []
    return [v for v in (value if isinstance(value, list) else [value]) if v]


def _wrong_type(path: str | None, allowed: list[str], what: str) -> str | None:
    if path and Path(path).suffix.lower() not in allowed:
        return f"The {what} must be {' or '.join(allowed)}; got {Path(path).name}."
    return None


# --- The review ---------------------------------------------------------------------------------------------------

@dataclass
class Outcome:
    message: str                             # Markdown for the page (a refusal or a stopped run; or the plain summary)
    pdf: str | None = None
    log: str | None = None
    data: dict | None = None                 # the finished run, for the dashboard (dashboard.dashboard_data)
    executive: str | None = None             # report_executive.pdf (stage 3); None if it could not fit
    run_info: str = ""                       # run ID, trace ID and AI calls, for the progress area
    assurance_handle: dict | None = None      # server-side session state; never sent as a file path to the client


def summary_markdown(result: RunResult) -> str:
    """ The suggested verdict and conclusion, the ratings with their one-line reasons, the points for judgement,
    the findings, actions and questions, and what to check """
    facts = result.facts or {}
    card = facts.get("scorecard", {})
    fund = facts.get("fund", {})
    reasons = getattr(result, "reasons", {}) or {}
    cell = lambda text: " ".join(str(text).split()).replace("|", "/")      # noqa: E731
    lines = [f"### {fund.get('fund_name', 'Fund')}", f"Figures to {fund.get('as_of_date', '')}", "",
             f"**Suggested verdict: {verdict_name(card.get('verdict', ''))}** "
             f"({MISSING_MEANING if card.get('verdict', '').startswith('Pending') and missing_evidence(facts) else verdict_meaning(card.get('verdict', ''))})"]
    concl = facts.get("suggested_conclusion") or {}
    if concl.get("text"):
        who = (f"AI draft for the {ANGLE_WORDS.get(concl.get('angle'), concl.get('angle'))}, chosen by the Judge"
               if concl.get("source") == "ai" else "written by code")
        parts = summary_parts(concl)
        if parts:
            answer, evidence = parts
            lines += ["", f"**Answer ({who}; draft for the analyst).** {answer}"]
            if evidence:
                lines += ["", "**Supporting evidence**"] + [f"- {e}" for e in evidence]
            if concl.get("next_step"):
                lines += ["", f"**Recommended next step.** {concl['next_step']}"]
        else:
            lines += ["", f"**Suggested conclusion ({who}; draft for the analyst).** {concl['text']}"]
    plan = facts.get("plan") or {}
    if plan:
        lines += ["", f"_Plan ({'Task Planner Agent' if plan.get('source') == 'planner' else plan.get('source')}): "
                      f"{REPORT_TYPE_WORDS.get(plan.get('report_type'), '')}, focus "
                      f"{', '.join(plan.get('focus', [])[:2])}._"]
    drafts = facts.get("drafts") or []
    if drafts:
        lines += ["", "**Draft and the Judge's review**", "| Draft for | Judge's decision | Reason | Chosen |",
                  "|---|---|---|---|"]
        lines += [f"| {ANGLE_WORDS.get(d['angle'], d['angle'])} | {JUDGE_WORDS.get(d.get('decision'), '')} | "
                  f"{cell(d.get('reason', ''))} | {'✅' if d['chosen'] else ''} |" for d in drafts]
    lines += ["", "| Question | Rating | Why |", "|---|---|---|"]
    lines += [f"| {p['name']} | {RATING_WORDS.get(p['rating'], p['rating'])} | {cell(reasons.get(p['name'], ''))} |"
              for p in card.get("pillars", [])]
    if result.narrative:
        lines += ["", "**Key findings**"] + [f"- {f}" for f in result.narrative.output.key_findings]
        lines += ["", "**Recommended actions**"] + [f"- {a}" for a in result.narrative.output.action_texts]
    if facts.get("judgement_points"):
        lines += ["", "**Points for your judgement**"] + [f"- {x}" for x in facts["judgement_points"]]
    if facts.get("manager_questions"):
        lines += ["", "**Questions to ask the manager**"] + [f"- {x}" for x in facts["manager_questions"]]
    flags = facts.get("data_flags", [])
    blocking = [f for f in flags if f["level"] == "blocking"]
    if blocking:
        lines += ["", "**Data checks to resolve**"] + [f"- {f['message']}" for f in blocking]
    elif flags:
        lines += ["", f"{len(flags)} data warning(s): see the appendix of the PDF."]
    lines += ["", "_The verdict is a suggestion: the analyst decides and signs the approval box in the PDF._"]
    return "\n".join(lines)


Progress = Callable[[str], None]


async def _run_controller(folder: Path, question: str, offline: bool, on_step: Progress | None, out_root: Path,
                          runner, intake: dict | None = None, chart_evidence: dict | None = None) -> Outcome:
    if on_server():                                   # a server keeps reports for a day, not for ever
        prune_runs(out_root, load_settings().web.keep_runs_hours)
    try:
        options = {"intake": intake, "on_step": on_step}
        if chart_evidence:
            options['chart_evidence'] = chart_evidence
        result = await runner(folder, question if question and question.strip() else DEFAULT_QUESTION, out_root, offline,
                              **options)
    except RunStopped as e:
        return Outcome(f"**{e}**")
    except Exception as e:                       # noqa: BLE001 - shown on the page, details in the server log
        traceback.print_exc()
        return Outcome(f"**Something went wrong outside the review steps** ({type(e).__name__}). Please try again; "
                       "the server log has the details.")
    log = result.run_dir / "log.json"
    executive = getattr(result, "executive_pdf", None)
    from fund_performance.agents.assurance import session_handle
    return Outcome(summary_markdown(result), _download(result, result.pdf), str(log) if log.exists() else None,
                   dashboard_data(result), _download(result, executive) if executive else None,
                   run_info(result.log.run) if getattr(result, "log", None) else "", session_handle(result))


def run_info(run: dict) -> str:
    """ "Run 20261030-…-ab12cd34 · 5 AI calls (Extractor Agent 1, …) · trace trace_…" for the progress area """
    calls = run.get("ai_calls") or {}
    by_agent = ", ".join(f"{k} {v}" for k, v in (calls.get("by_agent") or {}).items())
    parts = [f"Run {run.get('run_id', '–')}", f"{calls.get('total', 0)} AI call(s)" + (f" ({by_agent})" if by_agent else "")]
    if run.get("trace_id"):
        parts.append(f"OpenAI trace {run['trace_id']}")
    return " · ".join(parts)


async def inspect_saved_review(handle: dict | None, limits: AiLimits, runner=None) -> str:
    """Inspect the current session's completed review, subject to the existing AI budget and switch."""
    from fund_performance.agents.assurance import inspect, render, snapshot
    if not handle:
        return render({'status': 'unavailable', 'reason': 'Run a fund review first.'})
    if os.getenv(OFFLINE_ENV, '').strip().lower() in ('1', 'true', 'yes'):
        return render({'status': 'unavailable', 'reason': 'AI inspection is disabled in offline mode.'})
    if runner is None and not api_key_present():
        return render({'status': 'unavailable', 'reason': 'The AI service is not configured.'})
    if (refused := limits.start()):
        return render({'status': 'unavailable', 'reason': refused})
    try:
        evidence = await asyncio.to_thread(snapshot, handle)
        result = await asyncio.wait_for(inspect(evidence, run=runner), timeout=load_settings().timeouts_seconds.narrative)
        return render(result)
    except Exception:
        return render({'status': 'unavailable', 'reason': 'The inspection could not be completed.'})
    finally:
        limits.finish()


def _download(result: RunResult, pdf: Path | None) -> str | None:
    """ The PDF under its readable name ({Fund_Name}_{Executive|Detailed}_Report_{YYYY-MM-DD}.pdf) for the
    download button; the run folder keeps report.pdf and report_executive.pdf """
    if pdf is None:
        return None
    fund = (result.facts or {}).get("fund", {})
    try:
        return str(download_copy(pdf, fund["fund_name"], date.fromisoformat(str(fund["as_of_date"]))))
    except (KeyError, TypeError, ValueError, OSError):
        return str(pdf)


async def start_review(question: str, price, factsheet, kid, peer_factsheets, json_files, offline: bool,
                       limits: AiLimits, on_step: Progress | None = None, out_root: Path = RUNS,
                       runner=run_review, reader=read_documents, benchmark_inputs: dict | None = None,
                       supporting_documents: list[str] | None = None, chart_evidence: dict | None = None) -> Outcome:
    """ "Run the review": JSON files run straight away; documents are read, checked by code, then run """
    price, factsheet, kid = map(_one, (price, factsheet, kid))
    peers = _many(peer_factsheets)
    supporting = _many(supporting_documents)
    json_files = [p for p in (json_files or []) if p]
    for path, allowed, what in ((price, PRICE_TYPES, "price file"), (factsheet, DOC_TYPES, "factsheet"),
                                (kid, DOC_TYPES, "KID or prospectus"),
                                *((p, DOC_TYPES, "peer factsheet") for p in peers),
                                *((p, DOC_TYPES, "supporting document") for p in supporting)):
        if (wrong := _wrong_type(path, allowed, what)):
            return Outcome(wrong)

    if json_files:                                         # Advanced route: pre-typed data, no reading step
        if not price:
            return Outcome("Please add the price file as well as the JSON files.")
        if (missing := missing_json(json_files)):           # complete JSON replaces the factsheet; partial does not
            return Outcome(f"**The JSON inputs are incomplete:** missing {', '.join(missing)}. Add them, or remove "
                           "the JSON files and add the fund factsheet so the agents can read it.")
        folder = Path(tempfile.mkdtemp(prefix="fund-review-"))
        try:
            prepare_inputs([price] + json_files, folder)
            if offline:
                return await _run_controller(folder, question, True, on_step, out_root, runner, chart_evidence=chart_evidence)
            if (refused := limits.start()):
                return Outcome(refused)
            try:
                return await _run_controller(folder, question, False, on_step, out_root, runner, chart_evidence=chart_evidence)
            finally:
                limits.finish()
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    if not (price and factsheet):
        return Outcome(NEED_FILES)
    if offline:
        return Outcome(NEEDS_AI)
    if (refused := limits.start()):
        return Outcome(refused)
    # One OpenAI trace for the whole review: the reading agents here and every agent the controller runs
    review_id = f"review-{uuid.uuid4().hex[:12]}"
    with trace("Fund performance review", group_id=review_id, metadata={"review": review_id},
               disabled=not api_key_present()):
        folder = Path(tempfile.mkdtemp(prefix="fund-review-"))
        try:
            if on_step:
                on_step(progress_line(*DOCUMENTS_STAGE))
            calls: list[dict] = []
            intake_started = time.monotonic()
            token = AI_CALLS.set(calls)             # the reading agents' calls count towards this review
            try:
                kwargs = {"supporting_documents": [Path(p) for p in supporting]} if supporting else {}
                intake = await reader(Path(factsheet), Path(kid) if kid else None, [Path(p) for p in peers], **kwargs)
            except Exception as e:                   # noqa: BLE001
                traceback.print_exc()
                if on_step:
                    on_step(f"✗ Step 1 of 5 · {DOCUMENTS_STAGE[1]} · failed "
                            f"({time.monotonic() - intake_started:.1f} s): documents could not be read "
                            f"({type(e).__name__}) · {completion_time()}")
                return Outcome(f"**Step 1 of 5 failed: the documents could not be read** ({type(e).__name__}). Check "
                               "they are PDF or Word files.")
            finally:
                AI_CALLS.reset(token)
            if on_step:
                on_step(f"✓ Step 1 of 5 · {DOCUMENTS_STAGE[1]} · done "
                        f"({time.monotonic() - intake_started:.1f} s; {len(calls)} AI call(s)) · {completion_time()}")
            intake = intake | {"ai_calls": calls}
            # No person checks the values: code checks each one against the documents and flags what it cannot confirm
            built = self_check(intake)
            if built.problems:
                failed = [f["message"] for f in intake.get("flags", []) if f.get("level") == "blocking"]
                why = (" The Extractor Agent could not read the documents (" + "; ".join(failed)[:300] + ")."
                       if failed else "")
                read = intake.get("text_chars") or {}
                if read:                     # what the agent was given: a wrong or image-only file shows up here
                    why += (" Documents read: " + "; ".join(
                        f"{name} ({chars:,} characters of text{', likely a scanned image or the wrong file' if chars < 500 else ''})"
                        for name, chars in read.items()) + ".")
                return Outcome("**The review could not run: these values were not found in the documents.**" + why
                               + "\n" + "\n".join(f"- {x}" for x in built.problems)
                               + "\n\nUpload the fund's factsheet (and its KID for the objective), or use the JSON files "
                                 "under Advanced.")
            write_inputs(built, folder)
            prepare_inputs([price], folder)
            return await _run_controller(folder, question, False, on_step, out_root, runner,
                                         intake=intake | {"rows": built.rows,
                                                          "intake_seconds": time.monotonic() - intake_started,
                                                          "benchmark_inputs": benchmark_inputs or {},
                                                          "flags": intake.get("flags", []) + built.flags},
                                         chart_evidence=chart_evidence)
        finally:
            limits.finish()
            shutil.rmtree(folder, ignore_errors=True)


def progress_history(history: list[str], line: str) -> list[str]:
    """ The steps so far: a step's outcome (✓ done, ↷ skipped, ✗ failed) replaces its "▶ running" line, wherever it
    is (web research runs alongside other steps, so its outcome comes after theirs) """
    key = line.lstrip("▶✓↷✗• ").split(" · ")[:2]
    if not line.startswith("▶"):
        for i in range(len(history) - 1, -1, -1):
            if history[i].startswith("▶") and history[i].lstrip("▶ ").split(" · ")[:2] == key:
                return history[:i] + [line] + history[i + 1:]
    return history + [line]


def progress_markdown(history: list[str], run_info: str = "") -> str:
    """ The progress area: every step so far, one per line, and the run ID, trace and AI calls when it ends """
    lines = [f"- {x}" for x in history]
    return "\n".join(lines + ([f"\n{run_info}"] if run_info else []))


async def with_progress(work: Callable[[Progress], Awaitable[Outcome]]):
    """ Run `work` and yield ("progress", message) as steps start, then ("done", outcome) """
    queue: asyncio.Queue[str] = asyncio.Queue()
    task = asyncio.create_task(work(queue.put_nowait))
    while not task.done():
        try:
            yield "progress", await asyncio.wait_for(queue.get(), timeout=0.5)
        except asyncio.TimeoutError:
            continue
    while not queue.empty():
        yield "progress", queue.get_nowait()
    yield "done", task.result()


# --- The real-fund demos (Stage 4B) ---------------------------------------------------------------------------------

QUICK, LIVE = "quick", "live"
DEMO_MODES = {QUICK: "Quick Demo · prevalidated inputs, no AI (seconds)",
              LIVE: "Live AI Demo · the agents read the documents (1–2 minutes; counts towards today's AI limit)"}
EVIDENCE_WORDS = {QUICK: ("Prevalidated inputs: figures typed from the documents and checked by code (the price "
                          "returns below match the factsheet). No AI is used, so every run gives the same result."),
                  LIVE: ("AI-extracted evidence: the Extractor and Mandate agents read the documents; code checks "
                         "every value, and figures read by AI are marked as such in the reports.")}
NO_DEMOS = ("The real-fund demos need their private data files, which are not on this server (they are kept out of "
            "the public repository). You can still download example input files (a made-up fund) under Help & "
            "methodology.")
UPLOAD_CARD = "Upload Your Own Fund\nYour own price file, factsheet and KID"
UPLOAD_HELP = ("<div class='fp-card fp-demo-info'><div class='fp-kicker'>Upload your own fund</div><p>Add the fund's "
               "price history and its factsheet below (a KID and peer factsheets are optional), then <b>Run Fund "
               "Review</b>. Public documents only. Each review runs in its own folder; your files and reports are not "
               "shared with other users.</p></div>")


def case_missing_html(demo: Demo) -> str:
    """ A real-fund case whose private files are not on this server: say so, never substitute made-up data """
    missing = "".join(f"<li>{escape(m)}</li>" for m in demo.missing())
    return (f"<div class='fp-card fp-demo-info'><div class='fp-kicker'>Not installed on this server</div>"
            f"<h3>{escape(demo.fund_name)}</h3><p>This test case needs its validated files (price data, factsheet, KID "
            f"and benchmark evidence), which are kept out of the public repository. Missing:</p><ul>{missing}</ul>"
            "<p>Nothing has been filled in and no made-up data is used instead. Choose another case, or upload your "
            "own fund's files.</p></div>")


def live_demo_allowed() -> bool:
    """ The Live AI Demo is offered only where AI runs are on: a key, a login on servers, not forced offline """
    return (bool(os.getenv("OPENAI_API_KEY")) and not ai_switched_off()
            and os.getenv(OFFLINE_ENV, "").strip().lower() not in ("1", "true", "yes"))


def demo_card(demo: Demo) -> str:
    return f"{demo.title}\n{demo.subtitle}"


def demo_inputs(demo: Demo, mode: str) -> dict:
    """ What goes into the upload boxes: the quick inputs (price + JSON) or the documents (price + PDFs) """
    if mode == LIVE:
        f = demo.live_files
        return {"price": str(f["price"]), "factsheet": str(f["factsheet"]),
                "kid": str(f["kid"]) if f["kid"] and f["kid"].is_file() else None,
                "peer": [str(p) for p in f["peers"] if p.is_file()] or None, "json": None}
    f = demo.quick_files
    return {"price": str(f["price"]), "factsheet": None, "kid": None, "peer": None, "json": [str(p) for p in f["json"]]}


def demo_info_html(demo: Demo, mode: str) -> str:
    """ The demo's card: fund, dates, evidence type, the return check, disclosures, sources and the notice """
    rows = "".join(
        f"<tr><td>{c.period.replace('y', ' year' + ('s' if c.period != '1y' else ''))}</td>"
        f"<td>{c.calculated:.2f}%</td><td>{c.published:.2f}%</td><td>{c.difference:+.2f} pp</td>"
        f"<td>{'✓ within' if c.ok else '✗ outside'} {c.tolerance_pp:.2f} pp</td></tr>"
        for c in return_checks(demo) if c.calculated is not None and c.published is not None)
    basis = next((c.basis for c in return_checks(demo) if c.period == "5y"), "")
    sources = "".join(f"<li><b>{escape(x['publisher'])}</b>, {escape(x['title'])} ({escape(str(x['date']))}): "
                      f"{escape(x['used'])}</li>" for x in demo.sources)
    notes = "".join(f"<li>{escape(x)}</li>" for x in demo.disclosures)
    missing_optional = demo.missing_optional() if mode == LIVE else []
    missing_notice = ("<p class='fp-evidence-type'><b>Optional files not loaded:</b> "
                      + escape(", ".join(missing_optional))
                      + ". Confirm the resulting peer and KID evidence before relying on comparisons.</p>"
                      if missing_optional else "")
    ticker = f" · {escape(demo.ticker)}" if demo.ticker else ""
    files = demo_inputs(demo, mode)
    documents = [Path(x).name for x in [files["price"], files["factsheet"], files["kid"], *(files["peer"] or []),
                                        *(files["json"] or [])] if x]
    return f"""<div class='fp-card fp-demo-info'>
<div class='fp-kicker'>{'Live AI Demo' if mode == LIVE else 'Quick Demo'} · {'made-up data' if demo.fallback else 'historical data'}</div>
<h3>{escape(demo.fund_name)}</h3>
<p>{escape(demo.share_class)} · ISIN {escape(demo.isin)}{ticker} · Benchmark: {escape(demo.benchmark)}<br/>
Peer: {escape(demo.peer)}<br/>Review date: {demo.review_date:%d %b %Y}</p>
<p><b>Documents loaded:</b> {escape(", ".join(documents))}</p>
{missing_notice}
<p class='fp-evidence-type'><b>{'AI-extracted evidence' if mode == LIVE else 'Prevalidated inputs'}.</b>
{escape(EVIDENCE_WORDS[mode].split(': ', 1)[1][:1].upper() + EVIDENCE_WORDS[mode].split(': ', 1)[1][1:])}</p>
<details><summary>Return check: fund price returns vs the factsheet ({escape(basis)})</summary>
<table class='fp-table'><tr><th>Period</th><th>From prices</th><th>Factsheet</th><th>Difference</th><th>Check</th></tr>
{rows}</table></details>
<details><summary>Disclosures</summary><ul>{notes}</ul></details>
<details><summary>Sources</summary><ul>{sources}</ul></details>
<p class='fp-help'>{escape(demo.notice)}</p></div>"""


def demo_banner(price, json_files, picked: str | None, mode: str) -> dict | None:
    """ What the results say about a demo run: which demo, and whether its evidence was prevalidated or read by AI """
    if (demo := matching_demo(price, json_files)):
        return {"label": "Quick Demo", "fund": demo.fund_name, "evidence": EVIDENCE_WORDS[QUICK], "notice": demo.notice}
    demo = find_demo(picked) if picked else None
    if demo and mode == LIVE and demo.live_files["price"].is_file() and _one(price) and \
            Path(_one(price)).read_bytes() == demo.live_files["price"].read_bytes():
        return {"label": "Live AI Demo", "fund": demo.fund_name, "evidence": EVIDENCE_WORDS[LIVE], "notice": demo.notice}
    return None


def demo_tag(price, json_files, picked: str | None, mode: str) -> str:
    """ The same as one Markdown line, for the plain-text summary """
    b = demo_banner(price, json_files, picked, mode)
    return f"**{b['label']}: {b['fund']}.** {b['evidence']}" if b else ""


def on_demo(demo_id, mode):
    """ Fill the upload boxes with the case's inputs for this mode, and show its card. Your own fund, or a real
    case whose files are not installed, empties the boxes (nothing is substituted) """
    if demo_id == UPLOAD_OWN:
        return (None, None, None, None, None, gr.update(), UPLOAD_HELP)
    demo = find_demo(demo_id) if demo_id else None
    if demo is None:
        return (gr.update(),) * 6 + ("",)
    if not demo.available:
        return (None, None, None, None, None, gr.update(), case_missing_html(demo))
    mode = mode if mode == LIVE and live_demo_allowed() else QUICK
    d = demo_inputs(demo, mode)
    return (d["price"], d["factsheet"], d["kid"], d["peer"], d["json"], gr.update(open=bool(d["json"] or d["kid"])),
            demo_info_html(demo, mode))


# --- The page -------------------------------------------------------------------------------------------------------

def demo_files() -> dict[str, list[str] | str]:
    return {"price": str(DEMO / "prices.csv"), "factsheet": str(DEMO / "factsheet.pdf"),
            "peer": str(DEMO / "peer_factsheet.pdf"),
            "json": [str(DEMO / n) for n in ("fund_profile.json", "factsheet_performance.json", "peer.json")]}


def example_zip() -> str:
    """ The demo files in one zip, for "Download example files" """
    path = Path(tempfile.gettempdir()) / "fund_review_example_files.zip"
    with zipfile.ZipFile(path, "w") as z:
        for p in sorted(DEMO.iterdir()):
            if p.is_file():
                z.write(p, f"example_files/{p.name}")
    return str(path)


NAVY_TEXT, BLUE, BLUE_DARK, BORDER, MUTED = NAVY, "#3d6098", "#2f4c7a", "#dde3ea", "#5b6878"
ICONS = {"overall": "◎", "performance": "↗", "fees_value": "£", "custom": "?"}

CSS = f"""
.gradio-container {{ max-width: 1040px !important; margin: 0 auto !important; font-size: 15.5px;
  font-variant-numeric: tabular-nums; }}
.fp-header h1 {{ color: {NAVY_TEXT}; font-size: 27px; font-weight: 600; margin: 8px 0 2px 0; }}
.fp-header p {{ color: {MUTED}; font-size: 15px; margin: 0 0 6px 0; }}
.fp-section-title h2, .fp-section-title {{ color: {NAVY_TEXT}; font-size: 18px; font-weight: 600; margin: 14px 0 2px 0; }}
.fp-help, .fp-help p {{ color: {MUTED}; font-size: 13.5px; }}
.fp-notice {{ background: #f6f8fb; border: 1px solid {BORDER}; border-radius: 10px; padding: 10px 14px;
  font-size: 13.5px; color: #3c4857; }}
.fp-progress {{ font-weight: 500; color: {NAVY_TEXT}; }}
.fp-ok {{ color: #2e6b3a; font-size: 13.5px; }}
.fp-bad {{ color: #a33a2f; font-size: 13.5px; font-weight: 500; }}

/* What would you like to analyse: radio buttons drawn as cards (still radio inputs, so keyboard accessible) */
.fp-cards .wrap {{ display: grid !important; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }}
.fp-demo-cards .wrap {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
.fp-demo-info {{ margin-top: 10px; }} .fp-demo-info h3 {{ margin: 2px 0 4px 0; }}
.fp-demo-info p {{ margin: 4px 0; font-size: 14px; }} .fp-demo-info summary {{ cursor: pointer; color: {NAVY_TEXT}; font-weight: 600; margin-top: 6px; }}
.fp-demo-banner {{ background: #eef3fa; border: 1px solid {BORDER}; border-left: 4px solid {BLUE}; border-radius: 8px;
  padding: 10px 14px; margin-bottom: 10px; font-size: 14px; }}
.fp-evidence-type {{ background: #f6f8fb; border-left: 3px solid {BLUE}; padding: 6px 10px; border-radius: 4px; }}
.fp-cards label {{ display: flex !important; align-items: flex-start; gap: 10px; padding: 14px 16px !important;
  border: 1px solid {BORDER} !important; border-radius: 12px !important; background: #fff !important;
  box-shadow: none !important; cursor: pointer; min-height: 72px; }}
.fp-cards label span {{ white-space: pre-line; font-size: 13.5px; color: {MUTED}; line-height: 1.45; }}
.fp-cards label span::first-line {{ font-size: 15.5px; font-weight: 600; color: {NAVY_TEXT}; }}
.fp-cards label.selected, .fp-cards label:has(input:checked) {{ border-color: {BLUE} !important;
  background: #eef3fa !important; box-shadow: 0 0 0 1px {BLUE} inset !important; }}
.fp-cards label:focus-within {{ outline: 2px solid {BLUE}; outline-offset: 2px; }}
.fp-cards input[type=radio] {{ margin-top: 3px; accent-color: {BLUE}; }}

/* Report audience: a two-option segmented control */
.fp-segmented .wrap {{ display: inline-flex !important; flex-wrap: nowrap !important; gap: 0 !important; border: 1px solid {BORDER};
  border-radius: 10px; overflow: hidden; background: #fff; }}
.fp-segmented label {{ border: none !important; border-radius: 0 !important; padding: 8px 18px !important;
  background: #fff !important; box-shadow: none !important; margin: 0 !important; font-weight: 500; }}
.fp-segmented label + label {{ border-left: 1px solid {BORDER} !important; }}
.fp-segmented label.selected, .fp-segmented label:has(input:checked) {{ background: #eef3fa !important;
  color: {BLUE_DARK} !important; }}
.fp-segmented label:focus-within {{ outline: 2px solid {BLUE}; outline-offset: -2px; }}
.fp-segmented input[type=radio] {{ accent-color: {BLUE}; }}

.fp-run button, button.fp-run {{ width: 100%; font-size: 16px !important; font-weight: 600 !important;
  padding: 12px !important; }}
/* Fund chat */
#fund-chat {{ gap: 12px; }}
.fp-chat-header {{ border-radius: 16px; padding: 18px 22px; background: #eaf2f7;
  border: 1px solid #c6dade; color: #173444; overflow-wrap: anywhere; }}
.fp-chat-header p {{ margin: 0 0 5px; font-size: 11px; font-weight: 700; letter-spacing: .09em; color: #32616b; }}
.fp-chat-header h2 {{ margin: 0 0 6px; font-size: clamp(19px, 3vw, 25px); line-height: 1.2; }}
.fp-chat-header div {{ font-size: 13px; }}
#fp-chat-thread .message.bot {{ max-width: min(100%, 720px); width: 100%; border-color: #d2e0e4; }}
#fp-chat-thread .message {{ overflow-wrap: anywhere; }}
.fp-chat-metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(130px, 100%), 1fr));
  gap: 8px; margin: 0 0 8px; }}
.fp-chat-metric {{ display: flex; flex-direction: column; padding: 12px; border-radius: 10px; background: #eef5f5;
  color: #173444; border-top: 2px solid #83aaa9; min-width: 0; }}
.fp-chat-metric span {{ font-size: 12px; color: #375861; }}
.fp-chat-metric strong {{ font-size: 20px; line-height: 1.3; }}
.fp-chat-caption {{ font-size: 12.5px !important; }}
.fp-chat-data {{ margin: 12px 0; overflow-x: auto; }}
.fp-chat-data table {{ width: 100%; }}
.fp-chat-data th:last-child, .fp-chat-data td:last-child {{ text-align: right; }}
.fp-chat-allocation {{ display: grid; grid-template-columns: 1fr max-content; gap: 3px 9px; margin: 7px 0; }}
.fp-chat-allocation progress {{ grid-column: 1 / -1; width: 100%; height: 8px; appearance: none;
  overflow: hidden; border: 0; border-radius: 5px; background: #dce9e9; }}
.fp-chat-allocation progress::-webkit-progress-bar {{ background: #dce9e9; }}
.fp-chat-allocation progress::-webkit-progress-value {{ background: #34746f; }}
.fp-chat-allocation progress::-moz-progress-bar {{ background: #34746f; }}
.fp-chat-brief {{ display: grid; gap: 2px; margin-bottom: 10px; padding: 10px 12px; border-left: 3px solid #34746f; }}
.fp-chat-brief span {{ font-size: 11px; letter-spacing: .08em; font-weight: 700; }}
.fp-chat-brief small, .fp-chat-story div {{ font-size: 12px; }}
.fp-chat-story {{ margin: 8px 0; padding: 10px 12px; border-inline-start: 2px solid #a9c7c4; }}
#fp-chat-thread .fp-chat-story h4 {{ margin: 3px 0; font-size: 15px; }}
#fp-chat-thread .fp-chat-story p {{ margin: 4px 0 0; }}
.fp-chat-sources summary {{ cursor: pointer; font-weight: 600; }}
.fp-chat-controls {{ gap: 8px; }}
.fp-chat-composer {{ align-items: stretch !important; gap: 8px; flex-wrap: nowrap !important; }}
.fp-chat-composer button {{ align-self: stretch; }}
#fp-chat-starters {{ font-size: 13px; }}
@media (max-width: 560px) {{
  .fp-chat-header {{ padding: 14px; }}
  .fp-chat-metrics {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  .fp-chat-metric:last-child:nth-child(odd) {{ grid-column: 1 / -1; }}
  .fp-chat-metric {{ padding: 8px; }}
  #fp-chat-thread {{ height: 46dvh !important; }}
  .fp-chat-composer {{ position: sticky; bottom: 0; z-index: 2; background: var(--body-background-fill); }}
  .fp-chat-metric strong {{ font-size: 17px; }}
  #fp-chat-thread .message.bot {{ padding-inline: 9px; }}
}}

/* Results dashboard (stage 2) */
.fp-dashboard {{ display: flex; flex-direction: column; gap: 14px; color: #1d2733; font-size: 15px; line-height: 1.5; }}
.fp-dashboard h2 {{ color: {NAVY_TEXT}; font-size: 22px; font-weight: 600; margin: 0; }}
.fp-dashboard h3 {{ color: {NAVY_TEXT}; font-size: 17px; font-weight: 600; margin: 0 0 8px 0; }}
.fp-dashboard h4 {{ color: {NAVY_TEXT}; font-size: 15px; font-weight: 600; margin: 14px 0 6px 0; }}
.fp-dashboard p {{ margin: 4px 0; }}
.fp-dashboard ul {{ margin: 4px 0 4px 18px; padding: 0; }}
.fp-dashboard li {{ margin: 3px 0; }}
.fp-view, .fp-muted {{ color: {MUTED}; font-size: 13.5px; }}
.fp-card, .fp-result-head, .fp-details {{ background: #fff; border: 1px solid {BORDER}; border-radius: 12px;
  padding: 16px 18px; }}
.fp-fund p {{ color: {MUTED}; font-size: 14px; }}
.fp-status-row {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 12px; }}
.fp-status {{ border: 1px solid {BORDER}; border-left: 5px solid; border-radius: 10px; padding: 10px 14px; }}
.fp-kicker {{ color: {MUTED}; font-size: 12.5px; font-weight: 500; text-transform: uppercase; letter-spacing: .03em; }}
.fp-status-main {{ font-size: 20px; font-weight: 600; margin: 2px 0; }}
.fp-status-sub {{ color: #3c4857; font-size: 13.5px; }}
.fp-conclusion {{ font-size: 15.5px; }}
.fp-answer {{ border-top: 3px solid {BLUE}; }}
.fp-question {{ color: {MUTED}; font-size: 14px; white-space: pre-wrap; overflow-wrap: anywhere; }}
.fp-verdict {{ color: {NAVY_TEXT}; font-size: 21px; font-weight: 650; }}
.fp-dashboard {{ overflow-wrap: anywhere; }}
.fp-research-item {{ border-top: 1px solid #e6ebf0; padding: 12px 0; }}
.fp-research-item:first-of-type {{ border-top: 0; }}
.fp-research-item a {{ color: {BLUE_DARK}; text-decoration: underline; }}
.fp-rating-why .fp-details {{ padding: 8px 10px; margin-top: 8px; }}
.fp-rating-why .fp-details summary {{ font-size: 13px; }}
.fp-allocation {{ margin: 12px 0; }}
.fp-allocation-label {{ display: flex; justify-content: space-between; gap: 12px; }}
.fp-allocation-track {{ height: 8px; background: #edf1f5; border-radius: 4px; overflow: hidden; }}
.fp-allocation-fill {{ height: 100%; background: {BLUE}; border-radius: 4px; }}
.fp-concern-title, .fp-group {{ font-weight: 600; color: {NAVY_TEXT}; margin-top: 10px !important; }}
.fp-metrics {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }}
.fp-metric {{ background: #fff; border: 1px solid {BORDER}; border-radius: 12px; padding: 14px 16px; }}
.fp-metric-label {{ color: {MUTED}; font-size: 13.5px; font-weight: 500; }}
.fp-metric-value {{ color: {NAVY_TEXT}; font-size: 24px; font-weight: 600; margin: 4px 0; }}
.fp-metric-value.fp-na {{ color: {MUTED}; font-size: 18px; }}
.fp-metric-meta {{ color: #3c4857; font-size: 13.5px; }}
.fp-metric-source {{ color: {MUTED}; font-size: 12.5px; margin-top: 6px; }}
.fp-attention {{ border-left: 5px solid #b7791f; background: #fffaf0; }}
.fp-rating {{ display: grid; grid-template-columns: minmax(150px, 1.1fr) auto 3fr; gap: 12px; align-items: start;
  padding: 10px 0; border-top: 1px solid #eef1f5; }}
.fp-rating:first-of-type {{ border-top: none; }}
.fp-rating-name span {{ display: block; color: {MUTED}; font-size: 13px; }}
.fp-chip {{ display: inline-block; color: #fff; font-size: 13px; font-weight: 600; border-radius: 999px;
  padding: 3px 12px; white-space: nowrap; }}
.fp-sub {{ color: #3c4857; font-size: 13.5px; }}
.fp-details summary {{ cursor: pointer; color: {NAVY_TEXT}; font-weight: 600; font-size: 16px; }}
.fp-details summary:focus-visible {{ outline: 2px solid {BLUE}; outline-offset: 3px; }}
.fp-details-body {{ margin-top: 8px; }}
.fp-table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
.fp-table th {{ background: #f1f4f8; color: {NAVY_TEXT}; font-weight: 600; text-align: right; padding: 6px 8px; }}
.fp-table td {{ text-align: right; padding: 6px 8px; border-top: 1px solid #eef1f5; }}
.fp-table .l {{ text-align: left; }}
.fp-table .src {{ color: {MUTED}; font-size: 12.5px; }}
.fp-total td {{ font-weight: 600; background: #f8fafc; }}
.fp-scroll {{ overflow-x: auto; }}
.fp-scroll .fp-table {{ min-width: 600px; }}
.fp-dashboard table, .fp-dashboard th, .fp-dashboard td {{ border-left: none !important; border-right: none !important;
  border-bottom: none !important; }}
.fp-dashboard table {{ border-top: none !important; }}

/* Stage 7: compact rating comparison and independent assurance inspection */
.fp-ai-rating-table th, .fp-ai-rating-table td {{ text-align: left !important; vertical-align: top; }}
.fp-ai-rating-table td:first-child {{ width: 38%; }}
.fp-ai-rating-table p {{ margin: 3px 0; }}
.fp-governance-note {{ margin: 12px 0; border-left: 4px solid {BLUE}; background: #eef3fa;
  padding: 10px 12px; border-radius: 5px; font-size: 14px; }}
.fp-assurance {{ font-size: 14px; color: #1d2733; line-height: 1.5; }}
.fp-assurance h3 {{ color: {NAVY_TEXT}; font-size: 18px; margin: 12px 0; }}
.fp-assurance h4 {{ color: {NAVY_TEXT}; font-size: 15px; margin: 18px 0 7px; }}
.fp-assurance p {{ margin: 5px 0; }}
.fp-assurance-overview {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
.fp-assurance-overview > div {{ border: 1px solid {BORDER}; border-radius: 10px; background: #fff;
  padding: 12px 14px; }}
.fp-assurance-overview strong {{ font-size: 19px; color: {NAVY_TEXT}; }}
.fp-assurance-label {{ color: {MUTED}; font-weight: 600; font-size: 12px; text-transform: uppercase; }}
.fp-assurance-muted {{ color: {MUTED}; font-size: 12.5px; }}
.fp-assurance-signoff {{ background: #eef3fa; border-left: 4px solid {BLUE}; padding: 10px 12px; }}
.fp-assurance-scroll {{ overflow-x: auto; }}
.fp-assurance-table {{ border-collapse: collapse; width: 100%; min-width: 580px; font-size: 13px; }}
.fp-assurance-table th {{ background: #eef3fa; color: {NAVY_TEXT}; text-align: left; font-weight: 600; }}
.fp-assurance-table th, .fp-assurance-table td {{ border-bottom: 1px solid #e6ebf0; padding: 9px 10px; vertical-align: top; }}
.fp-assurance-table td:last-child {{ min-width: 230px; }}
.fp-assurance-actions {{ padding-left: 22px; }}
.fp-assurance-actions li {{ padding: 6px 0; }}

.fp-tech, .fp-small {{ font-size: 13.5px; }}
.fp-download button, button.fp-download {{ max-width: 320px; }}
@media (max-width: 760px) {{
  .fp-assurance-overview {{ grid-template-columns: 1fr; }}
  .fp-cards .wrap {{ grid-template-columns: 1fr; }}
  .fp-header h1 {{ font-size: 24px; }}
  .fp-status-row, .fp-metrics {{ grid-template-columns: 1fr; }}
  .fp-rating {{ grid-template-columns: 1fr auto; }}
  .fp-rating-why {{ grid-column: 1 / -1; }}
}}
"""


def theme() -> gr.themes.Base:
    """ Light neutral background, navy text, a muted blue for actions and selections; Inter if the browser can load
    it, else the system's sans-serif font """
    return gr.themes.Default(
        primary_hue=gr.themes.colors.blue, neutral_hue=gr.themes.colors.slate, radius_size=gr.themes.sizes.radius_lg,
        font=[gr.themes.GoogleFont("Inter"), "ui-sans-serif", "system-ui", "-apple-system", "Segoe UI", "Roboto",
              "Helvetica Neue", "Arial", "sans-serif"],
    ).set(
        body_background_fill="#f7f8fa", body_text_color="#1d2733", block_border_color=BORDER, block_shadow="none",
        button_primary_background_fill=BLUE, button_primary_background_fill_hover=BLUE_DARK,
        button_primary_text_color="#ffffff", button_secondary_background_fill="#ffffff",
        button_secondary_border_color=BORDER, button_secondary_text_color=BLUE_DARK,
        checkbox_label_background_fill_selected="#eef3fa", input_border_color_focus=BLUE,
    )


DETAILED_LABEL = "Detailed Report (PDF)"
EXECUTIVE_LABEL = "Executive Report (PDF)"


def download_buttons(data: dict, audience: str) -> tuple[dict, dict]:
    """ (Detailed, Executive) button updates: Investment Analyst gets the Detailed Report as the primary download,
    Management the Executive Report. An Executive Report that could not fit is hidden (the run's warning says why) """
    analyst = audience != "management"
    executive = data.get("executive_pdf")
    return (gr.update(value=data.get("pdf"), variant="primary" if analyst or not executive else "secondary",
                      visible=bool(data.get("pdf"))),
            gr.update(value=executive, variant="secondary" if analyst else "primary", visible=bool(executive)))


def _card(value: str) -> str:
    title, subtitle, _ = REVIEW_TYPES[value]
    return f"{ICONS[value]}  {title}\n{subtitle}"


def build_ui(limits: AiLimits | None = None) -> gr.Blocks:
    from fund_performance.attachments import (BENCHMARK, CONFIRM, DEMO_INPUT, FACTSHEET, KID, PEER, PRICE, ROLES,
                                              add_files, apply_roles, engine_inputs, reconcile_roles, remove_attachment,
                                              rows, select_type,
                                              supporting_inputs, validate)
    limits = limits or AiLimits(load_settings().web)
    web_settings = load_settings().web
    cleanup = (web_settings.cache_cleanup_minutes * 60, int(web_settings.keep_runs_hours * 3600))
    with gr.Blocks(title="Fund Performance Review", delete_cache=cleanup) as ui:
        gr.HTML("<div class='fp-header'><h1>Fund Performance Review</h1>"
                "<p>Ask a question about a fund and review the evidence.</p></div>")
        gr.HTML(f"<div class='fp-notice' role='note'>{PUBLIC_DATA_HTML}</div>")
        from fund_performance.chatbot import REPORTING_MODE, CHAT_MODE, OVERSIGHT_QUESTIONS
        from fund_performance.chat_views import VIEW_QUESTIONS, fund_header
        application_mode = gr.Radio([REPORTING_MODE, CHAT_MODE], value=REPORTING_MODE, label='Application mode')
        review_type = gr.Radio([(_card(v), v) for v in REVIEW_TYPES], value=DEFAULT_REVIEW, show_label=False,
                               container=False, elem_classes="fp-cards", label="Question type")
        review_help = gr.Markdown(REVIEW_HELP, elem_classes="fp-help")
        with gr.Row():
            question = gr.Textbox(label="Review question", value=UI_QUESTION, lines=2, scale=8)
            add = gr.Button("+ Add", scale=1)
        with gr.Column(visible=False) as add_menu:
            upload = gr.UploadButton("Upload your own files", file_count="multiple", file_types=PRICE_TYPES + DOC_TYPES,
                                     type="filepath")
            gr.Markdown("Files upload first, then are checked. Please keep this page open while processing completes.")
            cases = selectable_cases()
            demo_choice = gr.Dropdown([(demo_card(d), d.id) for d in cases], label="Use a test case", value=None)
        upload_status = gr.Markdown()
        entries = gr.State([])
        upload_busy = gr.State(False)
        demo_state = gr.State(None)
        mode_state = gr.State(QUICK)
        assurance_state = gr.State(None)
        attachments = gr.Dataframe(headers=["ID", "File", "Type", "Notes", "Document date"], datatype=["str"] * 5,
                                   value=[], type="array", interactive=True, row_count=0,
                                   column_count=(5, "fixed"), label="Attachments")
        gr.Markdown("Choose a type for each file below. Use **Remove** beside a file, or **Clear all attachments**. "
                    "Confirm ambiguous files before running.")
        clear_attachments = gr.Button("Clear all attachments", size="sm")
        with gr.Column() as type_selectors:
            pass
        with gr.Column(visible=False) as benchmark_fields:
            gr.Markdown("For a separate benchmark series, confirm its name, currency and pricing time. For benchmark documents, "
                        "enter each document's publication or as-at date in its row as YYYY-MM-DD for source checks.")
            benchmark_name = gr.Textbox(label="Benchmark name")
            benchmark_currency = gr.Textbox(label="Benchmark currency (three-letter code)")
            benchmark_pricing = gr.Dropdown([('Noon', 'midday'), ('Market close', 'market_close')],
                                            label="Benchmark series pricing time", value=None)
            benchmark_confirmed = gr.Checkbox(label="I confirm the benchmark series name, currency and pricing time")
        case_info = gr.Markdown()
        attachment_status = gr.Markdown()
        run = gr.Button("Run Fund Review", variant="primary", interactive=False, elem_classes="fp-run")
        with gr.Accordion("Help & methodology", open=False) as reporting_help:
            gr.Markdown("Upload the fund price history and factsheet. A KID and peer factsheets are optional. "
                        "The synthetic case uses prevalidated inputs. All four quantitative scorecard ratings are always calculated.")
            gr.HTML(how_it_works_html())
        with gr.Column() as report_output:
            message = gr.Markdown()
            with gr.Accordion('View processing details', open=False):
                progress = gr.Markdown(elem_classes="fp-progress")
            with gr.Column(visible=False, elem_id='fund-review-results') as results:
                with gr.Tabs():
                    with gr.Tab("Overview"):
                        overview = gr.HTML()
                    with gr.Tab("Performance & Risk"):
                        performance = gr.HTML()
                    with gr.Tab("Portfolio & Research"):
                        portfolio = gr.HTML()
                    with gr.Tab("Evidence & Actions"):
                        evidence = gr.HTML()
                with gr.Row():
                    executive_pdf = gr.DownloadButton(EXECUTIVE_LABEL, variant="primary", elem_classes="fp-download")
                    pdf = gr.DownloadButton(DETAILED_LABEL, variant="secondary", elem_classes="fp-download")
                gr.Markdown('Optional: **Inspect Report** makes one additional AI call and counts toward the daily AI limit. '
                            'It is available when AI runs are enabled and configured. The result is an uncalibrated AI '
                            'review; a human remains responsible for sign-off.')
                inspect_button = gr.Button('Inspect Report', interactive=False)
                assurance_view = gr.HTML()
                with gr.Accordion("Technical details", open=False):
                    technical = gr.HTML()
                    log = gr.File(label="Run log (log.json)", interactive=False)
                    plain = gr.Markdown()

        with gr.Column(visible=False, elem_id='fund-chat') as chat_panel:
            chat_state = gr.State(None, time_to_live=cleanup[1])
            chat_heading = gr.HTML(fund_header(), container=False)
            with gr.Row(elem_classes='fp-chat-controls'):
                prepare_chat = gr.Button('Prepare evidence / refresh research', variant='primary', size='sm', min_width=185)
                clear_chat = gr.Button('New conversation', size='sm', min_width=115)
            with gr.Accordion('Prepared evidence and research coverage', open=False) as chat_evidence:
                chat_summary = gr.Markdown('Add fund documents or select a test case, then prepare the evidence.')
            conversation = gr.Chatbot(label='Fund conversation', height='min(62vh, 700px)', min_height=310,
                                      sanitize_html=True, elem_id='fp-chat-thread',
                                      placeholder='<strong>What would you like to know about this fund?</strong>'
                                                  '<p>Try the overview, a benchmark comparison or the weekly market brief.</p>')
            with gr.Row(elem_classes='fp-chat-composer'):
                chat_question = gr.Textbox(label='Ask about this fund', show_label=False, lines=1, max_lines=4,
                                           interactive=False, scale=8, placeholder='Ask about this fund')
                chat_send = gr.Button('Send', interactive=False, variant='primary', scale=1, min_width=70)
            chat_status = gr.Markdown()
            gr.Examples(examples=[[question] for question in VIEW_QUESTIONS + OVERSIGHT_QUESTIONS],
                        inputs=chat_question, label='Suggested questions',
                        example_labels=['Fund overview', 'Benchmark', 'Weekly news', 'Holdings',
                                        'Mandate delivery', 'Evidence gaps', 'Challenge', 'Timing and fees', 'Before sign-off'],
                        cache_examples=False, api_visibility='private', elem_id='fp-chat-starters')

        def benchmark_details(selected, name, currency, confirmed, pricing):
            files = [e for e in selected if e['role'] == BENCHMARK]
            series = [e['path'] for e in files if Path(e['path']).suffix.lower() in PRICE_TYPES]
            docs = [{'path': e['path'], 'date': e.get('document_date', '')} for e in files
                    if Path(e['path']).suffix.lower() in DOC_TYPES]
            problems = []
            if series and (not confirmed or not (name or '').strip() or not re.fullmatch(r'[A-Za-z]{3}', (currency or '').strip())
                           or pricing not in ('midday', 'market_close')):
                problems.append("Confirm the benchmark series name, three-letter currency and pricing time.")
            for doc in docs:
                try:
                    date.fromisoformat(doc['date'])
                except ValueError:
                    problems.append(f"Enter {Path(doc['path']).name}'s document date as YYYY-MM-DD in its row.")
            return {'series': series[0] if series else None, 'documents': docs, 'name': name,
                    'currency': currency, 'confirmed': confirmed, 'pricing_point': pricing}, problems

        def update_status(q, state, table, demo_id, name='', currency='', confirmed=False, pricing=None, busy=False):
            if busy:
                return "Files are being processed. Please wait.", gr.update(interactive=False)
            selected, error = apply_roles(state or [], table)
            demo = find_demo(demo_id) if demo_id else None
            synthetic = bool(demo and demo.fallback)
            issues = ([error] if error else validate(q, selected, synthetic))
            if not error:
                _, meta_issues = benchmark_details(selected, name, currency, confirmed, pricing)
                issues += meta_issues
            if synthetic and not issues:
                p, _, _, _, j = engine_inputs(selected)
                if not uses_demo_files(p, j):
                    issues.append("The synthetic demo inputs have changed; reload the test case.")
            if not synthetic and not live_demo_allowed():
                issues.append("Live AI is unavailable in this environment. The synthetic demo is still available.")
            info = "\n".join(f"- {x}" for x in issues) if issues else "Files ready. KID and peer factsheets are optional."
            return info, gr.update(interactive=not issues)

        def upload_files(paths, state, table):
            """Stream immediate feedback, then inspect files; keep existing state on unexpected failures."""
            yield (gr.skip(), gr.update(interactive=False), gr.skip(), gr.update(interactive=False),
                   gr.update(interactive=False), gr.update(interactive=False), gr.update(interactive=False),
                   gr.update(visible=False), "Processing uploaded files…", gr.update(interactive=False), True)
            processed = False
            try:
                existing, error = reconcile_roles(state or [], table)
                if error:
                    existing = list(state or [])
                updated = add_files(existing, paths)
                failed = sum(bool(e.get('issue')) and ('could not' in e['issue'].lower())
                             for e in updated[len(existing):])
                message = (f"Processed {len(updated) - len(existing)} file(s) in this upload. "
                           f"{len(updated)} attachment(s) in total.")
                if failed:
                    message += f" {failed} could not be read; remove or replace them."
                if error:
                    message += " Some table edits could not be applied; please check the types."
                result = updated, rows(updated), None, message
                processed = True
            except Exception:
                traceback.print_exc()
                result = list(state or []), rows(state or []), gr.skip(), "Files could not be processed. Existing attachments were kept; please try again."
            current, table_rows, demo, message = result
            yield (current, gr.update(value=table_rows, interactive=True), demo, gr.update(interactive=True),
                   gr.update(interactive=True), gr.update(value=None, interactive=True) if processed else gr.update(interactive=True),
                   gr.update(interactive=True),
                   gr.update(visible=True), message, gr.update(interactive=False), False)

        def clear_files():
            return [], [], None, QUICK, gr.update(value=None), "All attachments removed.", ""

        def choose_case(demo_id):
            if not demo_id:
                return gr.skip(), gr.skip(), gr.skip(), gr.skip(), "Choose a test case."
            demo = find_demo(demo_id) if demo_id else None
            if not demo:
                return [], [], None, QUICK, "Choose a test case."
            mode = QUICK if demo.fallback else LIVE
            files = demo.quick_files if demo.fallback else demo.live_files
            wanted = [files['price']]
            if demo.fallback:
                wanted += files['json']
            else:
                wanted += [files['factsheet']]  # optional KID and peer PDFs must not block the main fund
            missing = [str(p.relative_to(demo.folder)) for p in wanted if not p.is_file()]
            if missing:
                return [], [], None, mode, f"{demo.title} is unavailable: " + ", ".join(missing)
            if mode == LIVE and not live_demo_allowed():
                return [], [], None, mode, f"{demo.title} requires Live AI, which is unavailable here."
            d = demo_inputs(demo, mode)
            items = [(d['price'], PRICE), (d['factsheet'], FACTSHEET), (d['kid'], KID)]
            items += [(p, PEER) for p in d['peer'] or []] + [(p, DEMO_INPUT) for p in d['json'] or []]
            state = [{'id': str(i), 'path': p, 'role': role, 'issue': ''}
                     for i, (p, role) in enumerate((x for x in items if x[0]), start=1)]
            optional = demo.missing_optional() if mode == LIVE else []
            note = (" Optional documents not found: " + ", ".join(optional)
                    + ". The review can run without them; verify any missing peer or KID evidence."
                    if optional else "")
            return state, rows(state), demo_id, mode, f"{demo.title} loaded." + note

        async def on_run(q, state, table, demo_id, mode, name='', currency='', confirmed=False, pricing=None,
                         ):
            selected, error = apply_roles(state or [], table)
            demo = find_demo(demo_id) if demo_id else None
            synthetic = bool(demo and demo.fallback)
            issues = [error] if error else validate(q, selected, synthetic)
            benchmark, meta_issues = benchmark_details(selected, name, currency, confirmed, pricing)
            issues += meta_issues
            if synthetic and not issues:
                price, _, _, _, jsons = engine_inputs(selected)
                if not uses_demo_files(price, jsons):
                    issues.append("The synthetic demo inputs have changed; reload the test case.")
            if issues:
                yield "", "\n".join(f"- {x}" for x in issues), gr.update(visible=False), "", "", "", "", gr.update(value=None), gr.update(value=None), "", None, "", None, "", gr.update(interactive=False)
                return
            price, factsheet, kid, peer, jsons = engine_inputs(selected)
            supporting = supporting_inputs(selected)
            offline = run_offline(price, jsons)
            history = []
            yield "Starting…", "Preparing your review…", gr.update(visible=False), "", "", "", "", gr.update(value=None), gr.update(value=None), "", None, "", None, "", gr.update(interactive=False)
            def work(say):
                kwargs = {}
                if benchmark['series'] or benchmark['documents']:
                    kwargs['benchmark_inputs'] = benchmark
                if supporting:
                    kwargs['supporting_documents'] = supporting
                return start_review(q, price, factsheet, kid, peer, jsons, offline, limits, say, **kwargs)
            async for kind, item in with_progress(work):
                if kind == "progress":
                    history = progress_history(history, item)
                    yield (progress_markdown(history), item) + (gr.update(),) * 13
                elif item.data is None:
                    yield progress_markdown(history), item.message, gr.update(visible=False), "", "", "", "", gr.update(value=None), gr.update(value=None), "", None, "", None, "", gr.update(interactive=False)
                else:
                    banner = demo_banner(price, jsons, demo_id, mode)
                    data = item.data | {"pdf": item.pdf, "executive_pdf": item.executive}
                    if banner:
                        data['demo'] = banner
                    if not synthetic:
                        data['attachment_limitations'] = (["No KID was supplied; the objective is taken from the supplied factsheet where available."] if not kid else []) + (
                            ["No peer factsheet was uploaded; approved peers are used only when available."] if not peer else [])
                    detailed, executive = download_buttons(data, "analyst")
                    tech = technical_html(data) + (f"<p>{escape(item.run_info)}</p>" if item.run_info else "")
                    sections = dashboard_sections(data)
                    views = ["<div class='fp-dashboard'>" + sections[k] + "</div>"
                             for k in ("overview", "performance", "portfolio", "evidence")]
                    yield (progress_markdown(history), "Review complete — preliminary results ready for analyst review.", gr.update(visible=True), *views,
                           executive, detailed, tech, item.log, item.message, item.assurance_handle, "",
                           gr.update(interactive=bool(item.assurance_handle) and live_demo_allowed()))

        private = {"api_visibility": "private"}
        def choose_application_mode(value):
            reporting = value == REPORTING_MODE
            return ([gr.update(visible=reporting)] * 7 + [gr.update(visible=not reporting)])

        application_mode.change(choose_application_mode, application_mode,
            [review_type, review_help, question, run, reporting_help, report_output, attachment_status, chat_panel],
            queue=False, **private)

        def chat_inputs(state, table, demo_id, name, currency, confirmed, pricing, busy, validate_files=True):
            if busy:
                return [], {}, ['Files are being processed. Please wait.']
            selected, error = apply_roles(state or [], table)
            if error:
                return [], {}, [error]
            demo = find_demo(demo_id) if demo_id else None
            issues = (validate('Prepare fund evidence', selected, bool(demo and demo.fallback), require_prices=False)
                      if validate_files else [])
            benchmark, problems = benchmark_details(selected, name, currency, confirmed, pricing)
            return selected, benchmark, issues + problems

        chat_file_inputs = [entries, attachments, demo_state, benchmark_name, benchmark_currency,
                            benchmark_confirmed, benchmark_pricing, upload_busy]

        async def on_prepare_chat(state, table, demo_id, name, currency, confirmed, pricing, busy, current):
            from fund_performance.chatbot import evidence_key, prepare_session
            selected, benchmark, issues = chat_inputs(state, table, demo_id, name, currency, confirmed, pricing, busy)
            if issues:
                yield None, '\n'.join('- ' + issue for issue in issues), [], gr.update(), gr.update(interactive=False), gr.update(interactive=False), fund_header(), gr.update(open=True)
                return
            try:
                key = evidence_key(selected, benchmark)
            except OSError:
                yield None, 'An input file is unavailable. Upload it again.', [], gr.update(interactive=True), gr.update(interactive=False), gr.update(interactive=False), fund_header(), gr.update(open=True)
                return
            pending = current if current and current.get('key') == key and not current.get('invalidated') else {'key': key}
            yield pending, 'Preparing fund evidence and checking for news from the past seven days… Searches run in parallel when enabled. Refreshing reuses unchanged documents and starts a new conversation.', gr.skip(), gr.update(interactive=False), gr.update(interactive=False), gr.update(interactive=False), gr.skip(), gr.update(open=True)
            prepared, summary = await prepare_session(selected, benchmark, pending, limits)
            profile = (prepared or {}).get('bundle', {}).get('profile')
            yield prepared, summary, (prepared or {}).get('history', []), gr.update(interactive=True), gr.update(interactive=bool(prepared)), gr.update(interactive=bool(prepared)), fund_header(profile), gr.update(open=not prepared)

        async def on_chat_question(state, table, demo_id, name, currency, confirmed, pricing, busy, current, asked):
            from fund_performance.chatbot import reply
            selected, benchmark, issues = chat_inputs(state, table, demo_id, name, currency, confirmed, pricing, busy, validate_files=False)
            if issues:
                yield None, [], '\n'.join(issues), gr.update(value=asked, interactive=False), gr.update(interactive=False)
                return
            yield gr.skip(), gr.skip(), 'Checking the prepared evidence…', gr.update(interactive=False), gr.update(interactive=False)
            prepared, history, status = await reply(selected, benchmark, current, asked, limits)
            completed = status.startswith('Response complete')
            yield prepared, history, status, gr.update(value='' if completed else asked, interactive=bool(prepared)), gr.update(interactive=bool(prepared))

        def invalidate_chat(state, table, demo_id, name, currency, confirmed, pricing, busy, current):
            from fund_performance.chatbot import evidence_key
            if not current:
                return (gr.skip(),) * 7
            selected, benchmark, issues = chat_inputs(state, table, demo_id, name, currency, confirmed, pricing, busy, validate_files=False)
            try:
                unchanged = current and not issues and current.get('key') == evidence_key(selected, benchmark)
            except OSError:
                unchanged = False
            if unchanged:
                return (gr.skip(),) * 7
            if current:
                current['invalidated'] = True  # Revoke any answer/preparation still in flight for these inputs.
            return None, 'Inputs changed. Prepare fund evidence before chatting.', [], gr.update(interactive=False), gr.update(value='', interactive=False), fund_header(), gr.update(open=True)

        def new_conversation(current):
            return (current | {'history': [], 'pending_follow_up': None} if current else None), [], '', ''

        prepare_chat.click(on_prepare_chat, chat_file_inputs + [chat_state],
                           [chat_state, chat_summary, conversation, prepare_chat, chat_send, chat_question, chat_heading, chat_evidence],
                           concurrency_id='review-assurance', concurrency_limit=1, **private)
        for trigger in (chat_send.click, chat_question.submit):
            trigger(on_chat_question, chat_file_inputs + [chat_state, chat_question],
                    [chat_state, conversation, chat_status, chat_question, chat_send],
                    concurrency_id='review-assurance', concurrency_limit=1, **private)
        for control in (entries, attachments, demo_state, benchmark_name, benchmark_currency,
                        benchmark_confirmed, benchmark_pricing, upload_busy):
            control.change(invalidate_chat, chat_file_inputs + [chat_state],
                           [chat_state, chat_summary, conversation, chat_send, chat_question, chat_heading, chat_evidence],
                           queue=False, **private)
        clear_chat.click(new_conversation, chat_state, [chat_state, conversation, chat_question, chat_status],
                         concurrency_id='review-assurance', concurrency_limit=1, **private)
        mutation = {"concurrency_id": "attachment-mutations", "concurrency_limit": 1}
        review_type.change(lambda t: REVIEW_TYPES[t][2], review_type, question, **private)
        add.click(lambda: gr.update(visible=True), outputs=add_menu, **private)
        upload_event = upload.upload(upload_files, [upload, entries, attachments],
            [entries, attachments, demo_state, upload, add, demo_choice, clear_attachments, type_selectors,
             upload_status, run, upload_busy], trigger_mode="multiple", **mutation, **private)
        upload_event.then(update_status, [question, entries, attachments, demo_state, benchmark_name,
                                         benchmark_currency, benchmark_confirmed, benchmark_pricing, upload_busy],
                          [attachment_status, run], **private)
        demo_choice.change(choose_case, demo_choice, [entries, attachments, demo_state, mode_state, case_info],
                           **mutation, **private)
        clear_attachments.click(clear_files, outputs=[entries, attachments, demo_state, mode_state, demo_choice,
                                                       upload_status, case_info],
                                **mutation, **private)
        def show_benchmark(state, table):
            selected, error = apply_roles(state or [], table)
            return gr.update(visible=not error and any(e['role'] == BENCHMARK for e in selected))

        def render_type_rows(state, table):
            selected, error = apply_roles(state or [], table)
            if error:
                return
            for item in selected:
                with gr.Row():
                    if item['role'] != DEMO_INPUT:
                        selector = gr.Dropdown(choices=list(ROLES), value=item['role'],
                                               label=Path(item['path']).name, interactive=True,
                                               key=f"attachment-type-{item['id']}", preserved_by_key=[])
                        def change_type(value, current, current_table, item_id=item['id']):
                            return select_type(current, current_table, item_id, value)
                        selector.input(change_type, [selector, entries, attachments], [entries, attachments],
                                       **mutation, **private)
                    else:
                        gr.Markdown(f"Prevalidated demo input: {escape(Path(item['path']).name)}")
                    remove = gr.Button("Remove", size="sm", scale=0, min_width=90,
                                       key=f"attachment-remove-{item['id']}")
                    def remove_file(current, current_table, item_id=item['id']):
                        updated, table_rows = remove_attachment(current, current_table, item_id)
                        message = "Attachment removed." if len(updated) < len(current or []) else "Attachment could not be removed; check the table and try again."
                        return updated, table_rows, message
                    remove.click(remove_file, [entries, attachments], [entries, attachments, upload_status],
                                 **mutation, **private)
        with type_selectors:
            @gr.render(inputs=[entries, attachments], triggers=[ui.load, attachments.change],
                       concurrency_id="attachment-render", concurrency_limit=1)
            def render_types(state, table):
                try:
                    render_type_rows(state, table)
                except Exception:
                    traceback.print_exc()
                    gr.Markdown("Attachment controls could not be displayed. Your files are still listed; "
                                "try reloading the page or clearing the attachments.")

        # Gradio registers the render trigger as "undocumented" by default; keep it private like the other events.
        for fn in ui.fns.values():
            if fn.renderable is not None:
                fn.api_visibility = "private"

        attachments.change(show_benchmark, [entries, attachments], benchmark_fields, **private)
        for control in (question, attachments, demo_state, benchmark_name, benchmark_currency,
                        benchmark_confirmed, benchmark_pricing):
            control.change(update_status, [question, entries, attachments, demo_state, benchmark_name,
                                           benchmark_currency, benchmark_confirmed, benchmark_pricing, upload_busy],
                           [attachment_status, run], trigger_mode="always_last", **private)
        run.click(on_run, [question, entries, attachments, demo_state, mode_state, benchmark_name,
                           benchmark_currency, benchmark_confirmed, benchmark_pricing],
                  [progress, message, results, overview, performance, portfolio, evidence,
                   executive_pdf, pdf, technical, log, plain, assurance_state, assurance_view, inspect_button],
                  concurrency_id='review-assurance', concurrency_limit=1, **private)
        async def on_inspect(handle):
            return await inspect_saved_review(handle, limits)
        inspect_button.click(on_inspect, [assurance_state], [assurance_view],
                             concurrency_id='review-assurance', concurrency_limit=1, **private)
    return ui


def case_paths() -> list[str]:
    """ The private test-case folder (FUND_DEMO_DATA, e.g. a Render disk at /var/data/demos), so the page may load its
    files into the upload boxes. Gradio serves only files the app created, the working folder and the temp folder
    unless a folder is allowed here; only this folder is allowed, nothing else on the disk """
    from fund_performance.demos import data_folder
    folder = data_folder()
    return [str(folder.resolve())] if folder.is_dir() else []


def launch(ui: gr.Blocks | None = None) -> None:
    """ Hosts such as Render set PORT and need the app to listen on all interfaces. With APP_USERNAME and
    APP_PASSWORD set, the page asks for them before it opens """
    ui = ui or build_ui()
    on_host = on_server()
    ui.queue(default_concurrency_limit=int(os.getenv("MAX_CONCURRENT_RUNS", "2")))
    ui.launch(css=CSS, theme=theme(), server_name="0.0.0.0" if on_host else None,
              server_port=int(os.environ["PORT"]) if on_host else None, auth=login(),
              auth_message="Fund performance review: please log in.", max_file_size="20mb",
              allowed_paths=case_paths())
