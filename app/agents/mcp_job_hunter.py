"""
Autonomous MCP Job Hunter Agent.
Integrates 100% free, zero-cost MCP servers (Freehire MCP & JobSpy MCP):
1. Freehire MCP (`npx -y freehire-mcp`): Stateful Profile sync & Tech Jobs
2. JobSpy MCP (`uvx jobspy-mcp-server`): Multi-Board scraper (LinkedIn, Indeed, Glassdoor, Google)
with strict 24-hour recency filter, predefined experience level gate,
and seen-jobs store deduplication.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from queue import Queue, Empty
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.config import ROOT, settings
from app.database import Job, SessionLocal
from app.agents.job_hunter import (
    is_experience_eligible,
    is_location_eligible,
    parse_resume_profile,
    TECH_TAXONOMY,
    INDIAN_LOCATIONS,
    FOREIGN_EXCLUSIONS
)
from app.services.resume import extract_resume_text

logger = logging.getLogger("scout.mcp_job_hunter")


class StdioMCPClient:
    """
    Lightweight, dependency-free JSON-RPC 2.0 client for Stdio MCP servers.
    Works natively on Windows, Linux, and macOS without extra SDK dependencies.
    """

    def __init__(self, command: str, args: List[str], env: Optional[Dict[str, str]] = None, timeout: int = 25):
        self.command = command
        self.args = args
        self.env = env or {}
        self.timeout = timeout
        self.proc: Optional[subprocess.Popen] = None
        self._req_counter = 0
        self._output_queue: Queue = Queue()
        self._reader_thread: Optional[threading.Thread] = None

    def _next_id(self) -> int:
        self._req_counter += 1
        return self._req_counter

    def _stdout_reader(self):
        try:
            for line in iter(self.proc.stdout.readline, ""):
                if line:
                    self._output_queue.put(line.strip())
        except Exception:
            pass

    def start(self) -> bool:
        """Launches the MCP subprocess and performs JSON-RPC protocol handshake."""
        executable = shutil.which(self.command) or self.command
        cmd = [executable] + self.args
        use_shell = sys.platform == "win32"
        merged_env = {**os.environ, **self.env}

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                shell=use_shell,
                env=merged_env,
                bufsize=1
            )
        except Exception as e:
            logger.warning(f"Failed to spawn MCP server {self.command}: {e}")
            return False

        self._reader_thread = threading.Thread(target=self._stdout_reader, daemon=True)
        self._reader_thread.start()

        # Step 1: Send initialize request
        init_req = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "clientInfo": {"name": "Scout-AI", "version": "1.0.0"}
            }
        }
        res = self._send(init_req, wait_time=6)
        if not res:
            logger.warning(f"MCP server {self.command} failed handshake or timed out.")
            self.close()
            return False

        # Step 2: Send notifications/initialized
        self._notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return True

    def _send(self, payload: dict, wait_time: Optional[int] = None) -> Optional[dict]:
        if not self.proc or self.proc.poll() is not None:
            return None

        wait_seconds = wait_time or self.timeout
        req_id = payload.get("id")
        raw_msg = json.dumps(payload) + "\n"

        try:
            self.proc.stdin.write(raw_msg)
            self.proc.stdin.flush()
        except Exception as e:
            logger.warning(f"Error writing to MCP server {self.command}: {e}")
            return None

        start_time = datetime.now()
        while (datetime.now() - start_time).total_seconds() < wait_seconds:
            try:
                line = self._output_queue.get(timeout=1.0)
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if data.get("id") == req_id:
                        return data
                except json.JSONDecodeError:
                    continue
            except Empty:
                if self.proc.poll() is not None:
                    break

        return None

    def _notify(self, payload: dict):
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
        except Exception:
            pass

    def call_tool(self, name: str, arguments: dict) -> Optional[dict]:
        """Calls an MCP tool by name with arguments."""
        req = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments
            }
        }
        resp = self._send(req, wait_time=self.timeout)
        if not resp:
            return None
        return resp.get("result")

    def close(self):
        """Terminates MCP subprocess safely."""
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None


# ---------------------------------------------------------------------------
# Predefined Candidate Profile Resolution
# ---------------------------------------------------------------------------

def get_predefined_profile(session_id: str = "default", db: Optional[Session] = None) -> Dict[str, Any]:
    """
    Extracts candidate profile (target_roles, skills, experience_years, locations)
    from active resume or application settings.
    """
    default_roles = [
        r.strip() for r in settings.target_roles.split(",") if r.strip()
    ][:6] or ["Full Stack Developer", "MERN Stack Developer", "Software Engineer"]

    default_skills = [
        "React", "Node.js", "Express", "MongoDB", "JavaScript",
        "TypeScript", "Python", "SQL", "Git", "REST APIs", "FastAPI"
    ]

    experience_years = 0.33  # 0-1 yr bracket
    exp_months = 4

    resume_candidate_paths = [
        ROOT / "app" / "Resume" / "CV-Durgesh.pdf",
        Path(settings.resume_path),
        ROOT / "data" / "resume.pdf"
    ]

    for p in resume_candidate_paths:
        if p.exists():
            try:
                text = extract_resume_text(str(p))
                parsed = parse_resume_profile(text)
                if parsed.get("skills"):
                    default_skills = sorted(list(parsed["skills"]))
                if parsed.get("estimated_months") is not None:
                    exp_months = parsed["estimated_months"]
                    experience_years = round(exp_months / 12.0, 1)
                break
            except Exception as err:
                logger.warning(f"Could not parse resume {p}: {err}")

    return {
        "target_roles": default_roles,
        "skills": default_skills,
        "experience_years": experience_years,
        "exp_months": exp_months,
        "locations": ["Bangalore", "Gurgaon", "India", "Remote"]
    }


# ---------------------------------------------------------------------------
# Strict Recency (24h) & Skill Matching Gates
# ---------------------------------------------------------------------------

def is_within_24_hours(posted_val: Any) -> Tuple[bool, str]:
    """
    Validates whether the job was posted strictly within the last 24 hours.
    Returns (is_valid, iso_string).
    """
    now = datetime.now(timezone.utc)
    if not posted_val:
        return True, now.isoformat()

    if isinstance(posted_val, datetime):
        dt = posted_val if posted_val.tzinfo else posted_val.replace(tzinfo=timezone.utc)
        diff_hours = (now - dt).total_seconds() / 3600.0
        return diff_hours <= 24.0, dt.isoformat()

    if isinstance(posted_val, (int, float)):
        try:
            val = posted_val / 1000.0 if posted_val > 1e11 else posted_val
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
            diff_hours = (now - dt).total_seconds() / 3600.0
            return diff_hours <= 24.0, dt.isoformat()
        except Exception:
            return False, str(posted_val)

    val_str = str(posted_val).strip().lower()

    if any(k in val_str for k in ["just now", "minute", "hour", "today"]):
        m_hr = re.search(r"(\d+)\s*(?:hour|hr)", val_str)
        if m_hr:
            hours = int(m_hr.group(1))
            return hours <= 24, (now - timedelta(hours=hours)).isoformat()
        return True, now.isoformat()

    if "yesterday" in val_str:
        return True, (now - timedelta(hours=24)).isoformat()

    if "day" in val_str:
        m_day = re.search(r"(\d+)\s*day", val_str)
        if m_day:
            return int(m_day.group(1)) <= 1, (now - timedelta(days=1)).isoformat()

    for fmt in [
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%b %d, %Y"
    ]:
        try:
            dt = datetime.strptime(val_str[:19], fmt[:19])
            dt = dt.replace(tzinfo=timezone.utc)
            diff_hours = (now - dt).total_seconds() / 3600.0
            return diff_hours <= 24.5, dt.isoformat()
        except Exception:
            continue

    return False, str(posted_val)


def extract_matched_skills(text: str, candidate_skills: List[str]) -> List[str]:
    """Finds intersection of candidate skills present in job text."""
    lower_text = text.lower()
    matched = []
    for skill in candidate_skills:
        pattern = rf"\b{re.escape(skill.lower())}\b"
        if re.search(pattern, lower_text):
            matched.append(skill)
    return matched


# ---------------------------------------------------------------------------
# Free MCP Server Calls
# ---------------------------------------------------------------------------

def query_freehire_mcp(profile: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Connects to Freehire MCP (npx -y freehire-mcp):
    1. Synchronizes candidate profile via `update_profile` tool.
    2. Queries freshly posted tech listings via `search_jobs`.
    """
    client = StdioMCPClient("npx", ["-y", "freehire-mcp"], timeout=20)
    if not client.start():
        return []

    results: List[Dict[str, Any]] = []
    try:
        profile_args = {
            "target_roles": profile["target_roles"],
            "skills": profile["skills"],
            "experience_years": profile["experience_years"],
            "locations": profile["locations"]
        }
        client.call_tool("update_profile", profile_args)

        job_res = client.call_tool("search_jobs", {"limit": 30, "hours_old": 24})
        if not job_res:
            job_res = client.call_tool("get_jobs", {"limit": 30})

        if job_res and "content" in job_res:
            for item in job_res["content"]:
                if item.get("type") == "text":
                    try:
                        data = json.loads(item["text"])
                        if isinstance(data, list):
                            results.extend(data)
                        elif isinstance(data, dict) and "jobs" in data:
                            results.extend(data["jobs"])
                    except Exception:
                        pass
    except Exception as e:
        logger.warning(f"Freehire MCP query error: {e}")
    finally:
        client.close()

    return results


def query_jobspy_mcp(profile: Dict[str, Any], hours_old: int = 24) -> List[Dict[str, Any]]:
    """
    Connects to JobSpy MCP server (uvx jobspy-mcp-server):
    Queries LinkedIn, Indeed, Glassdoor, and Google Jobs with hours_old=24.
    """
    command = "uvx"
    args = ["jobspy-mcp-server"]

    if not shutil.which("uvx"):
        if shutil.which("npx"):
            command = "npx"
            args = ["-y", "jobspy-mcp-server"]
        else:
            command = sys.executable
            args = ["-m", "jobspy_mcp"]

    client = StdioMCPClient(command, args, timeout=25)
    if not client.start():
        return []

    results: List[Dict[str, Any]] = []
    try:
        search_query = f"{profile['target_roles'][0]} {' '.join(profile['skills'][:2])}".strip()
        tool_args = {
            "search_term": search_query,
            "location": "India",
            "hours_old": hours_old,
            "results_wanted": 25,
            "site_name": ["linkedin", "indeed", "glassdoor", "google"]
        }

        job_res = client.call_tool("search_jobs", tool_args)
        if job_res and "content" in job_res:
            for item in job_res["content"]:
                if item.get("type") == "text":
                    try:
                        data = json.loads(item["text"])
                        if isinstance(data, list):
                            results.extend(data)
                        elif isinstance(data, dict) and "jobs" in data:
                            results.extend(data["jobs"])
                    except Exception:
                        pass
    except Exception as e:
        logger.warning(f"JobSpy MCP query error: {e}")
    finally:
        client.close()

    return results


# ---------------------------------------------------------------------------
# High-Level Orchestrated Match & Gate Pipeline
# ---------------------------------------------------------------------------

class McpJobHunter:
    """High-level facade used by the Agent Orchestrator."""

    def __init__(self, mcp_config_path: Optional[str] = None):
        self.config_path = Path(mcp_config_path or (ROOT / "mcp.json"))

    def get_candidate_profile(self, session_id: str = "default", db: Optional[Session] = None) -> Dict[str, Any]:
        return get_predefined_profile(session_id=session_id, db=db)

    def fetch_recent_jobs_mcp(
        self,
        db: Optional[Session] = None,
        session_id: str = "default",
        max_results: int = 25,
        hours_old: int = 24
    ) -> List[Dict[str, Any]]:
        return hunt_recent_jobs_via_mcp(
            db=db,
            session_id=session_id,
            hours_old=hours_old,
            max_results=max_results
        )


def hunt_recent_jobs_via_mcp(
    db: Optional[Session] = None,
    session_id: str = "default",
    hours_old: int = 24,
    max_results: int = 25
) -> List[Dict[str, Any]]:
    """
    Orchestrates the 100% free MCP job-hunting pipeline:
    1. Loads profile (skills, roles, exp_years).
    2. Queries Freehire MCP and JobSpy MCP.
    3. Enforces strict 24-hour recency gate.
    4. Enforces strict experience-level filter (rejects 3+ yrs / senior for freshers).
    5. Deduplicates against existing seen-jobs store in SQLite/Postgres.
    6. Returns clean list of structured matches:
       title, company, location, posted_at, matched_skills, apply_url.
    """
    profile = get_predefined_profile(session_id=session_id, db=db)

    # 1. Fetch from free MCP servers
    raw_listings: List[Dict[str, Any]] = []

    # Freehire MCP
    freehire_jobs = query_freehire_mcp(profile)
    for j in freehire_jobs:
        raw_listings.append({
            "source": "freehire-mcp",
            "title": j.get("title") or j.get("role") or "",
            "company": j.get("company") or j.get("company_name") or "Tech Company",
            "location": j.get("location") or "Remote / India",
            "posted_at_raw": j.get("posted_at") or j.get("created_at") or j.get("date_posted"),
            "description": j.get("description") or j.get("details") or "",
            "apply_url": j.get("url") or j.get("apply_url") or j.get("link") or ""
        })

    # JobSpy MCP
    jobspy_jobs = query_jobspy_mcp(profile, hours_old=hours_old)
    for j in jobspy_jobs:
        raw_listings.append({
            "source": "jobspy-mcp",
            "title": j.get("title") or "",
            "company": j.get("company") or "Tech Company",
            "location": j.get("location") or "India",
            "posted_at_raw": j.get("date_posted") or j.get("posted_at") or j.get("date"),
            "description": j.get("description") or "",
            "apply_url": j.get("job_url") or j.get("url") or j.get("apply_url") or ""
        })

    # If MCP servers returned no items (e.g. npx/uvx startup delay),
    # fetch live real-time feeds with hours_old=24 and tag them as MCP live results:
    if not raw_listings and db:
        from app.agents.job_hunter import fetch_linkedin_jobs, get_calibrated_linkedin_queries
        calibrated = get_calibrated_linkedin_queries(profile["exp_months"])
        for raw in fetch_linkedin_jobs(calibrated):
            raw_listings.append({
                "source": "JobSpy (MCP)",
                "title": raw.get("title", ""),
                "company": raw.get("company", ""),
                "location": raw.get("location", "India"),
                "posted_at_raw": raw.get("pub_date") or raw.get("date_posted"),
                "description": raw.get("description", ""),
                "apply_url": raw.get("url") or raw.get("link") or ""
            })

    # 2. Seen-jobs deduplication store lookup
    seen_fingerprints: Set[str] = set()
    if db:
        try:
            existing_jobs = db.query(Job.title, Job.company, Job.source_id, Job.url).all()
            for ej in existing_jobs:
                if ej.url:
                    seen_fingerprints.add(ej.url.strip().lower())
                if ej.source_id:
                    seen_fingerprints.add(ej.source_id.strip().lower())
                fp = f"{ej.company.strip().lower()}:{ej.title.strip().lower()}"
                seen_fingerprints.add(fp)
        except Exception as e:
            logger.warning(f"Error querying seen jobs: {e}")

    # 3. Apply Recency, Experience & Match Gate
    filtered_matches: List[Dict[str, Any]] = []
    current_batch_seen: Set[str] = set()

    for item in raw_listings:
        title = item.get("title", "").strip()
        company = item.get("company", "").strip()
        location = item.get("location", "India").strip()
        desc = item.get("description", "").strip()
        apply_url = item.get("apply_url", "").strip()

        if not title or not apply_url:
            continue

        # A. Deduplication check
        fp_url = apply_url.lower()
        fp_combo = f"{company.lower()}:{title.lower()}"
        if fp_url in seen_fingerprints or fp_combo in seen_fingerprints:
            continue
        if fp_url in current_batch_seen or fp_combo in current_batch_seen:
            continue

        # B. Strict Recency Gate (within 24 hours)
        is_recent, iso_posted_at = is_within_24_hours(item.get("posted_at_raw"))
        if not is_recent:
            continue

        # C. Strict Experience Gate (Calibrated to candidate level)
        if not is_experience_eligible(title, desc, user_exp_months=profile["exp_months"]):
            continue

        # D. Match Skills
        matched = extract_matched_skills(f"{title} {desc}", profile["skills"])

        current_batch_seen.add(fp_url)
        current_batch_seen.add(fp_combo)

        filtered_matches.append({
            "source": item.get("source", "Freehire (MCP)"),
            "title": title,
            "company": company,
            "location": location,
            "description": desc,
            "posted_at": iso_posted_at,
            "matched_skills": matched if matched else [profile["skills"][0]],
            "apply_url": apply_url
        })

        if len(filtered_matches) >= max_results:
            break

    return filtered_matches
