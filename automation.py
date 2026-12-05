"""Small, testable matchmaking and champion-select state machine."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Callable

from lcu import BANNABLE, CHAMP_SELECT, PICKABLE, READY_CHECK, LcuHttpError


ACTION_DELAY_MIN_SECONDS = 3.0
ACTION_DELAY_MAX_SECONDS = 5.0


def sample_action_delay() -> float:
    return random.uniform(ACTION_DELAY_MIN_SECONDS, ACTION_DELAY_MAX_SECONDS)


@dataclass(frozen=True)
class _PendingAction:
    key: tuple
    due_at: float


@dataclass(frozen=True)
class Settings:
    auto_accept: bool = False
    auto_pick: bool = False
    auto_ban: bool = False
    picks: tuple[int, ...] = (0, 0, 0)
    bans: tuple[int, ...] = (0, 0, 0)

    @classmethod
    def from_dict(cls, data: dict) -> Settings:
        if not isinstance(data, dict):
            raise ValueError("Configuração inválida.")
        defaults = cls()

        def toggle(key: str) -> bool:
            value = data.get(key, getattr(defaults, key))
            if type(value) is not bool:
                raise ValueError(f"{key} precisa ser verdadeiro ou falso.")
            return value

        def priorities(key: str) -> tuple[int, ...]:
            value = data.get(key, getattr(defaults, key))
            if not isinstance(value, (list, tuple)) or len(value) != 3:
                raise ValueError("Informe três posições para cada lista.")
            if any(type(item) is not int or not 0 <= item <= 999999 for item in value):
                raise ValueError("ID de campeão inválido.")
            selected = [item for item in value if item]
            if len(set(selected)) != len(selected):
                raise ValueError("Não repita um campeão na mesma lista.")
            return tuple(value)

        return cls(
            auto_accept=toggle("auto_accept"),
            auto_pick=toggle("auto_pick"),
            auto_ban=toggle("auto_ban"),
            picks=priorities("picks"),
            bans=priorities("bans"),
        )

    def to_dict(self) -> dict:
        return {
            "auto_accept": self.auto_accept,
            "auto_pick": self.auto_pick,
            "auto_ban": self.auto_ban,
            "picks": list(self.picks),
            "bans": list(self.bans),
        }


def _ids(values) -> set[int]:
    if not isinstance(values, list):
        return set()
    return {item for item in values if type(item) is int and item > 0}


def _positive_id(value) -> int:
    return value if type(value) is int and value > 0 else 0


def _actions(session: dict) -> list[dict]:
    groups = session.get("actions")
    if not isinstance(groups, list):
        return []
    return [
        action for group in groups if isinstance(group, list)
        for action in group if isinstance(action, dict)
    ]


def _team(session: dict, name: str) -> list[dict]:
    team = session.get(name)
    return [p for p in team if isinstance(p, dict)] if isinstance(team, list) else []


def _ally_pick_ids(session: dict, actions: list[dict]) -> set[int] | None:
    team = _team(session, "myTeam")
    ally_cells = {
        player["cellId"] for player in team if type(player.get("cellId")) is int
    }
    if not ally_cells:
        return None
    # A declared champion may appear either on the team roster or on the
    # player's pick action. Use both, but never infer allies from enemy actions.
    protected = {
        _positive_id(player.get(key))
        for player in team
        for key in ("championId", "championPickIntent")
    }
    protected.update(
        _positive_id(action.get("championId"))
        for action in actions
        if action.get("type") == "pick" and action.get("actorCellId") in ally_cells
    )
    return protected


def _available_choice(priorities, allowed: set[int], blocked: set[int]) -> int | None:
    return next((champion for champion in priorities
                 if champion > 0 and champion in allowed and champion not in blocked), None)


class AutomationEngine:
    def __init__(
        self,
        settings: Callable[[], Settings],
        log: Callable[[str], None],
        champion_name: Callable[[int], str] = str,
        clock: Callable[[], float] = time.monotonic,
        running: Callable[[], bool] = lambda: True,
        delay_sampler: Callable[[], float] = sample_action_delay,
    ):
        self.settings = settings
        self.log = log
        self.champion_name = champion_name
        self.clock = clock
        self.running = running
        self.delay_sampler = delay_sampler
        self.reset()

    def reset(self) -> None:
        self.phase = None
        self.ready_sent = False
        self.draft_id = None
        self.draft_phase = None
        self.hovered: dict[int, int] = {}
        self.completed: set[int] = set()
        self.retry_at: dict[tuple, float] = {}
        self.message_at: dict[tuple, float] = {}
        self._pending: _PendingAction | None = None
        self._pending_seen = False
        self._last_config: Settings | None = None

    def _reset_draft(self) -> None:
        self.hovered.clear()
        self.completed.clear()
        self.retry_at.clear()
        self.message_at.clear()
        self.draft_phase = None
        self._pending = None

    def _notice(self, key: tuple, message: str, cooldown: float = 8.0) -> None:
        now = self.clock()
        if now >= self.message_at.get(key, float("-inf")):
            self.log(message)
            self.message_at[key] = now + cooldown

    def _read(self, api, path):
        try:
            return api.get(path)
        except LcuHttpError as error:
            if error.status in (401, 403):
                raise
            if error.status not in (404, 409):
                self._notice(("read", path), str(error))
            return None

    def _allowed(self, api, path: str) -> set[int] | None:
        result = self._read(api, path)
        return _ids(result) if isinstance(result, list) else None

    def _wait_for_action(self, config: Settings, key: tuple, label: str) -> bool:
        """Schedule once for an eligible action; never sleep in the polling loop."""
        if self.settings() != config or not self.running():
            self._pending = None
            return False
        self._pending_seen = True
        now = self.clock()
        if self._pending is None or self._pending.key != key:
            delay = max(0.0, self.delay_sampler())
            due_at = max(now + delay, self.retry_at.get(key, float("-inf")))
            self._pending = _PendingAction(key, due_at)
            if due_at > now:
                self.log(f"{label}: aguardando {due_at - now:.1f}s.")
        return now >= self._pending.due_at

    def _write(self, api, config: Settings, key: tuple, method: str,
               path: str, body=None) -> bool:
        # Don't send an action if the user has switched a toggle or changed
        # preferences while we were waiting for the snapshot.
        if self.settings() != config or not self.running():
            self._pending = None
            return False
        now = self.clock()
        if (self._pending is None or self._pending.key != key
                or now < self._pending.due_at
                or now < self.retry_at.get(key, float("-inf"))):
            return False
        # Consume the scheduled delay for every attempt, even if the API
        # rejects it. A subsequent retry must schedule a fresh delay.
        self._pending = None
        self.retry_at[key] = now + 1.0
        try:
            api.request(method, path, body)
            return True
        except LcuHttpError as error:
            if error.status in (401, 403):
                raise
            self._notice(("write",) + key, f"Ação não confirmada: {error}.")
            return False

    def tick(self, api, phase: str) -> None:
        if phase != self.phase:
            self.reset()
            self.phase = phase
        config = self.settings()
        if config != self._last_config:
            self._pending = None
            self._last_config = config
        self._pending_seen = False
        try:
            if phase == "ReadyCheck" and config.auto_accept:
                self._ready_check(api, config)
            elif phase == "ChampSelect" and (config.auto_pick or config.auto_ban):
                self._champ_select(api, config)
        finally:
            # Cancel the timer when the ready check, turn, phase or eligibility
            # disappears. Never execute an action using an expired snapshot.
            if not self._pending_seen:
                self._pending = None

    def _ready_check(self, api, config: Settings) -> None:
        ready = self._read(api, READY_CHECK)
        if not isinstance(ready, dict):
            return
        if ready.get("state") != "InProgress":
            self.ready_sent = False
            return
        response = ready.get("playerResponse")
        if response in ("Accepted", "Declined"):
            self.ready_sent = True
        if response != "None" or self.ready_sent:
            return
        key = ("accept",)
        if not self._wait_for_action(config, key, "Aceite"):
            return
        if self._write(api, config, key, "POST", READY_CHECK + "/accept"):
            self.ready_sent = True
            self.log("Partida aceita automaticamente.")

    def _champ_select(self, api, config: Settings) -> None:
        session = self._read(api, CHAMP_SELECT)
        if not isinstance(session, dict):
            return
        local_cell = session.get("localPlayerCellId")
        timer = session.get("timer")
        if type(local_cell) is not int or local_cell < 0 or not isinstance(timer, dict):
            return
        phase = timer.get("phase")
        game_id = session.get("gameId")
        # A reconnect or consecutive drafts can reuse action IDs.
        if game_id and self.draft_id != game_id:
            self._reset_draft()
            self.draft_id = game_id
        elif phase == "PLANNING" and self.draft_phase not in (None, "PLANNING"):
            self._reset_draft()
        self.draft_phase = phase
        actions = _actions(session)
        mine = [
            a for a in actions
            if a.get("actorCellId") == local_cell
            and type(a.get("id")) is int
            and a.get("id") >= 0
            and a.get("completed") is False
        ]
        bans = session.get("bans")
        bans = bans if isinstance(bans, dict) else {}
        blocked_bans = _ids(bans.get("myTeamBans")) | _ids(bans.get("theirTeamBans"))
        blocked_bans |= {
            _positive_id(a.get("championId")) for a in actions
            if a.get("type") == "ban" and a.get("completed") is True
        }
        picked = {
            _positive_id(a.get("championId")) for a in actions
            if a.get("type") == "pick" and a.get("completed") is True
            and a.get("actorCellId") != local_cell
        }
        for player in _team(session, "myTeam") + _team(session, "theirTeam"):
            if player.get("cellId") != local_cell:
                picked.add(_positive_id(player.get("championId")))
        blocked_picks = blocked_bans | (set() if session.get("allowDuplicatePicks") is True else picked)

        # Planning is the declaration/hover window, before banning starts.
        # Use only priority #1, never lock an action in this phase.
        if phase == "PLANNING":
            if config.auto_pick and config.picks[0]:
                pick = next((a for a in mine if a.get("type") == "pick"), None)
                if pick is not None:
                    self._hover(api, config, pick, session, blocked_picks)
            return

        # Only complete a local, currently active action in a known draft phase.
        if phase not in ("BAN_PICK", "BAN", "PICK"):
            return
        active = sorted(
            (a for a in mine if a.get("isInProgress") is True),
            key=lambda a: 0 if a.get("type") == "ban" else 1,
        )
        for action in active:
            kind = action.get("type")
            if action["id"] in self.completed:
                continue
            if kind == "ban" and config.auto_ban and any(config.bans):
                # Never automatically ban a selected/intended ally champion.
                ally_intents = _ally_pick_ids(session, actions)
                if ally_intents is None:
                    self._notice(("ally-intents",), "Banimento: aguardando intenções dos aliados.")
                    return
                protected = set(config.picks) if config.auto_pick else set()
                self._complete(
                    api, config, action, config.bans, BANNABLE,
                    blocked_bans | picked | ally_intents | protected,
                    "Banimento",
                )
                return
            if kind == "pick" and config.auto_pick and any(config.picks):
                self._complete(
                    api, config, action, config.picks, PICKABLE,
                    blocked_picks, "Pick",
                )
                return

    def _hover(self, api, config, action, session, blocked) -> None:
        action_id = action["id"]
        champion = config.picks[0]
        if self.hovered.get(action_id) == champion or champion in blocked:
            return
        local = next((p for p in _team(session, "myTeam")
                      if p.get("cellId") == session["localPlayerCellId"]), {})
        if action.get("championId") == champion or local.get("championPickIntent") == champion:
            self.hovered[action_id] = champion
            return
        key = ("hover", action_id, champion)
        if not self._wait_for_action(config, key, "Pré-seleção"):
            return
        allowed = self._allowed(api, PICKABLE)
        # Some clients publish an empty availability list during planning.
        # A hover is non-final; let the client validate it in that case.
        if allowed and champion not in allowed:
            self._notice(("hover-unavailable", action_id),
                         f"Pré-seleção indisponível: {self.champion_name(champion)}.")
            return
        if self._write(api, config, key, "PATCH",
                       f"{CHAMP_SELECT}/actions/{action_id}",
                       {"championId": champion, "completed": False}):
            self.hovered[action_id] = champion
            self.log(f"Pré-seleção mostrada: {self.champion_name(champion)}.")

    def _complete(self, api, config, action, priorities, endpoint, blocked, label) -> None:
        action_id = action["id"]
        key = ("complete", action_id)
        if not self._wait_for_action(config, key, label):
            return
        allowed = self._allowed(api, endpoint)
        if allowed is None:
            self._notice(("availability", endpoint),
                         f"{label}: não foi possível confirmar os campeões disponíveis.")
            return
        if endpoint == BANNABLE:
            # A teammate can change the declared champion while the availability
            # request is in flight. Read the session again just before banning.
            latest = self._read(api, CHAMP_SELECT)
            if not isinstance(latest, dict):
                return
            if self.draft_id and latest.get("gameId") != self.draft_id:
                return
            latest_actions = _actions(latest)
            latest_cell = latest.get("localPlayerCellId")
            if latest_cell != action.get("actorCellId") or not any(
                candidate.get("id") == action_id
                and candidate.get("actorCellId") == latest_cell
                and candidate.get("type") == "ban"
                and candidate.get("isInProgress") is True
                and candidate.get("completed") is False
                for candidate in latest_actions
            ):
                return
            latest_intents = _ally_pick_ids(latest, latest_actions)
            if latest_intents is None:
                self._notice(("ally-intents",), "Banimento: aguardando intenções dos aliados.")
                return
            blocked = blocked | latest_intents
        champion = _available_choice(priorities, allowed, blocked)
        if champion is None:
            self._notice(("no-choice", action_id),
                         f"{label}: nenhuma preferência disponível; escolha manualmente.")
            return
        if self._write(api, config, key, "PATCH",
                       f"{CHAMP_SELECT}/actions/{action_id}",
                       {"championId": champion, "completed": True}):
            self.completed.add(action_id)
            self.log(f"{label} confirmado: {self.champion_name(champion)}.")
