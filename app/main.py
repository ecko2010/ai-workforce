import json
import os
import secrets
import sqlite3
import threading
import uuid
import urllib.error
import urllib.request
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


class TavilySearchInput(BaseModel):
    query: str = Field(min_length=3, max_length=500, description="A focused web search query.")


try:
    from crewai.tools import BaseTool

    class TavilySearchTool(BaseTool):
        name: str = "Web Search"
        description: str = (
            "Search the live web for current market, competitor, product, pricing, and regulatory information. "
            "Use focused queries. Treat results as evidence to verify, not as unquestionable truth."
        )
        args_schema: type[BaseModel] = TavilySearchInput

        def _run(self, query: str) -> str:
            api_key = os.getenv("TAVILY_API_KEY", "").strip()
            if not api_key:
                return "LIVE_SEARCH_UNAVAILABLE: TAVILY_API_KEY is not configured. Do not claim live verification."
            payload = {
                "api_key": api_key,
                "query": query,
                "search_depth": "advanced",
                "topic": "general",
                "max_results": 6,
                "include_answer": True,
                "include_raw_content": False,
            }
            request = urllib.request.Request(
                "https://api.tavily.com/search",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    data = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:1000]
                return f"TAVILY_HTTP_ERROR ({exc.code}): {detail}"
            except Exception as exc:
                return f"TAVILY_SEARCH_ERROR ({type(exc).__name__}): {exc}"

            results = []
            for item in data.get("results", []):
                results.append({
                    "title": item.get("title"),
                    "url": item.get("url"),
                    "published_date": item.get("published_date"),
                    "score": item.get("score"),
                    "content": (item.get("content") or "")[:3500],
                })
            return json.dumps({
                "query": query,
                "answer": data.get("answer"),
                "results": results,
                "note": "Verify dates and claims against the linked pages; search snippets may be incomplete.",
            }, ensure_ascii=False, indent=2)

except ImportError:
    TavilySearchTool = None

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

jobs_lock = threading.Lock()
running_jobs: set[str] = set()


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
            "WHERE status IN ('queued', 'running_research', 'running_analysis', 'running_strategy')",
            ("Interrupted by an application restart. Please run the brief again.", now()),
        )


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
    # One run at a time: parallel runs multiply OpenAI spend and contend on SQLite.
    with jobs_lock:
        if running_jobs:
            raise HTTPException(status_code=409, detail="A run is already in progress. Wait for it to finish.")
        running_jobs.add(job_id)
    timestamp = now()
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO jobs (id, brief, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, data.brief.strip(), "queued", timestamp, timestamp),
            )
    except Exception:
        with jobs_lock:
            running_jobs.discard(job_id)
        raise
    thread = threading.Thread(target=run_job, args=(job_id, data.brief.strip()), daemon=True)
    thread.start()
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


def run_job(job_id: str, brief: str):
    with jobs_lock:
        running_jobs.add(job_id)
    try:
        save_stage(job_id, "running_research")
        from crewai import Agent, Crew, LLM, Process, Task

        model = os.getenv("OPENAI_MODEL", "openai/gpt-4.1-mini")
        llm = LLM(model=model, api_key=os.getenv("OPENAI_API_KEY"), temperature=0.3)

        researcher_tools = []
        if os.getenv("TAVILY_API_KEY", "").strip() and TavilySearchTool is not None:
            researcher_tools.append(TavilySearchTool())

        researcher = Agent(
            role="Market Researcher",
            goal="Research the live Egyptian mobility and ride-hailing market, identify competitors and opportunities, and support material claims with traceable web sources.",
            backstory="You are a rigorous market researcher. You distinguish verified facts, dated source claims, assumptions, and unknowns. You never invent market shares, prices, audience sizes, or advertising costs.",
            tools=researcher_tools,
            llm=llm, verbose=False, allow_delegation=False,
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
                "Conduct live web research using the Web Search tool when it is available. Search with multiple focused queries "
                "covering Egyptian ride-hailing competitors (including Uber and Careem), their publicly stated services, "
                "offers, driver propositions, market/regulatory developments, and credible Egypt-specific market evidence. "
                "Prioritize official company pages, government/regulatory sources, and reputable dated publications. "
                "Return: business objective; a findings table with claim, source title, exact URL, publication date when available, "
                "and confidence; competitor comparison; assumptions; key unknowns; and data still requiring primary research. "
                "Do not invent market shares, prices, CPM/CPC/CPA values, audience sizes, or competitor facts. "
                "Never present a search snippet as a confirmed fact without qualification. If search is unavailable or returns "
                "insufficient evidence, say so explicitly and do not claim that live verification occurred. "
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
        with jobs_lock:
            running_jobs.discard(job_id)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    if exc.status_code == 401:
        return RedirectResponse("/login", status_code=303)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
