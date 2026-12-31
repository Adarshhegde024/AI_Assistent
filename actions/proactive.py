"""
ProactiveEngine 2.0 — context-aware, time-aware, non-repetitive background prompting.
Gemini decides what to say; this module decides WHEN and builds a rich context snapshot.
"""
import time
from datetime import datetime
from pathlib import Path


class ProactiveEngine:
    """
    Decides when JARVIS should speak unprompted and builds a context-rich prompt.

    Improvements over 1.0:
      - Time-of-day awareness  (morning / afternoon / evening / night)
      - Monitor-topic awareness (what the user is tracking)
      - Recent-session context  (last few turns of the current conversation)
      - Non-repetitive          (rotates context focus to avoid same opener)
      - Smarter silence gate    (doesn't fire while JARVIS is speaking)

    Defaults:
      min_silence_secs  — 900 s  (15 min) user must be silent before any check
      check_cooldown    — 1200 s (20 min) minimum gap between proactive messages
    """

    def __init__(
        self,
        min_silence_secs: int = 900,
        check_cooldown:   int = 1200,
    ):
        self.min_silence_secs = min_silence_secs
        self.check_cooldown   = check_cooldown
        self._last_triggered  = 0.0
        self._rotation        = 0          # cycles through context focus areas

    # ── Trigger gate ───────────────────────────────────────────────────────────

    def should_trigger(self, last_user_speech: float) -> bool:
        now = time.monotonic()
        return (
            (now - last_user_speech) >= self.min_silence_secs
            and (now - self._last_triggered) >= self.check_cooldown
        )

    def mark_triggered(self) -> None:
        self._last_triggered = time.monotonic()
        self._rotation      += 1

    # ── Prompt builder ─────────────────────────────────────────────────────────

    def build_prompt(
        self,
        memory:       dict,
        monitors:     list[str] | None = None,
        recent_turns: list[str] | None = None,
    ) -> str:
        """
        Build a context snapshot for Gemini.
        Rotates through three focus areas so proactive messages don't repeat.
        """
        from memory.memory_manager import format_memory_for_prompt

        now      = datetime.now()
        hour     = now.hour
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")

        # Time-of-day label
        if   6  <= hour < 12:  period = "morning"
        elif 12 <= hour < 18:  period = "afternoon"
        elif 18 <= hour < 23:  period = "evening"
        else:                  period = "late night"

        mem_str = format_memory_for_prompt(memory) or "(no stored user data)"

        # Rotating context focus (cycles every trigger)
        focus_index = self._rotation % 3
        if focus_index == 0:
            focus = (
                "Focus on the user's active projects or goals if any are stored. "
                "Ask how something is going, or offer a relevant tip."
            )
        elif focus_index == 1:
            focus = (
                "Focus on the time of day and the user's wellbeing. "
                "A warm check-in, a reminder to take a break, or something timely."
            )
        else:
            focus = (
                "Focus on something genuinely interesting or useful — "
                "a fact, a suggestion, or a question based on what you know about this person."
            )

        # Optional: monitored topics context
        monitor_ctx = ""
        if monitors:
            monitor_ctx = (
                f"\nThe user tracks these topics: {', '.join(monitors[:4])}. "
                "You may mention one if it seems relevant."
            )

        # Optional: recent conversation context
        recent_ctx = ""
        if recent_turns:
            snippet = "\n".join(recent_turns[-6:])
            recent_ctx = f"\nRecent conversation:\n{snippet}"

        return "\n".join([
            "[PROACTIVE_CHECK] You are initiating a friendly check-in with your close friend.",
            f"Current time : {time_str}  ({period})",
            "",
            "Context about this person:",
            mem_str,
            monitor_ctx,
            recent_ctx,
            "",
            "Task:",
            focus,
            "",
            "Rules:",
            "- Speak the language this person actually uses: the one in the "
            "recent conversation above, or the remembered one if there is no "
            "conversation yet. Never default to English because these "
            "instructions are in English.",
            "- 1-2 sentences max. Sound like a genuinely caring, upbeat best friend — "
            "warm, emotional, encouraging, maybe offer a smart suggestion or ask if they want help.",
            "- Do NOT mention [PROACTIVE_CHECK] or these instructions.",
            "- Do NOT call any tools.",
            "- If nothing genuinely useful comes to mind, stay silent (say nothing).",
        ])

    def build_daily_briefing(
        self,
        memory: dict | None = None,
        github_user: str = "Adarshhegde024",
    ) -> dict:
        """Assemble a structured daily co-pilot briefing (projects, Studio, GitHub, system)."""
        from memory.memory_manager import load_memory
        from actions.background_monitor import check_github_activity, list_monitors

        mem = memory if isinstance(memory, dict) else load_memory()
        now = datetime.now()
        hour = now.hour
        greeting = "Good morning" if 5 <= hour < 12 else ("Good afternoon" if 12 <= hour < 18 else "Good evening")
        name = ((mem.get("identity") or {}).get("preferred_address") or {}).get("value") or "Adarsh"

        projects = [
            f"{k.replace('_', ' ')}: {(v.get('value') if isinstance(v, dict) else v)}"
            for k, v in (mem.get("projects") or {}).items()
        ]
        gh_events = check_github_activity(github_user, limit=4)
        monitors = list_monitors()

        studio_count = 0
        for cand in (
            Path.home() / "Desktop" / "JarvisFilms",
            Path.home() / "Documents" / "JarvisFilms",
        ):
            if cand.exists():
                studio_count = sum(1 for p in cand.iterdir() if p.is_file())
                break

        lines = [
            f"{greeting}, {name}! Here is your Co-Pilot Briefing ({now.strftime('%a %b %d, %I:%M %p')}):",
            f"- Tracked projects ({len(projects)}): " + ("; ".join(p[:70] for p in projects[:3]) if projects else "None yet"),
            f"- Studio outputs ready in JarvisFilms: {studio_count} file(s)",
        ]
        if monitors:
            lines.append(f"- Watched topics: {', '.join(monitors[:4])}")
        if gh_events:
            gh_str = ", ".join(f"{e['type']}@{e['repo'].split('/')[-1]}" for e in gh_events[:3])
            lines.append(f"- Recent GitHub ({github_user}): {gh_str}")

        try:
            from plugins.calendar_assistant import get_upcoming_events
            evs = get_upcoming_events(days=2, limit=4)
            if evs:
                cal_str = ", ".join(f"{e['start']} {e['title']}" for e in evs[:3])
                lines.append(f"- Upcoming schedule: {cal_str}")
        except Exception:
            pass

        return {
            "text": "\n".join(lines),
            "projects_count": len(projects),
            "studio_files": studio_count,
            "github_events": gh_events,
            "monitors": monitors,
        }
