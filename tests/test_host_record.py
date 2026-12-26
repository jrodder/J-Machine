"""Spec §3: every inbound message ends in a named outcome, and a turn that
cannot be answered is not played. RNS is faked here; the live path is covered
by tests/network."""
import json
import tempfile
import unittest
from pathlib import Path

import jhost.host as host_mod
from jhost.host import Host


class Msg:
    """Stands in for an LXMessage handed to the delivery callback."""

    def __init__(self, text="look", boom=None):
        self.source_hash = b"\xab" * 16
        self.signature_validated = True
        self.unverified_reason = None
        self.packed = b""
        self._text, self._boom = text, boom

    def content_as_string(self):
        if self._boom:
            raise self._boom
        return self._text


class FakeRNS:
    class Identity:
        @staticmethod
        def recall(h):
            return None            # the network never tells us who sent it

    class Transport:
        awaited = []

        @staticmethod
        def await_path(h, timeout=None):
            FakeRNS.Transport.awaited.append(h)
            return False


class Record(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        games = Path(self.d.name) / "games"
        games.mkdir()
        self._real_rns = host_mod.RNS
        host_mod.RNS = FakeRNS
        self.host = Host(Path(self.d.name) / "data", games)

    def tearDown(self):
        host_mod.RNS = self._real_rns
        self.d.cleanup()

    def rows(self):
        p = Path(self.d.name) / "data" / "ledger.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()]

    def test_an_unanswerable_turn_is_recorded_and_not_played(self):
        # FakeRNS can never recall the sender. The old order fed the game and
        # autosaved the slot first, then threw the reply away: the player's
        # story advanced with nothing to show for it.
        self.host._on_message("zork1", Msg())
        states = [r["state"] for r in self.rows()]
        self.assertEqual(states, ["open", "abandoned"])
        self.assertEqual(self.rows()[-1]["why"], "no_recalled_identity")
        self.assertEqual(self.host.sessions, {})
        slot_dir = Path(self.d.name) / "data" / "saves"
        self.assertFalse(slot_dir.exists() and any(slot_dir.iterdir()),
                         "no save slot may be written for an unplayed turn")

    def test_an_exception_never_escapes_to_lxmf(self):
        # LXMF wraps handler calls in an except that logs one line; swallowing
        # it there is how a turn vanishes with no trace.
        self.host._on_message("zork1", Msg(boom=ValueError("bad payload")))
        states = [r["state"] for r in self.rows()]
        self.assertEqual(states, ["open", "abandoned"])
        self.assertIn("ValueError", self.rows()[-1]["why"])

    def test_every_inbound_gets_an_open_line_before_any_work(self):
        self.host._on_message("zork1", Msg())
        self.host._on_message("zork1", Msg())
        self.assertEqual([r["state"] for r in self.rows()],
                         ["open", "abandoned", "open", "abandoned"])

    def test_a_message_with_no_usable_source_is_not_recorded_as_a_turn(self):
        class Garbage:
            signature_validated = True
            unverified_reason = None
            packed = b""

            def content_as_string(self):
                return "look"

            @property
            def source_hash(self):
                raise TypeError("no hash")

        self.host._on_message("zork1", Garbage())
        self.assertFalse((Path(self.d.name) / "data" / "ledger.jsonl").exists())


if __name__ == "__main__":
    unittest.main()


class BanTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        root = Path(self.d.name)
        (root / "games").mkdir()
        self._real_rns = host_mod.RNS
        host_mod.RNS = FakeRNS
        self.host = Host(root / "data", root / "games")
        self.addCleanup(self.d.cleanup)
        self.addCleanup(setattr, host_mod, "RNS", self._real_rns)
        self.data = root / "data"

    def rows(self):
        p = self.data / "ledger.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()]

    def test_manual_ban_drops_before_any_ledger_or_save(self):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "banned.txt").write_text(
            "# operator list\n" + "ab" * 16 + "  # known sweeper\n")
        self.host._on_message("zork1", Msg())
        self.assertFalse((self.data / "ledger.jsonl").exists())

    def test_sweep_pattern_auto_bans_at_twentieth_distinct_game(self):
        for i in range(19):
            self.host._on_message(f"game{i}", Msg())
        self.assertEqual(
            sum(r["state"] == "open" for r in self.rows()), 19)
        self.host._on_message("game19", Msg())
        self.assertEqual(
            sum(r["state"] == "open" for r in self.rows()), 19,
            "triggering message must be dropped, not played")
        ban = (self.data / "banned.txt").read_text()
        self.assertIn("ab" * 16, ban)
        self.assertIn("# auto", ban)
        self.host._on_message("zork1", Msg())
        self.assertEqual(
            sum(r["state"] == "open" for r in self.rows()), 19)

    def test_sender_watch_returns_reason_and_expires_old_turns(self):
        w = host_mod.SenderWatch(window=60, sweep_games=3, flood=99)
        self.assertIsNone(w.note("a", "g1", now=0))
        self.assertIsNone(w.note("a", "g2", now=10))
        self.assertEqual(w.note("a", "g3", now=20),
                         "sweep: 3 games in 60s")
        # after the window the same three games are fresh again
        w = host_mod.SenderWatch(window=60, sweep_games=3, flood=99)
        w.note("a", "g1", now=0)
        w.note("a", "g2", now=10)
        self.assertIsNone(w.note("a", "g1", now=70))
        self.assertIsNone(w.note("a", "g2", now=80))
        self.assertEqual(w.note("a", "g3", now=90),
                         "sweep: 3 games in 60s")

    def test_flood_pattern_also_auto_bans(self):
        w = host_mod.SenderWatch(window=60, sweep_games=99, flood=3)
        self.assertIsNone(w.note("a", "g1", now=0))
        self.assertIsNone(w.note("a", "g1", now=1))
        self.assertEqual(w.note("a", "g1", now=2),
                         "flood: 3 messages in 60s")


class ContentBanTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        root = Path(self.d.name)
        (root / "games").mkdir()
        self._real_rns = host_mod.RNS
        host_mod.RNS = FakeRNS
        self.host = Host(root / "data", root / "games")
        self.addCleanup(self.d.cleanup)
        self.addCleanup(setattr, host_mod, "RNS", self._real_rns)
        self.data = root / "data"
        self.host.stories = {"zork1": Path(__file__).resolve().parent
                             / "corpus" / "zork1.z3"}
        self.garbage = "E1-(' (CE AJ 4(C) 'D1BJE 'DD'E1C2J)"

    def test_dictionary_judge_keeps_creative_commands_and_rejects_noise(self):
        for ok in ["look", "take leaflet", "examine mailbox", "n", "", "again"]:
            self.assertFalse(self.host._junk_input("zork1", ok), ok)
        for bad in [self.garbage, "look\nplease help me",
                    "zzzz qqqq", "x" * 201, None]:
            self.assertTrue(self.host._junk_input("zork1", bad), bad)

    def test_mixed_creative_play_does_not_trip_the_ratio(self):
        w = host_mod.SenderWatch(window=60, sweep_games=99, flood=99,
                                 junk_turns=4, junk_ratio=0.8)
        self.assertIsNone(w.note("a", "zork1", junk=True, now=0))
        self.assertIsNone(w.note("a", "zork1", junk=True, now=1))
        self.assertIsNone(w.note("a", "zork1", junk=True, now=2))
        # a real move keeps the invalid share below 80% at the threshold
        self.assertIsNone(w.note("a", "zork1", junk=False, now=3))
        self.assertEqual(w.note("a", "zork1", junk=True, now=4),
                         "garbled input: 4/5 lines in 60s")

    def test_garbled_play_auto_bans_after_thirty_bad_lines(self):
        for i in range(29):
            self.host._on_message("zork1", Msg(text=self.garbage))
        self.assertEqual(
            sum(json.loads(l)["state"] == "open"
                for l in (self.data / "ledger.jsonl").read_text().splitlines()),
            29)
        self.host._on_message("zork1", Msg(text=self.garbage))
        ban = (self.data / "banned.txt").read_text()
        self.assertIn("ab" * 16, ban)
        self.assertIn("garbled input", ban)
        self.assertEqual(
            sum(json.loads(l)["state"] == "open"
                for l in (self.data / "ledger.jsonl").read_text().splitlines()),
            29)
