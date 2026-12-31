"""Career & Interview Mentor plugin tailored to Adarsh's CSE profile & projects."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from core.llm_client import generate_resilient_text
from memory.memory_manager import load_memory


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


STATE_PATH = _base_dir() / "config" / "career_state.json"


def _get_gemini_key() -> str:
    try:
        return str(
            json.loads((_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8"))
            .get("gemini_api_key", "") or ""
        ).strip()
    except Exception:
        return ""


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(st: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")


def _profile_snapshot() -> str:
    mem = load_memory()
    ident = mem.get("identity") or {}
    projs = mem.get("projects") or {}
    notes = mem.get("notes") or {}
    edu = (ident.get("education") or {}).get("value", "B.E. CSE Student")
    skills = (notes.get("technical_skills_languages") or {}).get("value", "C, Java, Python, React, SQL")
    proj_lines = [
        f"- {k.replace('_', ' ')}: {(v.get('value') if isinstance(v, dict) else v)}"
        for k, v in list(projs.items())[:8]
    ]
    return f"Education: {edu}\nSkills: {skills}\nProjects:\n" + "\n".join(proj_lines)


def _scan_project_tree(path: Path) -> str:
    skip = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
    manifests = []
    files = []
    for root, dirs, fnames in os.walk(path):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
        for fn in sorted(fnames):
            fp = Path(root) / fn
            rel = str(fp.relative_to(path))
            files.append(rel)
            if fn in ("package.json", "requirements.txt", "pyproject.toml", "pom.xml", "readme.md", "README.md"):
                try:
                    manifests.append(f"=== {rel} ===\n" + fp.read_text(encoding="utf-8", errors="ignore")[:800])
                except Exception:
                    pass
            if len(files) >= 60:
                break
        if len(files) >= 60:
            break
    return "Files:\n" + "\n".join(files[:45]) + "\n\n" + "\n".join(manifests[:4])


PLUGIN = {
    "name": "career_mentor",
    "description": (
        "Personalized CSE career, technical interview, resume, and portfolio companion (`mock_interview`, "
        "`resume_bullets`, `generate_readme`, `study_plan`). Grounded in the owner's stored profile, "
        "skills, and GitHub/local projects (`CET Navigator`, `CloudGuard`, `Study Stake`, etc.)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["mock_interview", "resume_bullets", "generate_readme", "study_plan"],
                "description": "Career mentor action.",
            },
            "topic": {
                "type": "STRING",
                "description": "Interview or study topic (e.g. 'dsa', 'sql', 'java', 'react', 'dbms', 'os', 'projects').",
            },
            "difficulty": {
                "type": "STRING",
                "description": "Interview difficulty: 'easy', 'medium', or 'hard'.",
            },
            "user_answer": {
                "type": "STRING",
                "description": "Candidate's spoken/typed answer to evaluate against the active interview question.",
            },
            "project": {
                "type": "STRING",
                "description": "Project name (e.g. 'CloudGuard', 'CET Navigator') for resume bullets.",
            },
            "path": {
                "type": "STRING",
                "description": "Local project directory path (for generate_readme or code-backed resume_bullets).",
            },
            "save_readme": {
                "type": "BOOLEAN",
                "description": "If true and path is given, write README.md into the project directory (default false).",
            },
        },
        "required": ["action"],
    },
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = str(params.get("action") or "mock_interview").lower().strip()
    gk = _get_gemini_key()
    profile = _profile_snapshot()

    try:
        if action == "mock_interview":
            topic = (params.get("topic") or "projects").strip()
            diff = (params.get("difficulty") or "medium").strip().lower()
            ans = (params.get("user_answer") or "").strip()
            st = _load_state()
            last_q = st.get("last_question", "")

            if ans and last_q:
                prompt = (
                    f"You are a senior software engineer conducting a friendly technical interview.\n"
                    f"Candidate context:\n{profile}\n\n"
                    f"Previous Question ({st.get('topic', topic)}): {last_q}\n"
                    f"Candidate's Answer: {ans}\n\n"
                    "1. Give a crisp score out of 10 and 2 sentences of specific feedback (what was strong + what to sharpen).\n"
                    "2. Ask ONE logical follow-up interview question on the topic.\n"
                    "Keep it concise and conversational."
                )
                reply = generate_resilient_text(prompt, gemini_api_key=gk)
                st["last_question"] = reply.splitlines()[-1].strip() or reply
                _save_state(st)
                if player:
                    try:
                        player.show_content(f"INTERVIEW — {st.get('topic', topic).upper()}", reply)
                    except Exception:
                        pass
                return reply

            prompt = (
                f"You are a senior technical interviewer tailoring a {diff} mock interview question for this candidate:\n"
                f"{profile}\n\n"
                f"Requested topic: {topic}\n"
                "Ask ONE sharp, realistic technical interview question (no spoilers or solution yet). "
                "Keep it clear and 2-3 sentences max."
            )
            try:
                q_txt = generate_resilient_text(prompt, gemini_api_key=gk)
            except Exception:
                q_txt = (
                    f"Let's practice {topic} ({diff}): Walk me through the architecture, database schema, "
                    "and one performance bottleneck you solved in your CET Navigator or CloudGuard project."
                )
            _save_state({"topic": topic, "difficulty": diff, "last_question": q_txt})
            if player:
                try:
                    player.show_content(f"MOCK INTERVIEW ({topic.upper()})", q_txt)
                except Exception:
                    pass
            return q_txt

        if action == "resume_bullets":
            proj = (params.get("project") or "").strip()
            raw_path = (params.get("path") or "").strip()
            code_ctx = ""
            if raw_path and Path(raw_path).expanduser().is_dir():
                code_ctx = "\nProject structure:\n" + _scan_project_tree(Path(raw_path).expanduser())
            prompt = (
                f"Write 4 high-impact ATS resume bullet points using the STAR method (strong action verbs + engineering specifics).\n"
                f"Candidate profile:\n{profile}\n"
                f"Target project: {proj or 'highlight strongest 2 projects'}\n{code_ctx}"
            )
            bullets = generate_resilient_text(prompt, gemini_api_key=gk)
            if player:
                try:
                    player.show_content(f"RESUME BULLETS — {proj or 'PORTFOLIO'}", bullets)
                except Exception:
                    pass
            return bullets

        if action == "generate_readme":
            raw_path = (params.get("path") or "").strip()
            if not raw_path or not Path(raw_path).expanduser().is_dir():
                return "Please provide a valid project directory 'path' for generate_readme."
            p = Path(raw_path).expanduser()
            tree = _scan_project_tree(p)
            prompt = (
                f"Generate a clean, well-structured GitHub README.md for project '{p.name}'.\n"
                "Include: Title & 1-line summary, Key Features, Tech Stack, Architecture Overview, and Setup Commands.\n"
                f"Repository scan:\n{tree[:3500]}"
            )
            readme_md = generate_resilient_text(prompt, gemini_api_key=gk)
            if params.get("save_readme"):
                (p / "README.md").write_text(readme_md, encoding="utf-8")
            if player:
                try:
                    player.show_content(f"README — {p.name}", readme_md)
                except Exception:
                    pass
            return f"Generated README for '{p.name}' ({len(readme_md)} chars)." + (
                f" Saved to {p / 'README.md'}." if params.get("save_readme") else ""
            )

        if action == "study_plan":
            focus = (params.get("topic") or "DSA, Java/Python, SQL, and Full-Stack interview prep").strip()
            prompt = (
                f"Create a concise 7-day technical interview & project sprint plan tailored to:\n{profile}\n\n"
                f"Priority focus: {focus}\nKeep it practical (1-2 hours/day, concrete deliverables)."
            )
            plan = generate_resilient_text(prompt, gemini_api_key=gk)
            if player:
                try:
                    player.show_content("7-DAY STUDY SPRINT", plan)
                except Exception:
                    pass
            return plan

        return f"Unknown career_mentor action: '{action}'"
    except Exception as exc:
        return f"career_mentor '{action}' failed: {exc}"
