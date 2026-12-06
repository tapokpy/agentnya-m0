"""Targeted setup v0.2 tests using existing HTTP harness; no real providers."""
import itertools
import os
import sqlite3
import tempfile
import unittest

from test_m1 import Base, core, validate_schema, USER_B, BOT_B
import setup_flow


class SetupTests(Base):
    def request(self, token, method="GET", body=None, path="/setup"):
        return self.h.request(method, "/api/miniapp/v1" + path, body, token=token)[:2]

    def test_setup_resume_and_no_external_actions(self):
        token = self.h.login()
        status, view = self.request(token)
        self.assertEqual(status, 200)
        validate_schema(view, "SetupView")
        self.assertEqual(view["step"], "name")
        self.assertEqual(len(view["catalogue"]["styles"]), 5)
        for action, value, step in [
            ("save_name", "Тест", "needs"), ("save_needs", "Планирование", "style"),
            ("style_done", None, "google"), ("request_google", None, "todoist"),
            ("request_todoist", None, "first_action"), ("finish", None, "ready"),
        ]:
            body = {"expected_version": view["version"], "action": action}
            if value is not None:
                body["value"] = value
            status, new = self.request(token, "POST", body)
            self.assertEqual(status, 200, new)
            self.assertEqual(new["step"], step)
            validate_schema(new, "SetupView")
            self.assertEqual(new["connections"], {"google":"not_verified","todoist":"not_verified"})
            self.assertFalse(new["oauth_available"])
            self.assertEqual(self.request(token, "POST", body)[0], 409)
            self.assertEqual(self.request(token)[1], new)
            view = new
        self.assertEqual(view["google_choice"], "requested")
        self.assertEqual(view["task_service"], "todoist")
        self.assertEqual(self.h.prefs(token)["version"], 0)

    def test_skip_and_owner_isolation(self):
        token = self.h.login()
        other = self.h.login(USER_B, BOT_B)
        view = self.request(token)[1]
        for _ in range(6):
            status, view = self.request(token, "POST",
                {"expected_version": view["version"], "action": "skip"})
            self.assertEqual(status, 200, view)
        self.assertEqual(view["step"], "ready")
        self.assertEqual(self.request(other)[1]["step"], "name")
        self.assertEqual(self.request(None)[0], 401)

    def test_invalid_steps_and_forged_connections(self):
        token = self.h.login()
        for body in [
            {"expected_version":0,"action":"finish"},
            {"expected_version":0,"action":"save_name","value":"x","connections":{"google":"connected"}},
            {"expected_version":0,"action":"save_name","value":""},
            {"expected_version":True,"action":"skip"},
        ]:
            self.assertEqual(self.request(token, "POST", body)[0], 422)
        self.assertEqual(self.request(token)[1]["version"], 0)

    def test_all_60_settings_combinations(self):
        token = self.h.login()
        version = 0
        for style, detail, emoji in itertools.product(setup_flow.STYLES, setup_flow.DETAILS, setup_flow.EMOJI):
            status, prefs = self.request(token, "PATCH", {"expected_version":version,
                "style":style,"detail":detail,"emoji":emoji}, "/preferences")
            self.assertEqual(status, 200, prefs)
            validate_schema(prefs, "Preferences")
            self.assertEqual((prefs["style"],prefs["detail"],prefs["emoji"]), (style,detail,emoji))
            version += 1
            self.assertEqual(prefs["version"], version)
        self.assertEqual(version, 60)
        self.assertEqual(self.request(token, "PATCH", {"expected_version":0,"emoji":"none"}, "/preferences")[0], 409)
        self.assertEqual(self.request(token, "PATCH", {"expected_version":version,"emoji":"bad"}, "/preferences")[0], 422)
        self.assertEqual(self.request(token, "PATCH", {"expected_version":version,"reset_style":True,"emoji":"none"}, "/preferences")[0], 422)
        status, prefs = self.request(token, "PATCH", {"expected_version":version,"reset_style":True}, "/preferences")
        self.assertEqual(status, 200)
        self.assertEqual(prefs["emoji"], "medium")


class MigrationTests(unittest.TestCase):
    def test_old_profile_survives_and_new_owner_gets_medium(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.sqlite")
            ctx = core.Ctx("tenant", "agent", "1", "bot", 1)
            other = core.Ctx("tenant", "agent", "2", "bot", 2)
            with sqlite3.connect(path) as con:
                con.executescript(core.SCHEMA)
                con.execute("INSERT INTO preferences(tenant,agent,telegram_id,style,detail,custom_style,"
                            "version,applied_version,application_status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (*ctx.owner_key,"listener","brief","legacy",7,7,"applied",0))
            with core.Store(path) as store:
                prefs = core.PrefsService(store)
                self.assertEqual(prefs.get(ctx)["emoji"], "high")
                self.assertEqual(prefs.get(ctx)["style"], "listener")
                self.assertEqual(prefs.get(other)["emoji"], "medium")
                prefs.patch(ctx, {"expected_version":7,"emoji":"none"})
                setup_flow.SetupService(store, core.ApiError).advance(ctx,"Test",
                    {"expected_version":0,"action":"skip"})
            with core.Store(path) as store:
                self.assertEqual(core.PrefsService(store).get(ctx)["emoji"], "none")
                self.assertEqual(core.PrefsService(store).get(ctx)["custom_style"], "legacy")
                self.assertEqual(setup_flow.SetupService(store,core.ApiError).get(ctx,"Test")["step"],"needs")


if __name__ == "__main__":
    unittest.main()
