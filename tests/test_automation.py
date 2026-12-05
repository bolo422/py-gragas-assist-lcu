import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from automation import AutomationEngine, Settings, sample_action_delay
from lcu import BANNABLE, CHAMP_SELECT, DISABLED, GRID_CHAMPIONS, PICKABLE, READY_CHECK, LcuHttpError


def action(action_id, kind="pick", cell=0, active=True, completed=False, champion=0):
    return {
        "id": action_id, "type": kind, "actorCellId": cell,
        "isInProgress": active, "completed": completed, "championId": champion,
    }


def draft(*actions, phase="BAN_PICK", game=100, bans=None, team=None):
    return {
        "gameId": game, "localPlayerCellId": 0,
        "timer": {"phase": phase},
        "actions": [[a] for a in actions],
        "bans": {"myTeamBans": bans or [], "theirTeamBans": []},
        "myTeam": team or [{"cellId": 0, "championId": 0, "championPickIntent": 0}],
        "theirTeam": [],
    }


class FakeApi:
    def __init__(self, responses):
        self.responses = responses
        self.reads = []
        self.writes = []
        self.write_error = None
        self.before_read = None

    def get(self, path):
        self.reads.append(path)
        if self.before_read:
            self.before_read(path)
        value = self.responses.get(path)
        if isinstance(value, Exception):
            raise value
        return value

    def request(self, method, path, body=None):
        self.writes.append((method, path, body))
        if self.write_error:
            raise self.write_error
        return None


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.config = Settings(
            auto_accept=True, auto_pick=True, auto_ban=True,
            picks=(79, 64, 103), bans=(157, 777, 238),
        )
        self.messages = []
        self.now = 0.0
        self.engine = AutomationEngine(
            lambda: self.config, self.messages.append, clock=lambda: self.now,
            delay_sampler=lambda: 0.0,
        )

    def assert_patch(self, api, action_id, champion_id, completed=True):
        self.assertEqual(api.writes, [
            ("PATCH", f"{CHAMP_SELECT}/actions/{action_id}",
             {"championId": champion_id, "completed": completed}),
        ])

    def test_ready_check_accepts_once(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        self.engine.tick(api, "ReadyCheck")
        self.now = 3
        self.engine.tick(api, "ReadyCheck")
        self.assertEqual(api.writes, [("POST", READY_CHECK + "/accept", None)])
        self.engine.tick(api, "Matchmaking")
        self.engine.tick(api, "ReadyCheck")
        self.assertEqual(len(api.writes), 2)

    def test_ready_check_respects_toggle_and_existing_response(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        self.config = replace(self.config, auto_accept=False)
        self.engine.tick(api, "ReadyCheck")
        self.assertEqual(api.reads, [])
        self.config = replace(self.config, auto_accept=True)
        for response in ("Accepted", "Declined"):
            api.responses[READY_CHECK]["playerResponse"] = response
            self.engine.reset()
            self.engine.tick(api, "ReadyCheck")
        self.assertEqual(api.writes, [])

    def test_ready_check_retries_conflict_without_spam(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        api.write_error = LcuHttpError(409, "POST", READY_CHECK + "/accept")
        self.engine.tick(api, "ReadyCheck")
        self.now = 0.5
        self.engine.tick(api, "ReadyCheck")
        self.assertEqual(len(api.writes), 1)
        self.now = 1.1
        api.write_error = None
        self.engine.tick(api, "ReadyCheck")
        self.assertEqual(len(api.writes), 2)

    def test_first_pick_is_hovered_without_completion_in_planning(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(9, active=False), phase="PLANNING"),
            PICKABLE: [79, 64, 103],
        })
        self.engine.tick(api, "ChampSelect")
        self.now = 2
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 9, 79, completed=False)

    def test_hover_is_not_sent_when_disabled(self):
        self.config = replace(self.config, auto_pick=False)
        api = FakeApi({CHAMP_SELECT: draft(action(9), phase="PLANNING"), PICKABLE: [79]})
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_changing_first_pick_during_planning_updates_hover(self):
        api = FakeApi({CHAMP_SELECT: draft(action(9), phase="PLANNING"),
                       PICKABLE: [79, 64, 103]})
        self.engine.tick(api, "ChampSelect")
        self.config = replace(self.config, picks=(64, 79, 103))
        self.engine.tick(api, "ChampSelect")
        self.assertEqual([body["championId"] for _, _, body in api.writes], [79, 64])
        self.assertTrue(all(not body["completed"] for _, _, body in api.writes))

    def test_hover_does_not_replace_first_with_second(self):
        api = FakeApi({CHAMP_SELECT: draft(action(9), phase="PLANNING"), PICKABLE: [64, 103]})
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_existing_hover_is_not_repeated(self):
        api = FakeApi({CHAMP_SELECT: draft(
            action(9), phase="PLANNING",
            team=[{"cellId": 0, "championPickIntent": 79, "championId": 0}],
        ), PICKABLE: [79]})
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_pick_falls_back_when_first_banned(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(1), bans=[79]),
            PICKABLE: [79, 64, 103],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 1, 64)

    def test_pick_falls_back_when_other_player_already_picked(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(1), action(2, cell=2, completed=True, champion=79)),
            PICKABLE: [79, 103],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 1, 103)

    def test_pick_priority_and_single_completion(self):
        api = FakeApi({CHAMP_SELECT: draft(action(1)), PICKABLE: [103, 64, 79]})
        self.engine.tick(api, "ChampSelect")
        self.now = 5
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 1, 79)

    def test_respects_own_turn_and_completed_actions(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(1, cell=3), action(2, active=False),
                                action(3, completed=True, champion=79)),
            PICKABLE: [79],
        })
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_no_random_pick_and_no_pick_when_availability_unknown(self):
        api = FakeApi({CHAMP_SELECT: draft(action(1)), PICKABLE: [222, 2]})
        self.engine.tick(api, "ChampSelect")
        api.responses[PICKABLE] = LcuHttpError(404, "GET", PICKABLE)
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_ban_falls_back_around_banned_champion_and_ally_intent(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban"), bans=[157],
                                team=[{"cellId": 2, "championPickIntent": 777, "championId": 0}]),
            BANNABLE: [157, 777, 238],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 238)

    def test_ban_respects_pick_intent_from_allied_action(self):
        api = FakeApi({
            CHAMP_SELECT: draft(
                action(3, "ban"), action(4, cell=2, active=False, champion=157),
                team=[{"cellId": 0}, {"cellId": 2, "championPickIntent": 0, "championId": 0}],
            ),
            BANNABLE: [157, 777, 238],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 777)

    def test_ban_selects_before_confirmation_when_bannable_list_is_empty(self):
        # Regression: Poppy was hovered correctly, but selecting Zed was
        # previously left to the user despite all three ban preferences.
        self.config = replace(self.config, picks=(78, 0, 0), bans=(238, 17, 157))
        session = draft(action(3, "ban"), action(4, active=False, champion=78),
                        team=[{"cellId": 0, "championPickIntent": 78}])
        api = FakeApi({
            CHAMP_SELECT: session,
            BANNABLE: [],
            DISABLED: [],
            f"{GRID_CHAMPIONS}/238": {
                "id": 238, "disabled": False, "selectionStatus": {"isBanned": False},
            },
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 238, completed=False)
        # The client now exposes the same selection it would have exposed
        # after the player manually clicked the champion.
        session["actions"][0][0]["championId"] = 238
        api.responses[BANNABLE] = [238]
        self.now = 1.1
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/3", {"championId": 238, "completed": True},
        ))
        self.assertEqual(len(api.writes), 2)

    def test_ban_handles_nonmatching_or_string_availability(self):
        api = FakeApi({CHAMP_SELECT: draft(action(3, "ban")), BANNABLE: [1, 2]})
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 157, completed=False)
        self.engine.reset()
        api.writes.clear()
        api.responses[BANNABLE] = ["157", "777", "238"]
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 157)

    def test_ban_can_confirm_selected_preference_despite_empty_list(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban", champion=157)),
            BANNABLE: [],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 157)

    def test_ban_fallback_skips_protected_and_disabled_options(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban"), team=[
                {"cellId": 0}, {"cellId": 2, "championPickIntent": 157},
            ]),
            BANNABLE: [],
            DISABLED: [777],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 238, completed=False)

    def test_ban_fallback_respects_grid_selection_status(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban")),
            BANNABLE: [],
            f"{GRID_CHAMPIONS}/157": {
                "id": 157, "disabled": False, "selectionStatus": {"pickIntented": True},
            },
            f"{GRID_CHAMPIONS}/777": {
                "id": 777, "disabled": True,
            },
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 238, completed=False)

    def test_ban_fallback_never_confirms_an_unacknowledged_selection(self):
        api = FakeApi({CHAMP_SELECT: draft(action(3, "ban")), BANNABLE: []})
        for at in (0, 1.1, 2.2, 3.3, 4.4):
            self.now = at
            self.engine.tick(api, "ChampSelect")
        self.assertEqual([body["championId"] for _, _, body in api.writes], [157, 777, 238])
        self.assertTrue(all(not body["completed"] for _, _, body in api.writes))

    def test_ban_fallback_moves_to_next_if_selection_rejected(self):
        api = FakeApi({CHAMP_SELECT: draft(action(3, "ban")), BANNABLE: []})
        api.write_error = LcuHttpError(409, "PATCH", CHAMP_SELECT + "/actions/3")
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 157, completed=False)
        self.now = 1.1
        api.write_error = None
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/3", {"championId": 777, "completed": False},
        ))

    def test_ban_fallback_revalidates_turn_after_grid_lookup(self):
        session = draft(action(3, "ban"))
        api = FakeApi({CHAMP_SELECT: session, BANNABLE: []})
        def turn_ended(path):
            if path == f"{GRID_CHAMPIONS}/157":
                session["actions"][0][0]["isInProgress"] = False
        api.before_read = turn_ended
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_enemy_pick_intent_does_not_protect_a_ban(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban"), action(4, cell=8, active=False, champion=157)),
            BANNABLE: [157, 777, 238],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 157)

    def test_ban_rechecks_ally_intent_after_availability_request(self):
        session = draft(action(3, "ban"), team=[{"cellId": 0}, {"cellId": 2, "championPickIntent": 0}])
        api = FakeApi({CHAMP_SELECT: session, BANNABLE: [157, 777, 238]})
        def new_hover(path):
            if path == BANNABLE:
                session["myTeam"][1]["championPickIntent"] = 157
        api.before_read = new_hover
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 777)

    def test_ban_never_chooses_a_protected_champion_or_guesses(self):
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban"), team=[
                {"cellId": 0}, {"cellId": 1, "championPickIntent": 157},
                {"cellId": 2, "championPickIntent": 777},
                {"cellId": 3, "championPickIntent": 238},
            ]),
            BANNABLE: [157, 777, 238, 79],
        })
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])
        api.responses[CHAMP_SELECT]["myTeam"] = []
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_ban_does_not_cancel_own_pick_preference(self):
        self.config = replace(self.config, bans=(79, 157, 238))
        api = FakeApi({CHAMP_SELECT: draft(action(3, "ban")), BANNABLE: [79, 157, 238]})
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 157)

    def test_independent_ban_toggle(self):
        self.config = replace(self.config, auto_pick=False)
        api = FakeApi({
            CHAMP_SELECT: draft(action(3, "ban"), action(4, "pick", active=False)),
            BANNABLE: [777, 238],
        })
        self.engine.tick(api, "ChampSelect")
        self.assert_patch(api, 3, 777)
        self.config = replace(self.config, auto_pick=True, auto_ban=False)
        self.engine.reset()
        api.writes.clear()
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_new_draft_can_reuse_action_ids(self):
        api = FakeApi({CHAMP_SELECT: draft(action(1)), PICKABLE: [79]})
        self.engine.tick(api, "ChampSelect")
        api.responses[CHAMP_SELECT]["gameId"] = 555
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(len(api.writes), 2)

    def test_toggle_changed_while_waiting_prevents_mutation(self):
        api = FakeApi({CHAMP_SELECT: draft(action(1)), PICKABLE: [79]})
        def switch_off(path):
            if path == PICKABLE:
                self.config = replace(self.config, auto_pick=False)
        api.before_read = switch_off
        self.engine.tick(api, "ChampSelect")
        self.assertEqual(api.writes, [])

    def test_settings_validation(self):
        self.assertEqual(Settings.from_dict(self.config.to_dict()), self.config)
        with self.assertRaises(ValueError):
            Settings.from_dict({"picks": [79, 79, 0]})
        with self.assertRaises(ValueError):
            Settings.from_dict({"bans": [True, 0, 0]})
        with self.assertRaises(ValueError):
            Settings.from_dict({"auto_pick": "false"})


class DelayedAutomationTests(unittest.TestCase):
    def setUp(self):
        self.config = Settings(
            auto_accept=True, auto_pick=True, auto_ban=True,
            picks=(79, 64, 103), bans=(157, 777, 238),
        )
        self.messages = []
        self.now = 0.0
        self.running = True
        self.delay = Mock(return_value=4.0)
        self.engine = AutomationEngine(
            lambda: self.config, self.messages.append, clock=lambda: self.now,
            running=lambda: self.running, delay_sampler=self.delay,
        )

    def tick(self, api, phase, at):
        self.now = at
        self.engine.tick(api, phase)

    def test_production_delay_range(self):
        with patch("automation.random.uniform", return_value=3.7) as uniform:
            self.assertEqual(sample_action_delay(), 3.7)
            uniform.assert_called_once_with(3.0, 5.0)
        self.assertTrue(all(3.0 <= sample_action_delay() <= 5.0 for _ in range(100)))

    def test_accept_waits_once_without_resetting_on_every_poll(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        for at in (0.0, 0.5, 2.1, 3.99):
            self.tick(api, "ReadyCheck", at)
            self.assertEqual(api.writes, [])
        self.tick(api, "ReadyCheck", 4.0)
        self.tick(api, "ReadyCheck", 6.0)
        self.assertEqual(api.writes, [("POST", READY_CHECK + "/accept", None)])
        self.delay.assert_called_once_with()

    def test_each_accept_hover_ban_and_pick_has_a_separate_delay(self):
        self.delay.side_effect = [3.1, 4.7, 3.3, 4.1]
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        self.tick(api, "ReadyCheck", 0.0)
        self.tick(api, "ReadyCheck", 3.0)
        self.assertEqual(api.writes, [])
        self.tick(api, "ReadyCheck", 3.2)
        self.assertEqual(len(api.writes), 1)

        api.responses.update({
            CHAMP_SELECT: draft(action(9, active=False), phase="PLANNING"),
            PICKABLE: [79, 64, 103], BANNABLE: [157, 777, 238],
        })
        self.tick(api, "ChampSelect", 4.0)
        self.tick(api, "ChampSelect", 8.6)
        self.assertEqual(len(api.writes), 1)
        self.tick(api, "ChampSelect", 8.8)
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/9", {"championId": 79, "completed": False},
        ))

        api.responses[CHAMP_SELECT] = draft(action(3, "ban"), action(9, active=False))
        self.tick(api, "ChampSelect", 9.0)
        self.tick(api, "ChampSelect", 12.2)
        self.assertEqual(len(api.writes), 2)
        self.tick(api, "ChampSelect", 12.4)
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/3", {"championId": 157, "completed": True},
        ))

        api.responses[CHAMP_SELECT] = draft(action(9), action(3, "ban", completed=True, champion=157))
        self.tick(api, "ChampSelect", 13.0)
        self.tick(api, "ChampSelect", 17.0)
        self.assertEqual(len(api.writes), 3)
        self.tick(api, "ChampSelect", 17.2)
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/9", {"championId": 79, "completed": True},
        ))
        self.assertEqual(self.delay.call_count, 4)

    def test_retry_schedules_a_new_sample_after_http_conflict(self):
        self.delay.side_effect = [3.0, 5.0]
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        api.write_error = LcuHttpError(409, "POST", READY_CHECK + "/accept")
        self.tick(api, "ReadyCheck", 0.0)
        self.tick(api, "ReadyCheck", 3.0)
        self.assertEqual(len(api.writes), 1)
        api.write_error = None
        for at in (3.1, 4.5, 8.0):
            self.tick(api, "ReadyCheck", at)
            self.assertEqual(len(api.writes), 1)
        self.tick(api, "ReadyCheck", 8.2)
        self.assertEqual(len(api.writes), 2)
        self.assertEqual(self.delay.call_count, 2)

    def test_disabled_toggle_cancels_pending_accept(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        self.tick(api, "ReadyCheck", 0.0)
        self.config = replace(self.config, auto_accept=False)
        self.tick(api, "ReadyCheck", 1.0)
        self.tick(api, "ReadyCheck", 6.0)
        self.config = replace(self.config, auto_accept=True)
        self.tick(api, "ReadyCheck", 7.0)
        self.tick(api, "ReadyCheck", 10.9)
        self.assertEqual(api.writes, [])
        self.tick(api, "ReadyCheck", 11.0)
        self.assertEqual(len(api.writes), 1)
        self.assertEqual(self.delay.call_count, 2)

    def test_manual_response_and_ended_phase_cancel_ready_check(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        self.tick(api, "ReadyCheck", 0.0)
        api.responses[READY_CHECK]["playerResponse"] = "Accepted"
        self.tick(api, "ReadyCheck", 2.0)
        self.tick(api, "ReadyCheck", 5.0)
        self.assertEqual(api.writes, [])
        self.tick(api, "Matchmaking", 6.0)
        api.responses[READY_CHECK]["playerResponse"] = "None"
        self.tick(api, "ReadyCheck", 7.0)
        self.tick(api, "Matchmaking", 8.0)
        self.tick(api, "Matchmaking", 12.0)
        self.assertEqual(api.writes, [])

    def test_new_draft_reschedules_even_when_action_id_is_reused(self):
        api = FakeApi({CHAMP_SELECT: draft(action(1)), PICKABLE: [79, 64, 103]})
        self.tick(api, "ChampSelect", 0.0)
        api.responses[CHAMP_SELECT]["gameId"] = 200
        self.tick(api, "ChampSelect", 2.0)
        self.tick(api, "ChampSelect", 4.0)
        self.assertEqual(api.writes, [])
        self.tick(api, "ChampSelect", 6.0)
        self.assertEqual(len(api.writes), 1)
        self.assertEqual(self.delay.call_count, 2)

    def test_inactive_turn_cancels_and_returns_with_fresh_delay(self):
        api = FakeApi({CHAMP_SELECT: draft(action(1)), PICKABLE: [79, 64, 103]})
        self.tick(api, "ChampSelect", 0.0)
        api.responses[CHAMP_SELECT]["actions"][0][0]["isInProgress"] = False
        self.tick(api, "ChampSelect", 1.0)
        self.tick(api, "ChampSelect", 5.0)
        api.responses[CHAMP_SELECT]["actions"][0][0]["isInProgress"] = True
        self.tick(api, "ChampSelect", 6.0)
        self.tick(api, "ChampSelect", 9.9)
        self.assertEqual(api.writes, [])
        self.tick(api, "ChampSelect", 10.0)
        self.assertEqual(len(api.writes), 1)

    def test_ban_checks_current_ally_intents_after_waiting(self):
        session = draft(action(3, "ban"), team=[{"cellId": 0}, {"cellId": 2}])
        api = FakeApi({CHAMP_SELECT: session, BANNABLE: [157, 777, 238]})
        self.tick(api, "ChampSelect", 0.0)
        self.assertEqual(api.reads, [CHAMP_SELECT])
        session["myTeam"][1]["championPickIntent"] = 157
        self.tick(api, "ChampSelect", 2.0)
        self.tick(api, "ChampSelect", 4.0)
        self.assertEqual(api.writes, [
            ("PATCH", CHAMP_SELECT + "/actions/3", {"championId": 777, "completed": True}),
        ])

    def test_ban_selection_and_confirmation_each_wait_their_own_delay(self):
        session = draft(action(3, "ban"))
        api = FakeApi({CHAMP_SELECT: session, BANNABLE: []})
        self.tick(api, "ChampSelect", 0.0)
        self.tick(api, "ChampSelect", 3.99)
        self.assertEqual(api.writes, [])
        self.tick(api, "ChampSelect", 4.0)
        self.assertEqual(api.writes, [
            ("PATCH", CHAMP_SELECT + "/actions/3", {"championId": 157, "completed": False}),
        ])
        session["actions"][0][0]["championId"] = 157
        api.responses[BANNABLE] = [157]
        self.tick(api, "ChampSelect", 4.5)
        self.tick(api, "ChampSelect", 8.49)
        self.assertEqual(len(api.writes), 1)
        self.tick(api, "ChampSelect", 8.5)
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/3", {"championId": 157, "completed": True},
        ))
        self.assertEqual(self.delay.call_count, 2)

    def test_ban_does_not_confirm_if_ally_declares_staged_champion_during_delay(self):
        session = draft(action(3, "ban"), team=[{"cellId": 0}, {"cellId": 2}])
        api = FakeApi({CHAMP_SELECT: session, BANNABLE: []})
        self.tick(api, "ChampSelect", 0.0)
        self.tick(api, "ChampSelect", 4.0)
        session["actions"][0][0]["championId"] = 157
        self.tick(api, "ChampSelect", 4.5)
        session["myTeam"][1]["championPickIntent"] = 157
        self.tick(api, "ChampSelect", 8.5)
        self.assertEqual(api.writes[-1], (
            "PATCH", CHAMP_SELECT + "/actions/3", {"championId": 777, "completed": False},
        ))
        self.assertFalse(any(body["completed"] and body["championId"] == 157
                             for _, _, body in api.writes))

    def test_pick_rechecks_available_champions_after_waiting(self):
        session = draft(action(1))
        api = FakeApi({CHAMP_SELECT: session, PICKABLE: [79, 64, 103]})
        self.tick(api, "ChampSelect", 0.0)
        session["bans"]["theirTeamBans"] = [79]
        api.responses[PICKABLE] = [64, 103]
        self.tick(api, "ChampSelect", 4.0)
        self.assertEqual(api.writes, [
            ("PATCH", CHAMP_SELECT + "/actions/1", {"championId": 64, "completed": True}),
        ])

    def test_changing_settings_reschedules_hover(self):
        api = FakeApi({CHAMP_SELECT: draft(action(9), phase="PLANNING"), PICKABLE: [79, 64]})
        self.tick(api, "ChampSelect", 0.0)
        self.config = replace(self.config, picks=(64, 79, 103))
        self.tick(api, "ChampSelect", 2.0)
        self.tick(api, "ChampSelect", 4.0)
        self.assertEqual(api.writes, [])
        self.tick(api, "ChampSelect", 6.0)
        self.assertEqual(api.writes, [
            ("PATCH", CHAMP_SELECT + "/actions/9", {"championId": 64, "completed": False}),
        ])

    def test_shutdown_prevents_scheduled_write(self):
        api = FakeApi({READY_CHECK: {"state": "InProgress", "playerResponse": "None"}})
        self.tick(api, "ReadyCheck", 0.0)
        self.running = False
        self.tick(api, "ReadyCheck", 8.0)
        self.assertEqual(api.writes, [])


if __name__ == "__main__":
    unittest.main()
