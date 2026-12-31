import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import RedirectResponse

load_dotenv()

APP_NAME = os.getenv("APP_NAME", "AI Workforce")
USERNAME = os.getenv("APP_USERNAME", "admin")
PASSWORD = os.getenv("APP_PASSWORD", "change-this-password")
DB_PATH = os.getenv("DATABASE_PATH", "/data/ai_workforce.db")
MAX_TASK_CHARS = int(os.getenv("MAX_TASK_CHARS", "12000"))

app = FastAPI(title=APP_NAME)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "replace-this-session-secret-before-public-deployment"),
    https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    same_site="lax",
)
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# A single in-process worker consumes the durable SQLite queue. Queued jobs survive
# container restarts; an in-flight CrewAI call is marked failed on restart.


@contextmanager
def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            brief TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            researcher TEXT,
            analyst TEXT,
            strategist TEXT,
            error TEXT
        )
        """)


def now():
    return datetime.now(timezone.utc).isoformat()


def require_auth(request: Request):
    if not request.session.get("authenticated"):
        raise HTTPException(status_code=401, detail="Authentication required")


class LoginInput(BaseModel):
    username: str
    password: str


class JobInput(BaseModel):
    brief: str = Field(min_length=20, max_length=MAX_TASK_CHARS)


@app.on_event("startup")
def startup():
    if PASSWORD == "change-this-password":
        raise RuntimeError("Set a unique APP_PASSWORD before starting AI Workforce.")
    if os.getenv("SESSION_SECRET", "replace-this-session-secret-before-public-deployment") == "replace-this-session-secret-before-public-deployment":
        raise RuntimeError("Set a unique SESSION_SECRET before starting AI Workforce.")
    init_db()
    # A restart kills the worker thread, so any unfinished job from a previous
    # process can never complete. Mark it failed instead of leaving it running.
    with db() as conn:
        conn.execute(
            "UPDATE jobs SET status='failed', error=?, updated_at=? "
            "WHERE status IN ('running_research', 'running_analysis', 'running_strategy')",
            ("The application restarted while this run was active. Please run the brief again.", now()),
        )
    threading.Thread(target=job_worker, daemon=True, name="ai-workforce-job-worker").start()


@app.get("/health")
def health():
    return {"status": "ok", "service": APP_NAME}


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if not request.session.get("authenticated"):
        return RedirectResponse("/login", status_code=303)
    with open("app/static/index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/login", response_class=HTMLResponse)
def login_page():
    with open("app/static/login.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.post("/api/login")
def login(data: LoginInput, request: Request):
    if not (secrets.compare_digest(data.username, USERNAME) and secrets.compare_digest(data.password, PASSWORD)):
        raise HTTPException(status_code=401, detail="Wrong username or password")
    request.session["authenticated"] = True
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/jobs")
def list_jobs(request: Request):
    require_auth(request)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, brief, status, created_at, updated_at FROM jobs ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    require_auth(request)
    with db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    return dict(row)


@app.post("/api/jobs", status_code=202)
def create_job(data: JobInput, request: Request):
    require_auth(request)
    if not os.getenv("OPENAI_API_KEY"):
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY is not configured")
    job_id = str(uuid.uuid4())
    timestamp = now()
    # Serialize submissions so two simultaneous requests cannot both pass the
    # one-active-run check. The queued record is committed before the worker sees it.
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT id FROM jobs WHERE status IN "
            "('queued', 'running_research', 'running_analysis', 'running_strategy') LIMIT 1"
        ).fetchone()
        if active:
            raise HTTPException(status_code=409, detail="A run is already in progress. Wait for it to finish.")
        conn.execute(
            "INSERT INTO jobs (id, brief, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, data.brief.strip(), "queued", timestamp, timestamp),
        )
    return {"id": job_id, "status": "queued"}


def save_stage(job_id: str, status: str, column: str | None = None, value: str | None = None, error: str | None = None):
    allowed = {"researcher", "analyst", "strategist"}
    with db() as conn:
        if column and column not in allowed:
            raise ValueError("Invalid output column")
        if column:
            conn.execute(
                f"UPDATE jobs SET status=?, {column}=?, updated_at=? WHERE id=?",
                (status, value, now(), job_id),
            )
        else:
            conn.execute(
                "UPDATE jobs SET status=?, error=?, updated_at=? WHERE id=?",
                (status, error, now(), job_id),
            )


def job_worker():
    """Process persisted jobs sequentially; queued work is picked up after restart."""
    while True:
        job = None
        try:
            with db() as conn:
                job = conn.execute(
                    "SELECT id, brief FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1"
                ).fetchone()
                if job:
                    changed = conn.execute(
                        "UPDATE jobs SET status='running_research', updated_at=? "
                        "WHERE id=? AND status='queued'",
                        (now(), job["id"]),
                    ).rowcount
                    if not changed:
                        job = None
            if job:
                run_job(job["id"], job["brief"])
            else:
                time.sleep(1)
        except Exception as exc:
            # Keep the worker alive if a transient database/worker error occurs.
            print(f"AI Workforce worker error: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(2)


def run_job(job_id: str, brief: str):
    try:
        save_stage(job_id, "running_research")
        from crewai import Agent, Crew, LLM, Process, Task
        from crewai.tools import BaseTool

        model = os.getenv("OPENAI_MODEL", "openai/gpt-4.1-mini")
        llm = LLM(model=model, api_key=os.getenv("OPENAI_API_KEY"), temperature=0.3)

        class WebSearchInput(BaseModel):
            query: str = Field(..., description="A focused market or competitor research query")

        class TavilySearchTool(BaseTool):
            name: str = "Live web search"
            description: str = "Search the live web for current market, competitor, regulatory and industry information. Return source titles, URLs, dates and snippets."
            args_schema: type[BaseModel] = WebSearchInput

            def _run(self, query: str) -> str:
                api_key = os.getenv("TAVILY_API_KEY")
                if not api_key:
                    return "Live web search is not configured: TAVILY_API_KEY is missing. Do not invent findings."
                payload = json.dumps({
                    "api_key": api_key,
                    "query": query,
                    "search_depth": "advanced",
                    "max_results": 6,
                    "include_answer": True,
                    "include_raw_content": False,
                }).encode("utf-8")
                request = urllib.request.Request(
                    "https://api.tavily.com/search", data=payload,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(request, timeout=25) as response:
                        result = json.loads(response.read().decode("utf-8"))
                except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                    return f"Live web search failed ({type(exc).__name__}). State that this query could not be verified; do not fabricate sources."
                lines = []
                if result.get("answer"):
                    lines.append("Search summary: " + str(result["answer"]))
                for item in result.get("results", []):
                    lines.append(
                        "Source: {title}\nURL: {url}\nPublished: {date}\nFinding: {content}".format(
                            title=item.get("title", "Untitled"),
                            url=item.get("url", "Unavailable"),
                            date=item.get("published_date") or "Date not supplied",
                            content=item.get("content", "")[:1800],
                        )
                    )
                return "\n\n".join(lines) if lines else "No usable search results were returned."

        web_search = TavilySearchTool() if os.getenv("TAVILY_API_KEY") else None

        researcher = Agent(
            role="Market Researcher",
            goal="Identify what needs to be researched to shape a practical marketing campaign, separate facts from assumptions, and avoid fabricated statistics.",
            backstory="You are a careful market researcher focused on Egypt's mobility and ride-hailing market. You never pretend to have live data when no research tool or source data is connected.",
            llm=llm, tools=[web_search] if web_search else [], verbose=False, allow_delegation=False,
        )
        analyst = Agent(
            role="Marketing Analyst",
            goal="Turn the research brief into audience, location, channel, timing, and measurement hypotheses that can be tested.",
            backstory="You are a performance marketing analyst. You distinguish evidence, hypotheses, and missing data, and you prioritize experiments over unsupported certainty.",
            llm=llm, verbose=False, allow_delegation=False,
        )
        strategist = Agent(
            role="Campaign Strategist",
            goal="Produce an actionable campaign plan with budget allocation scenarios, creative tests, and success metrics.",
            backstory="You are a growth strategist for an early-stage ride-hailing service. You focus on acquiring both riders and drivers and avoid spending recommendations unsupported by the brief.",
            llm=llm, verbose=False, allow_delegation=False,
        )

        def stage_callback(column, next_status):
            def _save(output):
                raw = getattr(output, "raw", None)
                save_stage(job_id, next_status, column, str(raw if raw is not None else output))
            return _save

        research_task = Task(
            description=(
                "Analyze this business request and prepare a research foundation.\n\n"
                f"REQUEST:\n{brief}\n\n"
                "Return: business objective; assumptions; information already provided; key unknowns; "
                "market and competitor questions to verify; and a source-backed evidence table. "
                "When the Live web search tool is available, run several focused searches for the target "
                "country, market size/trends, direct competitors, pricing/commission models, regulations, "
                "and relevant customer/driver behavior. Cite every external finding with its source URL "
                "and publication date when available. Distinguish current evidence from older context. "
                "Do not invent statistics, CPM/CPC/CPA values, audience sizes, or competitor facts. "
                "If search is not configured or fails, say so explicitly and list what must be verified. "
                "Ad-platform account data is not connected."
            ),
            expected_output="A concise research memo with facts, assumptions, unknowns, and verification needs.",
            agent=researcher,
            callback=stage_callback("researcher", "running_analysis"),
        )
        analysis_task = Task(
            description=(
                "Use the research memo and original request to build a practical marketing analysis. "
                "Separate recommendations from hypotheses. Address customer segments, driver acquisition, "
                "candidate locations, channel mix, time/day testing, funnel, tracking, risks, and what data "
                "would validate or reject each hypothesis. Never state a specific city/time is proven best "
                "without evidence.\n\nOriginal request:\n" + brief
            ),
            expected_output="A structured analysis with testable hypotheses and a measurement plan.",
            agent=analyst,
            context=[research_task],
            callback=stage_callback("analyst", "running_strategy"),
        )
        strategy_task = Task(
            description=(
                "Create an executable first campaign plan based on the research and analysis. Include: "
                "campaign objectives; separate rider and driver funnels; phased launch; candidate geo tests; "
                "daypart/time tests; creative concepts; budget split as percentages (not invented currency "
                "amounts); KPI definitions; a 2-week experiment calendar; stop/scale rules; and a short list "
                "of decisions requiring owner approval. Clearly label assumptions and missing evidence.\n\n"
                "Original request:\n" + brief
            ),
            expected_output="An actionable campaign strategy with experiments, KPIs, timeline, and approval points.",
            agent=strategist,
            context=[research_task, analysis_task],
            callback=stage_callback("strategist", "completed"),
        )

        crew = Crew(
            agents=[researcher, analyst, strategist],
            tasks=[research_task, analysis_task, strategy_task],
            process=Process.sequential,
            verbose=False,
        )
        result = crew.kickoff()

        def output_text(task, fallback="No output returned."):
            out = getattr(task, "output", None)
            if out is None:
                return fallback
            raw = getattr(out, "raw", None)
            return str(raw if raw is not None else out)

        save_stage(job_id, "running_analysis", "researcher", output_text(research_task))
        save_stage(job_id, "running_strategy", "analyst", output_text(analysis_task))
        save_stage(job_id, "completed", "strategist", output_text(strategy_task))
    except Exception as exc:
        save_stage(job_id, "failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        pass


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    if exc.status_code == 401:
        return RedirectResponse("/login", status_code=303)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
