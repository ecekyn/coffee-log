"""Ties it together: grinder starts -> look at the camera -> tick the log and say who, or ask."""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from . import db
from .config import Config
from .detector import Grind, GrindDetector, parse_watts
from .faces import Faces, Match
from .ha import HomeAssistant
from .turns import lead, whose_turn
from .withhuman import WithHuman

if TYPE_CHECKING:
    from .announce import Announcer

log = logging.getLogger(__name__)

ACTION_PREFIX = "COFFEE_"
NOT_COFFEE = "X"

# The name is said once the grinder stops, or after this long if it never seems to (the power
# sensor dropped out mid-grind, say), so nobody waits for it forever.
ANNOUNCE_MAX_WAIT_S = 120.0


class CoffeeService:
    def __init__(
        self,
        cfg: Config,
        log_: db.Log,
        faces: Faces | None,
        ha: HomeAssistant | None,
        wh: WithHuman | None = None,
        announcer: "Announcer | None" = None,
    ):
        self.cfg = cfg
        self.log = log_
        self.faces = faces
        self.ha = ha
        self.wh = wh
        self.announcer = announcer
        self.detector = GrindDetector(cfg.power_threshold_w, cfg.window, cfg.tz, timedelta(minutes=cfg.merge_minutes))
        self.round_brew_id: int | None = None
        self._tasks: set[asyncio.Task] = set()
        # Set while the grinder is quiet, so the announcement can wait for it to stop.
        self.grinder_quiet = asyncio.Event()
        self.announce_max_wait_s = ANNOUNCE_MAX_WAIT_S

    def now(self) -> datetime:
        return datetime.now(self.cfg.tz)

    # --- Home Assistant callbacks ---

    async def on_power_state(self, state: str | None, initial: bool) -> None:
        watts = parse_watts(state)
        grind = None
        if initial:
            self.detector.prime(watts)
        else:
            grind = self.detector.update(watts, self.now())
        if watts is not None:  # unavailable keeps the last known state, like the detector does
            if self.detector.running:
                self.grinder_quiet.clear()
            else:
                self.grinder_quiet.set()
        if grind:
            # Looking at the camera takes a few seconds; don't hold up the Home Assistant feed meanwhile.
            self._spawn(self.on_grind(grind))

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def on_notification_action(self, action: str) -> None:
        if not action.startswith(ACTION_PREFIX):
            return  # someone else's notification
        try:
            brew_id, choice = action.removeprefix(ACTION_PREFIX).split("_")
            brew_id = int(brew_id)
        except ValueError:
            return
        if choice == NOT_COFFEE:
            self.log.delete(brew_id)
            log.info("Brew %d removed from phone (not coffee)", brew_id)
        elif choice.isdigit() and int(choice) < len(self.cfg.people):
            person = self.cfg.people[int(choice)]
            self.log.set_person(brew_id, person, db.PHONE)
            log.info("Brew %d: %s, answered on phone", brew_id, person)
        await self.clear_question(brew_id)

    # --- the main flow ---

    async def on_grind(self, grind: Grind) -> None:
        if grind.new_round:
            brew = self.log.add(grind.at, None, db.PENDING)
            self.round_brew_id = brew.id
            log.info("Grinder started at %s, new coffee round #%d", grind.at.strftime("%H:%M"), brew.id)
        else:
            brew = self.log.get(self.round_brew_id) if self.round_brew_id else None
            if brew is None or brew.person is not None:
                return  # already know who made this round (or it was deleted)
            log.info("Grinder again for round #%d, taking another look", brew.id)

        match = await self.look(brew.id)
        log.info("Round #%d: %s", brew.id, match.reason)
        if match.person:
            self.log.set_person(brew.id, match.person, db.FACE, match.score)
            if self.announcer:
                self._spawn(self.announce(match.person))
            if not grind.new_round:
                await self.clear_question(brew.id)  # we asked after the first grind
        elif grind.new_round:
            await self.ask(brew.id, match)

    async def announce(self, person: str) -> None:
        """Say the name once the grinder has stopped; over the grinder nobody can hear it."""
        try:
            await asyncio.wait_for(self.grinder_quiet.wait(), self.announce_max_wait_s)
        except asyncio.TimeoutError:
            log.info("Grinder still seems to be on; announcing %s anyway", person)
        await self.announcer.say(person)

    async def look(self, brew_id: int) -> Match:
        if not self.faces or not self.ha:
            return Match(None)
        try:
            frames = await self.ha.frames(self.cfg.snapshot_count, self.cfg.snapshot_interval_s)
        except Exception as e:
            log.warning("Couldn't get a camera frame: %s", e)
            frames = []
        if self.cfg.keep_snapshots:
            self.cfg.snapshots_dir.mkdir(parents=True, exist_ok=True)
            for i, frame in enumerate(frames):
                (self.cfg.snapshots_dir / f"{brew_id}-{i}.jpg").write_bytes(frame)
        return await asyncio.to_thread(self.faces.identify, frames)

    async def ask(self, brew_id: int, match: Match) -> None:
        if self.wh:
            await self.ask_withhuman(brew_id, match)
            return
        if not self.ha or not self.cfg.notify_services:
            return
        actions = [{"action": f"{ACTION_PREFIX}{brew_id}_{i}", "title": p} for i, p in enumerate(self.cfg.people)]
        actions.append({"action": f"{ACTION_PREFIX}{brew_id}_{NOT_COFFEE}", "title": "Not coffee"})
        data = {"actions": actions, "tag": f"coffee-{brew_id}", "group": "coffee"}
        for service in self.cfg.notify_services:
            await self.ha.notify(service, f"Grinder's going ({match.reason}). Who's making it?", data, "☕ Who made coffee?")

    async def clear_question(self, brew_id: int) -> None:
        if self.wh:
            for q in self.log.questions(brew_id):
                if q.answer is None:
                    self.log.answer_question(q.request_id, "cancelled")
                    await self.wh.cancel(q.request_id)
        if not self.ha:
            return
        for service in self.cfg.notify_services:
            await self.ha.notify(service, "clear_notification", {"tag": f"coffee-{brew_id}"})

    # --- asking through withHuman ---

    async def ask_withhuman(self, brew_id: int, match: Match) -> None:
        """One request per person; whoever approves made it. Everyone denying means it wasn't coffee."""
        brew = self.log.get(brew_id)
        at = brew.ts.astimezone(self.cfg.tz).strftime("%H:%M")
        arguments = {"question": f"Did you make the {at} coffee?", "brewed_at": brew.ts.isoformat()}
        reasoning = (
            f"The grinder started at {at} and the camera couldn't tell who it was ({match.reason}). "
            "Approve if you made it, deny if you didn't."
        )
        for person in self.cfg.people:
            request = await self.wh.ask(brew_id, person, arguments, reasoning)
            if request:
                self._spawn(self.follow(self.log.add_question(request["id"], brew_id, person)))

    def resume(self) -> None:
        """After a restart, keep waiting on the questions nobody has answered yet."""
        if self.wh:
            for q in self.log.questions():
                self._spawn(self.follow(q))

    async def follow(self, q: db.Question) -> None:
        status = await self.wh.wait(q.request_id)
        brew = self.log.get(q.brew_id)
        if brew is None or brew.person is not None:
            return  # sorted out some other way meanwhile
        self.log.answer_question(q.request_id, status)
        if status == "approved":
            if await self.wh.consume(q.request_id):
                self.log.set_person(brew.id, q.person, db.PHONE)
                log.info("Brew %d: %s, answered on withHuman", brew.id, q.person)
                await self.clear_question(brew.id)
        elif status == "denied":
            answers = {x.person: x.answer for x in self.log.questions(brew.id)}
            if all(answers.get(p) == "denied" for p in self.cfg.people):
                self.log.delete(brew.id)
                log.info("Brew %d removed: nobody made it (not coffee)", brew.id)
        # expired or cancelled: it stays pending on the website

    # --- for the website ---

    def scoreboard(self) -> dict:
        people = self.cfg.people
        totals = self.log.totals()
        now = self.now()
        recent = self.log.recent(40)
        made_today = any(b.person and b.ts.astimezone(self.cfg.tz).date() == now.date() for b in recent)
        _, window_end = self.cfg.window
        leader, by = lead(people, totals)
        return {
            "people": people,
            "totals": {p: totals.get(p, 0) for p in people},
            "turn": whose_turn(people, totals, self.log.last_made()),
            "turn_when": "today" if not made_today and now.time() < window_end else "tomorrow",
            "lead": {"person": leader, "by": by},
            "recent": [b.as_json() for b in recent],
            "pending": [b.as_json() for b in self.log.pending()],
            "window": {"start": self.cfg.window_start, "end": self.cfg.window_end},
            "now": now.isoformat(),
            "status": {
                "home_assistant": bool(self.ha and self.ha.connected),
                "withhuman": self.wh is not None,
                "faces": self.faces is not None,
                "references": {p: len(self.faces.references.get(p, [])) for p in people} if self.faces else {},
            },
        }
