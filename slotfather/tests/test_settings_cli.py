#!/usr/bin/env python3
"""`slotfather settings` (slotfather#27): every flow of the Settings panel through the CLI, in an isolated queue:
reading, a pending value's preview, an invalid value, a conflict, a read-only queue, a reset of one and of all."""
from __future__ import annotations

from pathlib import Path as _Path
import sys as _path_sys

_path_sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "src"))
import contextlib
import io
import json
import os
from typing import Any
from unittest import mock

from test_slotfather import SlotCase

from slotfather import cli as sf_cli
from slotfather import config as sf_config
from slotfather import settings_cli as sf_settings_cli


def rows(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["key"]: row for section in document["sections"] for row in section["settings"]}


class SettingsCliTests(SlotCase):
    def settings(self, *argv: str, code: int = 0, **env: str) -> dict[str, Any]:
        result = self.tool("settings", *argv, "--json", **env)
        self.assertEqual(code, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_it_lists_every_panel_row_with_its_status(self) -> None:
        document = self.settings()
        self.assertEqual((1, "slotfather", True, None),
                         (document["v"], document["tool"], document["writable"], document["reason"]))
        self.assertEqual(["capacity.mode", "capacity.slots", "capacity.gib_per_slot", "order.order", "order.safety",
                          "order.fallback", "order.overrun", "order.limit", "order.interactive", "order.batch",
                          "order.aging_batch", "order.aging_normal", "order.warn_wait", "order.reservation_timeout",
                          "order.memory_share", "order.memory_default_mb", "order.load_gate",
                          "order.idle_cpu", "order.idle_after", "order.yield_after"], list(rows(document)))
        status = {row["label"]: row["value"] for row in document["status"]}
        self.assertEqual("4 total · 4 free · 0 held · 0 waiting", status["slots"])
        self.assertEqual("4 slots · automatic, lower of the two budgets", status["capacity"])
        self.assertEqual("SLOTFATHER_CORES, SLOTFATHER_MEMORY_GIB", status["environment"])
        found = rows(document)
        self.assertEqual(("automatic", "default"), (found["capacity.mode"]["value"], found["capacity.mode"]["source"]))
        self.assertEqual({"capacity.mode": ["fixed"]}, found["capacity.slots"]["when"])
        self.assertEqual(48, found["capacity.slots"]["max"], "4 slots per core of 12")
        warn = found["order.warn_wait"]
        self.assertEqual(("duration", 1800.0, 1800.0, "never", "s", "default"),
                         (warn["type"], warn["value"], warn["default"], warn["zero"], warn["unit"], warn["source"]))
        self.assertEqual(4, document["basis"]["slots"])

    def test_reservation_timeout_uses_the_order_setting(self) -> None:
        key = "order.reservation_timeout"
        self.assertEqual(0, self.tool("order", "--reservation-timeout", "12m").returncode)
        row = rows(self.settings())[key]
        self.assertEqual(("duration", 720.0, "saved", "never"), (row["type"], row["value"], row["source"], row["zero"]))
        self.assertTrue(self.settings("check", key, "2m30s")["ok"])
        self.assertFalse(self.settings("check", key, "-1", code=2)["ok"])
        self.assertEqual(720.0, rows(self.settings())[key]["value"], "checking never saves")
        saved = self.settings("set", key, "0", "--revision", row["revision"])
        self.assertEqual("Saved · Reservation timeout never", saved["message"])
        self.assertEqual(0, rows(saved)[key]["value"])
        warning = rows(saved)[key]["warning"]
        self.assertIn("Older Slotfather clients may use Arrival order", warning)
        self.assertIn("reservation_timeout", warning)
        self.assertEqual(warning, next(item["value"] for item in saved["status"]
                                       if item["label"] == "compatibility"))
        self.assertEqual(warning, rows(self.settings())[key]["warning"])
        self.assertIn(warning, self.tool("order", "--reservation-timeout", "0").stderr)
        reset = self.settings("reset", key, "--revision", rows(saved)[key]["revision"])
        self.assertEqual((row["default"], "default"), (rows(reset)[key]["value"], rows(reset)[key]["source"]))

    def test_load_gate_uses_the_order_setting(self) -> None:
        key = "order.load_gate"
        row = rows(self.settings())[key]
        self.assertEqual(("number", 1.0, 1.0, "default", "never", "×"),
                         (row["type"], row["value"], row["default"], row["source"], row["zero"], row["unit"]))
        self.assertTrue(self.settings("check", key, "0.75")["ok"])
        self.assertFalse(self.settings("check", key, "-0.1", code=2)["ok"])
        saved = self.settings("set", key, "0.75", "--revision", row["revision"])
        self.assertEqual("Saved · CPU load gate 0.75×", saved["message"])
        self.assertEqual((0.75, "saved"), (rows(saved)[key]["value"], rows(saved)[key]["source"]))
        self.assertIn("load_gate", rows(saved)[key]["warning"])
        disabled = self.settings("set", key, "0", "--revision", rows(saved)[key]["revision"])
        self.assertEqual("Saved · CPU load gate never", disabled["message"])
        self.assertEqual(0.0, rows(disabled)[key]["value"])
        reset = self.settings("reset", key, "--revision", rows(disabled)[key]["revision"])
        self.assertEqual((1.0, "default"), (rows(reset)[key]["value"], rows(reset)[key]["source"]))
        self.assertNotIn("warning", rows(reset)[key])
        self.assertFalse(any(item["label"] == "compatibility" for item in reset["status"]))

    def test_the_environment_tightening_a_value_is_its_effective_value_and_source(self) -> None:
        found = rows(self.settings(SLOTFATHER_BACKFILL_SAFETY="5"))["order.safety"]
        self.assertEqual((3.0, 5.0, "env SLOTFATHER_BACKFILL_SAFETY"),
                         (found["value"], found["effective"], found["source"]))
        self.assertNotIn("effective", rows(self.settings(SLOTFATHER_BACKFILL_SAFETY="2"))["order.safety"],
                         "a looser value does not apply")

    def test_check_previews_what_a_capacity_would_do_and_saves_nothing(self) -> None:
        holder = self.request("holder", 3)
        self.started("holder")
        self.assertEqual({"ok": True, "error": None, "preview": "→ 2 slots · will drain 1: running work keeps its "
                          "slots", "slots": 2}, self.settings("check", "capacity.slots", "2"))
        waiter = self.request("waiter", 2)
        self.wait_for(lambda: "waiting: 2 slot(s) waiter" in self.status(), "the waiter to queue")
        self.assertEqual("→ 6 slots · will start 1 waiting", self.settings("check", "capacity.slots", "6")["preview"])
        self.assertEqual("→ 1 slot · will drain 2: running work keeps its slots",
                         self.settings("check", "capacity.mode", "memory", SLOTFATHER_MEMORY_GIB="4")["preview"])
        self.assertFalse((self.state / "capacity.json").exists())
        self.release("holder")
        self.release("waiter")
        for process in (holder, waiter):
            self.finish(process)

    def test_invalid_values_say_why_in_the_panels_words(self) -> None:
        for key, value, error in (("capacity.slots", "0", "Enter a whole number of slots, at least 1."),
                                  ("capacity.slots", "49", "At most 48 slots (4 per core)."),
                                  ("order.safety", "x", "Enter a number."),
                                  ("order.safety", "0.5", "Enter a number of at least 1."),
                                  ("capacity.gib_per_slot", "2", "GiB per slot applies in the Memory and CPU + "
                                   "memory modes; set capacity.mode first."),
                                  ("order.nothing", "1", "no setting 'order.nothing'; `slotfather settings --json` "
                                   "lists them")):
            with self.subTest(key=key, value=value):
                self.assertEqual({"ok": False, "error": error, "preview": None},
                                 self.settings("check", key, value, code=2))
                self.assertEqual({"ok": False, "error": error}, self.settings("set", key, value, code=2))
        self.assertFalse((self.state / "capacity.json").exists() or (self.state / "order.json").exists())

    def test_set_saves_through_the_queue_and_answers_with_the_settings(self) -> None:
        document = self.settings("set", "capacity.slots", "6")
        self.assertEqual((True, "Saved · capacity 6 slots"), (document["ok"], document["message"]))
        self.assertEqual(("fixed", 6, "saved"), (rows(document)["capacity.mode"]["value"],
                                                 rows(document)["capacity.slots"]["value"],
                                                 rows(document)["capacity.mode"]["source"]))
        self.assertEqual("6 slots (saved)", self.tool("slots").stdout.strip())
        document = self.settings("set", "capacity.mode", "memory")
        self.assertEqual(("memory", 4.0), (document["basis"]["mode"], document["basis"]["gib_per_slot"]))
        document = self.settings("set", "capacity.gib_per_slot", "8")
        self.assertEqual((8, 8), (document["basis"]["gib_per_slot"], document["basis"]["slots"]))
        document = self.settings("set", "order.warn_wait", "20m")
        self.assertEqual("Saved · Warn after waiting 1200 s", document["message"])
        self.assertEqual("saved", rows(document)["order.warn_wait"]["source"])
        self.assertEqual("Saved · Queue order Arrival", self.settings("set", "order.order", "window")["message"])
        self.assertEqual("Saved · Overtaking stops after never", self.settings("set", "order.limit", "0")["message"])
        self.assertIn("window: safety 3", self.tool("order").stdout)

    def test_a_stale_revision_is_a_conflict_and_answers_with_the_current_settings(self) -> None:
        token = rows(self.settings())["capacity.slots"]["revision"]
        self.assertEqual("absent", token)
        self.assertEqual(0, self.tool("slots", "5").returncode)  # another client meanwhile
        document = self.settings("set", "capacity.slots", "3", "--revision", token, code=3)
        self.assertEqual((False, True, 5), (document["ok"], document["conflict"], document["basis"]["slots"]))
        self.assertIn("capacity.json changed in another process; nothing was saved", document["error"])
        fresh = rows(document)["capacity.slots"]["revision"]
        self.assertTrue(fresh.startswith("sha256:"))
        self.assertEqual(3, self.settings("set", "capacity.slots", "3", "--revision", fresh)["basis"]["slots"])
        order = rows(self.settings())["order.safety"]["revision"]
        self.assertEqual(0, self.tool("order", "--safety", "4").returncode)
        self.settings("set", "order.safety", "2", "--revision", order, code=3)
        self.assertEqual(2.0, rows(self.settings("set", "order.safety", "2"))["order.safety"]["value"],
                         "without a revision order settings merge")

    def test_reset_one_setting_or_all(self) -> None:
        self.settings("set", "capacity.slots", "6")
        self.settings("set", "order.batch", "60")
        self.settings("set", "order.safety", "4")
        document = self.settings("reset", "order.batch")
        self.assertEqual(
            (1800.0, 4.0), (rows(document)["order.batch"]["value"], rows(document)["order.safety"]["value"])
        )
        self.assertEqual("fixed", document["basis"]["mode"])
        saved = json.loads((self.state / "order.json").read_text())
        self.assertNotIn("batch", saved, "a reset knob leaves order.json, as the panel's d does")
        self.settings("reset", "order.safety")
        # order, safety, fallback and overrun are always saved (state.save_order(), every slotfather reads them)
        self.assertEqual(3.0, json.loads((self.state / "order.json").read_text())["safety"])
        self.assertEqual("automatic", self.settings("reset", "capacity.slots")["basis"]["mode"])
        document = self.settings("reset", "--all")
        self.assertEqual("Saved · every setting at its default, capacity 4 slots", document["message"])
        self.assertFalse((self.state / "order.json").exists())

    def test_another_users_queue_is_read_only(self) -> None:
        self.settings("set", "capacity.slots", "6")
        before = sorted(p.name for p in self.state.rglob("*"))
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(os, "geteuid", return_value=os.geteuid() + 4242):
            for argv, code in ((["settings", "--json"], 0), (["settings", "set", "capacity.slots", "3", "--json"], 4),
                               (["settings", "reset", "--all", "--json"], 4)):
                with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(code, sf_cli.main(argv))
                reply = json.loads(out.getvalue())
                if code:
                    self.assertEqual(False, reply["ok"])
                    self.assertIn("belongs to uid", reply["error"])
                else:
                    self.assertFalse(reply["writable"])
                    self.assertIn("belongs to uid", reply["reason"])
                    self.assertFalse(any(row["writable"] for row in rows(reply).values()))
        self.assertEqual(before, sorted(p.name for p in self.state.rglob("*")))
        self.assertEqual("6 slots (saved)", self.tool("slots").stdout.strip())

    def test_capabilities_name_the_settings(self) -> None:
        found = json.loads(self.tool("capabilities", "--json").stdout)
        self.assertEqual({"versions": [1]}, found["dashboard"]["settings"])

    def test_usage_needs_json(self) -> None:
        self.assertEqual(0, self.tool("settings").returncode)
        self.assertEqual(2, self.tool("settings", "set", "capacity.slots", "--json").returncode)

    def test_settings_cli_direct_helpers_and_validation(self) -> None:
        self.assertEqual(("1.5", "1 slot", "3 slots"),
                         (sf_settings_cli.number(1.5), sf_settings_cli.plural(1, "slot"),
                          sf_settings_cli.plural(3, "slot")))
        self.assertEqual("", sf_settings_cli.drain_note(4, 2))
        self.assertIn("will drain 2", sf_settings_cli.drain_note(2, 4))
        self.assertEqual(2, sf_settings_cli.starts(4, 1, [2, 1, 2]))
        self.assertEqual(("→ 2 slots · will drain 1: running work keeps its slots", "warn"),
                         sf_settings_cli.effect(2, 3, [1]))
        self.assertEqual(("→ 4 slots · will start 1 waiting", "dim"),
                         sf_settings_cli.effect(4, 2, [2, 2]))
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(48, sf_settings_cli.most_slots())
            self.assertEqual((None, "Enter a number between 0 and 1."),
                             sf_settings_cli.parse("memory_share", "1.5", "automatic"))
            self.assertEqual((None, "Enter GiB per slot, more than 0."),
                             sf_settings_cli.parse("amount", "0", "memory"))
            self.assertEqual((90.0, ""), sf_settings_cli.parse("warn_wait", "1m30s", "automatic"))
            self.assertEqual(4, sf_settings_cli.capacity_slots("automatic", None))
            with self.assertRaisesRegex(sf_config.SlotError, "above the most the panel saves"):
                sf_settings_cli.capacity_value("memory", 0.5)
            fixed_basis = {"mode": "fixed", "slots": 6, "cpu_slots": 4, "cores": 12,
                           "memory_slots": None, "memory_gib": None, "gib_per_slot": None}
            filled = sf_settings_cli.filled_basis(fixed_basis)
            self.assertEqual((16, 64.0), (filled["memory_slots"], filled["memory_gib"]))
            unavailable = {
                label: val
                for label, val, _ in sf_settings_cli.status_rows(filled, None, where="~/.local/state/slotfather")
            }
            self.assertEqual("queue unavailable", unavailable["slots"])
            self.assertEqual({"capacity.json": None, "order.json": None}, sf_settings_cli.reset_change("--all"))
            with self.assertRaises(sf_settings_cli.Invalid):
                sf_settings_cli.reset_change("bad.key")
            for bad_argv in (["set", "capacity.slots", "4"], ["--json", "--revision"], ["--json", "unknown"]):
                with self.subTest(bad_argv=bad_argv), self.assertRaises(sf_config.SlotError):
                    sf_settings_cli.command(bad_argv)
