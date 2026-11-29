import json
import logging
import re
import time
import imaplib
from email.message import EmailMessage
from datetime import datetime
from pathlib import Path
from typing import Dict, Any

from app.config import ROOT, settings
from app.services.llm import generate
from app.services.resume import extract_resume_text

logger = logging.getLogger(__name__)

DRAFT_DIR = ROOT / "data" / "drafts"
DRAFT_DIR.mkdir(parents=True, exist_ok=True)

# User's shareable Google Drive resume link configured from settings/.env
RESUME_DRIVE_LINK = getattr(settings, "resume_drive_url", "") or "https://drive.google.com/file/d/1W82kN6ccyPjqwZ_zUeNTXhVvVj0dyYtn/view?usp=sharing"


def extract_candidate_name(resume_text: str) -> str:
    """Extract candidate name from first lines of resume, with safe default."""
    lines = [l.strip() for l in resume_text.splitlines() if l.strip()]
    if lines:
        first = lines[0]
        if len(first.split()) <= 4 and not any(c in first.lower() for c in ["@", "http", "www", ":", "|", "curriculum", "resume", "page"]):
            return first.title()
    return "Durgesh Kumar"


def generate_template_draft(job: dict, resume_text: str = "") -> Dict[str, str]:
    """
    Deterministic, high-converting cold email template fallback.
    Mentions Siemens Technology and Services Pvt. Ltd. once in the body with clean formatting.
    """
    candidate_name = extract_candidate_name(resume_text) or "Durgesh Kumar"
    job_title = job.get("title", "Software Engineer").strip()
    company = job.get("company", "the team").strip()

    subject = f"Application / Inquiry: {job_title} — {candidate_name}"
    body = (
        f"Dear {company} Hiring Team,\n\n"
        f"I hope you are doing well.\n\n"
        f"I am reaching out to express my strong interest in the {job_title} opportunity at {company}. "
        f"I am currently working at Siemens Technology and Services Pvt. Ltd., where I focus on building scalable, "
        f"production-grade applications, writing clean and maintainable code, and delivering reliable features in fast-paced engineering environments.\n\n"
        f"For your review, you can access my resume here:\n"
        f"{RESUME_DRIVE_LINK}\n\n"
        f"I would welcome the opportunity to connect for a brief 10–15 minute conversation to discuss how my background "
        f"aligns with {company}'s engineering goals. Thank you for your time and consideration.\n\n"
        f"Best regards,\n"
        f"{candidate_name}\n"
        f"GitHub: https://github.com/Durgesh1008\n"
        f"LinkedIn: https://www.linkedin.com/in/durgesh-chaudhary-740971227/"
    )
    return {"subject": subject, "body": body}


def generate_draft(job: dict, resume_path: str) -> Dict[str, str]:
    """
    Generate a concise, professionally formatted cold outreach email.
    Uses LLM when available, seamlessly falling back to a structured template.
    """
    resume = ""
    if resume_path and Path(resume_path).exists():
        try:
            resume = extract_resume_text(resume_path)
        except Exception as e:
            logger.warning(f"Error reading resume at {resume_path}: {e}")

    if not resume:
        for alt in [
            ROOT / "app" / "Resume" / "CV-Durgesh.pdf",
            ROOT / "data" / "resume.pdf",
            Path(settings.resume_path)
        ]:
            if alt.exists():
                try:
                    resume = extract_resume_text(str(alt))
                    break
                except Exception:
                    pass

    if not resume:
        resume = (
            "Durgesh Kumar\n"
            "Current Organization: Siemens Technology and Services Pvt. Ltd.\n"
            "GitHub: https://github.com/Durgesh1008\n"
            "LinkedIn: https://www.linkedin.com/in/durgesh-chaudhary-740971227/"
        )

    candidate_name = extract_candidate_name(resume) or "Durgesh Kumar"
    job_title = job.get("title", "Software Engineer")
    company = job.get("company", "the team")
    description = job.get("description", "")[:4000]

    system_instruction = (
        "You are an expert executive copywriter and senior tech career coach. "
        "Write concise, professionally formatted cold outreach emails to tech recruiters or engineering leaders. "
        "Candidate details: Durgesh Kumar, currently working at Siemens Technology and Services Pvt. Ltd. "
        "Strict constraints: "
        "- Max 120 words. "
        "- Use clean paragraph spacing (blank line between greeting, intro/experience, resume link, CTA, and sign-off). "
        "- Mention 'Siemens Technology and Services Pvt. Ltd.' ONLY ONCE inside the body paragraph. Do NOT mention it anywhere else (not in subject, not in sign-off). "
        "- Do NOT list technical skills or tech stacks in the email body. "
        "- Do NOT mention '4 months' or experience duration. "
        "- Include this exact block for the resume link:\n"
        f"For your review, you can access my resume here:\n{RESUME_DRIVE_LINK}\n"
        "- Sign-off MUST strictly follow this exact format (no job title, no company name):\n"
        f"Best regards,\n{candidate_name}\n"
        "GitHub: https://github.com/Durgesh1008\n"
        "LinkedIn: https://www.linkedin.com/in/durgesh-chaudhary-740971227/\n"
        "- Output MUST be ONLY valid JSON with keys: 'subject' and 'body'."
    )

    prompt = f"""
Write a professionally formatted cold outreach email to a hiring manager or recruiter for the target role.

Candidate Details:
- Name: {candidate_name}
- Current Company (mention ONCE in body only): Siemens Technology and Services Pvt. Ltd.
- Resume Drive Link: {RESUME_DRIVE_LINK}
- GitHub: https://github.com/Durgesh1008
- LinkedIn: https://www.linkedin.com/in/durgesh-chaudhary-740971227/

Formatting & Content Rules:
1. Max 120 words with clean, scannable paragraph breaks.
2. Subject format: Application / Inquiry: {job_title} — {candidate_name}
3. Greeting: Dear {company} Hiring Team,
4. Mention "Siemens Technology and Services Pvt. Ltd." ONCE in the main body paragraph to establish current engineering background. Do NOT repeat the company name anywhere else.
5. Do NOT list skills or technologies from the resume.
6. Do NOT mention experience duration (e.g., months or years).
7. Include the resume link on its own line:
   For your review, you can access my resume here:
   {RESUME_DRIVE_LINK}
8. End with a polite call to action for a brief 10–15 minute conversation.
9. Sign-off MUST be exact (do NOT include company name or job title here):
   Best regards,
   {candidate_name}
   GitHub: https://github.com/Durgesh1008
   LinkedIn: https://www.linkedin.com/in/durgesh-chaudhary-740971227/
10. Output MUST be ONLY valid JSON with keys: "subject" and "body".

TARGET JOB:
Role: {job_title}
Company: {company}
Description:
{description}
"""

    try:
        raw = generate(prompt, system=system_instruction, temperature=0.2)
        raw_cleaned = re.sub(r"```json\s*", "", raw)
        raw_cleaned = re.sub(r"```\s*", "", raw_cleaned).strip()

        match = re.search(r"\{.*\}", raw_cleaned, re.DOTALL)
        if match:
            data = json.loads(match.group())
            subject = str(data.get("subject", f"Application / Inquiry: {job_title} — {candidate_name}")).strip()
            body = str(data.get("body", "")).strip()
            if subject and body:
                return {
                    "subject": subject,
                    "body": body
                }
    except Exception as exc:
        logger.warning(f"AI draft generation failed ({exc}). Falling back to template draft.")

    return generate_template_draft(job, resume)


def save_local_draft(job: dict, draft: dict, recipient: str = "") -> str:
    """Save the draft email locally in text format for manual inspection."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_company = re.sub(r"[^a-zA-Z0-9_-]+", "_", job.get("company", "Company"))[:30]
    safe_title = re.sub(r"[^a-zA-Z0-9_-]+", "_", job.get("title", "Role"))[:30]
    filename = f"{timestamp}_{safe_company}_{safe_title}.txt"

    file_path = DRAFT_DIR / filename
    content = (
        f"To: {recipient or 'recruiter@company.com'}\n"
        f"Subject: {draft['subject']}\n"
        f"Job Title: {job.get('title', '')}\n"
        f"Company: {job.get('company', '')}\n"
        f"Job URL: {job.get('url', '')}\n"
        f"Created At: {datetime.now().isoformat()}\n"
        f"---------------------------------------------------\n\n"
        f"{draft['body']}\n"
    )

    file_path.write_text(content, encoding="utf-8")
    logger.info(f"Saved local draft to {file_path}")
    return str(file_path.relative_to(ROOT))


def create_gmail_draft(draft: dict, recipient: str = "", job_url: str = "") -> Dict[str, Any]:
    """
    Create a draft directly in the user's Gmail Drafts folder using IMAP SSL.
    Uses 100% free Google App Passwords without requiring paid Workspace or OAuth servers.
    """
    user = settings.gmail_user
    password = settings.gmail_app_password

    if not user or not password:
        logger.info("Gmail credentials not configured. Skipping Gmail IMAP draft creation.")
        return {"created": False, "reason": "GMAIL_USER or GMAIL_APP_PASSWORD not set"}

    try:
        msg = EmailMessage()
        msg["From"] = user
        msg["To"] = recipient or ""
        msg["Subject"] = draft.get("subject", "Job Application")

        body_text = draft.get("body", "")
        if job_url:
            body_text += f"\n\n---\nTarget Job Reference: {job_url}"

        msg.set_content(body_text)

        imap_server = "imap.gmail.com"
        imap = imaplib.IMAP4_SSL(imap_server, 993)
        imap.login(user, password)

        folder = '"[Gmail]/Drafts"'
        flags = r"\Draft"
        date_time = imaplib.Time2Internaldate(time.time())

        status, _ = imap.append(folder, flags, date_time, msg.as_bytes())
        imap.logout()

        if status == "OK":
            logger.info("Successfully pushed draft directly into Gmail Drafts folder.")
            return {"created": True, "folder": "[Gmail]/Drafts"}
        else:
            return {"created": False, "reason": f"IMAP append returned status: {status}"}

    except Exception as e:
        logger.error(f"Failed to create Gmail draft via IMAP: {e}")
        return {"created": False, "reason": str(e)}


# Backward compatibility
save_draft = save_local_draft