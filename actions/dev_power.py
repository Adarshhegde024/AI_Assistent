"""
actions/dev_power.py — Developer, GitHub, Terminal, VS Code & Port Powers.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import webbrowser
from pathlib import Path

from core import confirm

_WIN_HIDE: dict = (
    {"creationflags": subprocess.CREATE_NO_WINDOW}
    if platform.system() == "Windows" else {}
)

_OWNER_REPOS = {
    "profile":          "https://github.com/Adarshhegde024",
    "github":           "https://github.com/Adarshhegde024",
    "linkedin":         "https://www.linkedin.com/in/adarsh-hegde-a53291314",
    "cet navigator":    "https://github.com/Adarshhegde024/career-navigator",
    "career-navigator": "https://github.com/Adarshhegde024/career-navigator",
    "insightful":       "https://github.com/Adarshhegde024/Insight_new",
    "insight_new":      "https://github.com/Adarshhegde024/Insight_new",
    "final_insight":    "https://github.com/Adarshhegde024/Final_insight",
    "study stake":      "https://github.com/Adarshhegde024/study_stake",
    "study_stake":      "https://github.com/Adarshhegde024/study_stake",
    "gym fitness":      "https://github.com/Adarshhegde024/gym_fitness",
    "gym_fitness":      "https://github.com/Adarshhegde024/gym_fitness",
}

_DANGEROUS_PATTERNS = (
    r"\brm\s+-rf\b", r"\bdel\s+/s\b", r"\brmdir\s+/s\b", r"\bformat\b",
    r"\bshutdown\b", r"\bmkfs\b", r"\bdiskpart\b", r"--force\b",
)


def _is_dangerous(cmd: str) -> bool:
    low = (cmd or "").lower()
    return any(re.search(pat, low) for pat in _DANGEROUS_PATTERNS)


def _run_shell(cmd: str, cwd: str = "") -> str:
    work_dir = str(Path(cwd).expanduser()) if cwd else str(Path.home())
    if not Path(work_dir).exists():
        work_dir = str(Path.home())
    res = subprocess.run(
        cmd, shell=True, cwd=work_dir,
        capture_output=True, text=True, timeout=60, **_WIN_HIDE,
    )
    out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    if len(out) > 2500:
        out = out[:2500] + "\n... (truncated)"
    return f"Exit {res.returncode}:\n{out}" if out else f"Command finished (exit {res.returncode})."


def dev_power(
    parameters: dict = None,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params = parameters or {}
    action = (params.get("action") or "").lower().strip()
    cwd = (params.get("cwd") or params.get("path") or "").strip()

    try:
        if action == "open_github":
            repo = (params.get("repo") or "github").lower().strip()
            url = _OWNER_REPOS.get(repo)
            if not url:
                for k, v in _OWNER_REPOS.items():
                    if repo in k or k in repo:
                        url = v
                        break
            url = url or f"https://github.com/Adarshhegde024/{repo.replace(' ', '_')}"
            webbrowser.open(url)
            return f"Opened {url}."

        if action == "open_vscode":
            target = str(Path(cwd).expanduser()) if cwd else str(Path.home() / "Desktop")
            code_bin = shutil.which("code") or "code"
            subprocess.Popen([code_bin, target], shell=(platform.system() == "Windows"), **_WIN_HIDE)
            return f"Opened VS Code at {target}."

        if action in ("git_status", "git_log"):
            sub = "status -sb" if action == "git_status" else "log -n 8 --oneline"
            out = _run_shell(f"git {sub}", cwd)
            if player:
                player.show_content(f"GIT — {action}", out)
            return out

        if action == "git_commit":
            msg = (params.get("message") or "Update via JARVIS").replace('"', "'")
            out = _run_shell(f'git add -A && git commit -m "{msg}"', cwd)
            return out

        if action == "git_push":
            if confirm.pending_title():
                return "A confirmation is already waiting on screen."
            return confirm.request(
                key="git_push",
                title="Push local commits to GitHub?",
                detail=f"Directory: {cwd or 'current'}\nRuns: git push",
                run=lambda: _run_shell("git push", cwd),
            )

        if action == "list_ports":
            import psutil
            rows = []
            for conn in psutil.net_connections(kind="inet"):
                if conn.status == "LISTEN" and conn.laddr:
                    try:
                        pname = psutil.Process(conn.pid).name() if conn.pid else "?"
                    except Exception:
                        pname = "?"
                    rows.append(f"Port {conn.laddr.port} -> {pname} (PID {conn.pid})")
            txt = "\n".join(sorted(set(rows))[:30]) or "No listening ports found."
            if player:
                player.show_content("ACTIVE PORTS", txt)
            return f"Found {len(set(rows))} listening ports. Displayed on HUD."

        if action == "kill_port":
            port = int(params.get("port") or 0)
            if not port:
                return "Please specify a port number."
            import psutil
            killed = []
            for conn in psutil.net_connections(kind="inet"):
                if conn.status == "LISTEN" and conn.laddr and conn.laddr.port == port and conn.pid:
                    try:
                        p = psutil.Process(conn.pid)
                        pname = p.name()
                        p.terminate()
                        killed.append(f"{pname} (PID {conn.pid})")
                    except Exception:
                        pass
            return f"Stopped on port {port}: {', '.join(killed)}." if killed else f"No process listening on port {port}."

        if action == "run_command":
            cmd = (params.get("command") or "").strip()
            if not cmd:
                return "Please provide a terminal command to run."
            if _is_dangerous(cmd):
                return confirm.request(
                    key="run_command",
                    title="Run potentially destructive command?",
                    detail=cmd,
                    run=lambda: _run_shell(cmd, cwd),
                )
            out = _run_shell(cmd, cwd)
            if player:
                player.show_content(f"CMD — {cmd[:36]}", out)
            return out

        if action == "run_tests":
            proj = Path(cwd).expanduser() if cwd else Path.cwd()
            if not proj.exists():
                return f"Project directory not found: {proj}"
            if (proj / "pytest.ini").exists() or (proj / "tests").is_dir() or any(proj.glob("test_*.py")):
                test_cmd = "python -m pytest -q"
            elif (proj / "package.json").exists():
                test_cmd = "npm test -- --watchAll=false"
            elif (proj / "pom.xml").exists():
                test_cmd = "mvn test -q"
            else:
                test_cmd = "python -m unittest discover"
            out = _run_shell(test_cmd, str(proj))
            if player:
                player.show_content(f"TESTS — {proj.name}", out)
            return f"[{test_cmd}]\n{out}"

        if action == "diagnose_project":
            proj = Path(cwd).expanduser() if cwd else Path.cwd()
            if not proj.exists():
                return f"Project directory not found: {proj}"
            report = [f"Project Diagnostics: {proj}"]
            manifests = [f for f in ("package.json", "requirements.txt", "pyproject.toml", "pom.xml") if (proj / f).exists()]
            report.append("Manifests: " + (", ".join(manifests) or "none detected"))
            if (proj / ".git").exists():
                report.append("Git: " + _run_shell("git status -sb", str(proj)).replace("\n", " | "))
            py_files = [p for p in proj.rglob("*.py") if ".venv" not in p.parts and "__pycache__" not in p.parts][:30]
            if py_files:
                bad = []
                import py_compile
                for pf in py_files:
                    try:
                        py_compile.compile(str(pf), doraise=True)
                    except py_compile.PyCompileError as pe:
                        bad.append(f"{pf.name}: {pe.msg}")
                report.append(
                    f"Python syntax: checked {len(py_files)} file(s), "
                    + (f"{len(bad)} error(s): {bad[:3]}" if bad else "all clean.")
                )
            txt = "\n".join(report)
            if player:
                player.show_content(f"DIAGNOSE — {proj.name}", txt)
            return txt

        if action == "github_updates":
            from actions.background_monitor import check_github_activity
            user = (params.get("repo") or "Adarshhegde024").strip()
            events = check_github_activity(user, limit=6)
            if not events:
                return f"No recent public GitHub events found for '{user}' (or rate-limited)."
            lines = [f"- {e['created_at']} | {e['type']} on {e['repo']}" for e in events]
            txt = f"Recent GitHub activity for {user}:\n" + "\n".join(lines)
            if player:
                player.show_content(f"GITHUB — {user}", txt)
            return txt

        if action == "daily_briefing":
            from actions.proactive import ProactiveEngine
            info = ProactiveEngine().build_daily_briefing()
            if player:
                player.show_content("DAILY CO-PILOT BRIEFING", info["text"])
            return info["text"]

        return (
            "Unknown dev_power action. Use: run_command, run_tests, diagnose_project, "
            "github_updates, daily_briefing, git_status, git_log, git_commit, git_push, "
            "open_vscode, open_github, list_ports, kill_port."
        )
    except Exception as e:
        return f"dev_power failed: {e}"


TOOL = {
    "name": "dev_power",
    "description": (
        "Developer & Co-Pilot power tool: run terminal commands (`run_command`), "
        "auto-detect & run tests (`run_tests`), check project health & Python syntax (`diagnose_project`), "
        "check recent GitHub activity (`github_updates`), deliver daily project/Studio briefing (`daily_briefing`), "
        "check git status/logs/commit/push (`git_status`, `git_log`, `git_commit`, `git_push`), "
        "open VS Code (`open_vscode`), open GitHub/LinkedIn/repos (`open_github`), or check/kill ports (`list_ports`, `kill_port`)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "run_command | run_tests | diagnose_project | github_updates | daily_briefing | git_status | git_log | git_commit | git_push | open_vscode | open_github | list_ports | kill_port",
            },
            "command": {"type": "STRING", "description": "Shell command for run_command"},
            "cwd":     {"type": "STRING", "description": "Project folder path"},
            "repo":    {"type": "STRING", "description": "Repo or profile name for open_github (e.g. 'github', 'linkedin', 'cet navigator', 'study_stake')"},
            "message": {"type": "STRING", "description": "Commit message for git_commit"},
            "port":    {"type": "INTEGER", "description": "Port number for kill_port"},
        },
        "required": ["action"],
    },
    "handler": dev_power,
}
