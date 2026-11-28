import json
import logging
import re
from typing import Optional
from datetime import date
from sqlalchemy.orm import Session

from app.agents.job_hunter import hunt_jobs
from app.agents.routine_manager import briefing, add_task
from app.database import Job, Task, HabitLog
from app.services.llm import generate, LLMError

logger = logging.getLogger(__name__)


def _extract_action(user_message: str) -> dict:
    """Fast local intent recognition (0ms) without wasting an LLM roundtrip."""
    msg = user_message.strip()
    msg_lower = msg.lower()

    # 1. Job search intents
    if any(kw in msg_lower for kw in ["mcp", "24 hours", "24h", "recent jobs", "latest jobs"]):
        return {"action": "hunt_mcp_jobs"}

    if any(kw in msg_lower for kw in ["find job", "findjobs", "findjob", "search job", "searchjobs", "hunt job", "huntjobs", "looking for job", "new job", "get jobs", "getjob", "getjobs"]):
        # Extract query if user said "find python jobs" or "find jobs for MERN"
        query = re.sub(r"^(?:please\s+)?(?:find|search|hunt|look for|get)\s*(?:me\s+)?(?:some\s+)?(?:jobs?\s*(?:for|in)?|new\s*jobs?\s*)?", "", msg, flags=re.I).strip()
        return {"action": "hunt_jobs", "query": query}

    # 2. View saved jobs
    if any(kw in msg_lower for kw in ["show job", "my job", "saved job", "list job", "view job", "matched jobs"]):
        return {"action": "list_jobs"}

    # 3. Daily briefing
    if any(kw in msg_lower for kw in ["briefing", "daily plan", "morning plan", "today's plan", "my plan"]):
        return {"action": "daily_briefing"}

    # 4. Add task / todo
    if any(msg_lower.startswith(prefix) for prefix in ["add task", "add todo", "create task", "create todo", "new task", "new todo"]):
        title = re.sub(r"^(?:add task|add todo|create task|create todo|new task|new todo)[:\s]+", "", msg, flags=re.I).strip()
        return {"action": "add_task", "title": title}

    # 5. List tasks / todos
    if any(kw in msg_lower for kw in ["my tasks", "list tasks", "show tasks", "my todos", "list todos", "show todos", "what are my tasks"]):
        return {"action": "list_tasks"}

    # 6. List habits
    if any(kw in msg_lower for kw in ["my habits", "list habits", "show habits", "routine", "habit progress"]):
        return {"action": "list_habits"}

    # Default to direct chat
    return {"action": "chat"}


def _handle_hunt_mcp_jobs(db: Session, session_id: str = "default") -> str:
    """Execute 100% free MCP job search (Freehire MCP + JobSpy MCP) filtered by profile & <24h."""
    from app.agents.mcp_job_hunter import McpJobHunter
    try:
        hunter = McpJobHunter()
        matches = hunter.fetch_recent_jobs_mcp(db=db, session_id=session_id, max_results=10)
        if not matches:
            return "⚡ **MCP Job Search Complete**: No new jobs found within the last 24 hours matching your exact experience level and skills."

        lines = [f"⚡ **Free MCP Job Hunt Complete! Found {len(matches)} new matches posted in the last 24h:**\n"]
        for j in matches[:8]:
            skills_badge = ", ".join(j["matched_skills"]) if j["matched_skills"] else "Tech"
            lines.append(
                f"• **{j['title']}** at **{j['company']}**\n"
                f"  📍 {j['location']} | 🕒 {j['posted_at']}\n"
                f"  🛠️ Matched: `{skills_badge}`\n"
                f"  🔗 <{j['apply_url']}>\n"
            )
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"MCP job search failed: {e}")
        return f"MCP job search error: {str(e)}"


def _handle_hunt_jobs(db: Session, query: str, session_id: str = "default") -> str:
    """Execute job hunt with active session resume."""
    from app.database import UserResume
    from app.config import ROOT, settings
    from pathlib import Path

    resume_path = None
    user_res = db.query(UserResume).filter_by(session_id=session_id, is_active=True).first()
    if user_res and Path(user_res.filepath).exists():
        resume_path = user_res.filepath
    else:
        for candidate in [
            ROOT / "app" / "Resume" / "CV-Durgesh.pdf",
            Path(settings.resume_path),
            ROOT / "data" / "resume.pdf"
        ]:
            if candidate.exists():
                resume_path = str(candidate)
                break

    try:
        result = hunt_jobs(
            db,
            resume_path=resume_path,
            search_query=query if query else None,
            session_id=session_id
        )
        parts = [f"✅ Job search completed! Added **{result['added']}** new matching jobs."]

        if result.get("skipped_no_match", 0) > 0:
            parts.append(f"ℹ️ Skipped {result['skipped_no_match']} jobs below your match threshold.")

        if result.get("errors"):
            parts.append("⚠️ Errors: " + "; ".join(result["errors"]))

        if result.get("jobs"):
            parts.append("\n**Top Matches for Your Resume:**")
            for job in result["jobs"][:5]:
                parts.append(f"• **{job.title}** at {job.company} — `{job.score}% match`\n  <{job.url}>")

        return "\n".join(parts)
    except Exception as e:
        logger.error(f"Job hunt failed: {e}")
        return f"Job search failed: {str(e)}"


def _handle_list_jobs(db: Session, session_id: str = "default") -> str:
    """Show saved jobs."""
    jobs = db.query(Job).order_by(Job.score.desc()).limit(8).all()
    if not jobs:
        return "No saved jobs yet! Ask me to 'Find jobs' or upload a resume to get started."

    lines = ["📋 **Your Top Matched Opportunities:**\n"]
    for i, job in enumerate(jobs, 1):
        lines.append(f"{i}. **{job.title}** at {job.company} (`{job.score}% match`)")
        lines.append(f"   Status: `{job.status}` | Location: {job.location}")
        lines.append(f"   Link: {job.url}\n")

    return "\n".join(lines)


def _handle_daily_briefing(db: Session) -> str:
    """Generate daily briefing."""
    jobs = db.query(Job).filter_by(status="New").order_by(Job.score.desc()).limit(5).all()
    return briefing(db, jobs)


def _handle_add_task(db: Session, title: str, session_id: str = "default") -> str:
    """Fast inline task creation."""
    if not title:
        return "Please specify what task you'd like to add. Example: 'Add task: review resume'"
    task = add_task(db, title, session_id=session_id)
    return f"✅ Added to your Todo list: **{task.title}**"


def _handle_list_tasks(db: Session, session_id: str = "default") -> str:
    """List today's tasks."""
    tasks = db.query(Task).filter_by(session_id=session_id, day=date.today()).order_by(Task.id.desc()).all()
    if not tasks:
        return "No tasks on your list today! Say 'Add task: [your task]' to create one."

    lines = ["📝 **Your Tasks for Today:**\n"]
    for task in tasks:
        status = "✅" if task.completed else "⬜"
        lines.append(f"{status} {task.title}")

    return "\n".join(lines)


def _handle_list_habits(db: Session, session_id: str = "default") -> str:
    """List today's habits."""
    from app.agents.routine_manager import list_habits
    habits = list_habits(db, session_id=session_id)
    if not habits:
        return "No habits configured for today."

    completed = sum(1 for h in habits if h.completed)
    lines = [f"⚡ **Habit Progress: {completed}/{len(habits)} completed**\n"]
    for habit in habits:
        status = "✅" if habit.completed else "⬜"
        lines.append(f"{status} {habit.habit}")

    return "\n".join(lines)


def _handle_chat(db: Session, message: str, session_id: str = "default") -> str:
    """Fast, single-call conversational handler."""
    today = date.today()
    pending_tasks = db.query(Task).filter_by(session_id=session_id, day=today, completed=False).count()
    new_jobs = db.query(Job).filter_by(status="New").count()

    system_prompt = (
        f"You are Scout-AI, a sharp, ultra-fast personal assistant. "
        f"Keep responses concise, clear, and direct (max 2-3 short paragraphs). "
        f"Context: {pending_tasks} pending tasks today, {new_jobs} new jobs available."
    )

    try:
        return generate(message, system=system_prompt, temperature=0.3)
    except Exception as e:
        return f"I ran into an issue connecting to the AI model: {e}"


def handle_message(message: str, db: Session, session_id: str = "default") -> str:
    """Main routing entrypoint with zero-overhead intent dispatcher."""
    try:
        plan = _extract_action(message)
        action = plan.get("action", "chat")

        if action == "hunt_mcp_jobs":
            return _handle_hunt_mcp_jobs(db, session_id=session_id)
        elif action == "hunt_jobs":
            return _handle_hunt_jobs(db, plan.get("query", ""), session_id=session_id)
        elif action == "list_jobs":
            return _handle_list_jobs(db, session_id=session_id)
        elif action == "daily_briefing":
            return _handle_daily_briefing(db)
        elif action == "add_task":
            return _handle_add_task(db, plan.get("title", ""), session_id=session_id)
        elif action == "list_tasks":
            return _handle_list_tasks(db, session_id=session_id)
        elif action == "list_habits":
            return _handle_list_habits(db, session_id=session_id)
        else:
            return _handle_chat(db, message, session_id=session_id)

    except Exception as e:
        logger.error(f"Error handling message: {e}", exc_info=True)
        return f"Error: {str(e)}"
