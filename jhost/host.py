"""Reticulum game host (spec §3): one process, one RNS instance, one
LXMRouter per game (lxmf 1.1.1 allows one delivery identity per router —
verified spec §2), per-game persisted identity = the static per-game
address.

# ponytail: global lock, per-session locks if throughput matters
"""
import json
import os
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import RNS
from LXMF import LXMessage, LXMRouter

from zmach.io import Vocabulary
from zmach.memory import Memory
from zmach.storyfile import StoryFile
from zmach.strings import read_custom_tables

from . import guestbook
from . import window
from .ledger import Ledger
from .logs import LogFilter
from .rollup import (DAYS_FILE, merge as merge_days, newest as newest_day,
                     read_days, write_days)
from .probe import read_probe
from .protocol import (DEST_JSON, INPUT_CAP, PING, PING_ACK, FileSaveStore,
                       handle_message, ping_reply, player_stats, render_page,
                       render_stats, write_rns_config)


# Re-announce cadence default: 60 min (spec §3). RNS rate-limits announce
# rebroadcast to DEFAULT_AR_TARGET = 3600 s per destination
# (Interfaces/Interface.py:90); announcing more often than ~1/hour is
# treated as a rate violation and, after grace (5), the destination is
# blocked from rebroadcast for an hour (Transport.py:2234-2246) — so a
# faster cadence *reduces* visibility (meshchat stops seeing the node).
# 3600 s is the fastest safe cadence; startup announce + the ~11 s
# retransmit window cover initial discovery.
DEFAULT_ANNOUNCE_INTERVAL = 60 * 60

# A player has no reason to touch a fifth of the games in an hour; the
# sweep/scraper identity in the Dec 2026 logs did all 31 in 13-30 min.  The
# flood rule catches the same script when it parks on one game and loops.
# ponytail: in-memory sliding window, resets on the 6h restart; persist if
# a determined sweeper learns to stretch a pass across a restart.
SWEEP_GAMES = 20
SWEEP_WINDOW = 60 * 60
FLOOD_TURNS = 300
JUNK_TURNS = 30          # garbled/nonsense lines inside the window
JUNK_RATIO = 0.8         # ... and at least this share of all messages
BAN_FILE = "banned.txt"


class SenderWatch:
    """Per-sender recent-turn tracker used to auto-ban sweep/flood traffic.

    Pure apart from the lock: a sender is banned once the same identity has
    touched SWEEP_GAMES distinct games inside SWEEP_WINDOW, or has sent
    FLOOD_TURNS messages inside it. Returns the reason string on the crossing
    turn, so the caller can persist the ban and drop the message."""

    def __init__(self, window=SWEEP_WINDOW, sweep_games=SWEEP_GAMES,
                 flood=FLOOD_TURNS, junk_turns=JUNK_TURNS,
                 junk_ratio=JUNK_RATIO):
        self.window = window
        self.sweep_games = sweep_games
        self.flood = flood
        self.junk_turns = junk_turns
        self.junk_ratio = junk_ratio
        self._events = {}               # sender -> deque[(t, game, junk)]
        self._lock = threading.Lock()

    def note(self, sender, game, junk=False, now=None):
        now = time.time() if now is None else now
        cutoff = now - self.window
        with self._lock:
            dq = self._events.setdefault(sender, deque())
            dq.append((now, game, bool(junk)))
            while dq and dq[0][0] < cutoff:
                dq.popleft()
            n = len(dq)
            games = len({g for _, g, _ in dq})
            bad = sum(1 for _, _, j in dq if j)
            if len(self._events) > 4096:
                for key in list(self._events):
                    ev = self._events[key]
                    while ev and ev[0][0] < cutoff:
                        ev.popleft()
                    if not ev:
                        del self._events[key]
            reason = None
            if games >= self.sweep_games:
                reason = f"sweep: {games} games in {int(self.window)}s"
            elif n >= self.flood:
                reason = f"flood: {n} messages in {int(self.window)}s"
            elif bad >= self.junk_turns and bad >= self.junk_ratio * n:
                reason = f"garbled input: {bad}/{n} lines in {int(self.window)}s"
            if reason:
                del self._events[sender]
            return reason

# Propagation poll cadence default: 5 min. A player whose client cannot build
# a link to this host hands the turn to a propagation node instead -- that is
# what propagation nodes are for ("store and forward messages to users or
# endpoints that are not directly reachable at the time of message emission",
# LXMF doc). LXMF then waits for the RECIPIENT to ask: the router job loop
# never pulls inbound mail (LXMRouter.py jobs(), 880-912 -- outbound, link and
# store upkeep only), so a client app that never calls
# request_messages_from_propagation_node leaves the turn at the node forever.
# Without this poll those turns vanish with no trace on either side.
DEFAULT_PROPAGATION_PULL = 5 * 60
# The router's own pull state machine (LXMRouter PR_*); between these it is
# mid-download and a second request would reset the transfer progress.
PR_IN_FLIGHT = range(1, 7)   # PR_PATH_REQUESTED .. PR_RESPONSE_RECEIVED
RUN_TICK = 15                # run() resolution, independent of both cadences
HEALTH_INTERVAL = 60         # data/health.json rewrite cadence
ROLLUP_INTERVAL = 900        # day log fold: cheap, and keeps today at most
                             # 15 min behind the ledger

# lxmf 1.1.1 starts a fresh thread for every outbound stamp cost it learns and
# rewrites the router's ENTIRE stamp table inside that thread
# (LXMRouter.py:1027-1032), and the table is pruned only from __init__
# (LXMRouter.py:276) -- never while running. On the deployed host (one CPU
# core, one router per game, 31 games) that is a runaway which grows with
# uptime: measured 1.75 thread spawns per second, 99.4% of the core with no
# players online, 812 KB per game's table, and delivered == 0 for six straight
# days because Reticulum's link-establishment deadlines were never met. A
# restart took it to 14.9% and the tables grew back at ~78 KB/hour each.
# This host answers a handful of players, so it needs a handful of stamp
# costs, not one for every destination on the testnet: writes are batched to
# the run() tick, and the table is bounded by age during the run.
# ponytail: a shim over an upstream defect -- delete HostRouter and this pair
# of constants if a release fixes LXMRouter.py:1027 and prunes while running.
# A pruned entry is a hint, not a credential: a stamp cost is re-read from the
# destination's own announce on the next reply (LXMRouter.py:397, 1754), and
# this host registers its own destinations at stamp_cost=0, so evicting a
# player's cost mid-evening costs one lookup, never a turn.
STAMP_MAX_AGE = 15 * 60      # bounds the table: stamp rate x window
STAMP_FLUSH_INTERVAL = RUN_TICK
UPLINK_GRACE = 5 * 60     # interfaces connect at their own pace after a start
CHURN_PER_HOUR = 300.0    # ~17 reconnects/day was the historical baseline

# Sustained use of the box's core that counts as a fault. Not tidiness: the
# failure of 2026-11-23 was this process's own LXMF routers starving its own
# Reticulum of a one-core host, so no amount of CPUQuota or Nice= separates
# the thief from the victim -- they share an address space. The number has to
# be looked at from inside the process, because nothing else in the snapshot
# moves: it reported 10/10 interfaces online and probe_ok true while every
# player reply failed.
CPU_SATURATED = 80.0

# The outcome names are the ledger states verbatim, so a counter and a ledger
# line can never disagree about what happened to a message.
OUTCOMES = ("abandoned", "handed_off", "delivered", "propagated", "failed",
            "dropped")


def fresh_stats():
    """The health counters' shape, defined once so a running host and a bare
    one assembled without __init__ can never disagree about the keys."""
    stats = {"inbound": 0, "page_requests": 0, "page_errors": 0,
             "stats_requests": 0, "stats_errors": 0,
             "pings": 0, "acks": 0, "ping_unanswered": 0,
             "last_ping": None, "last_roundtrip_ok": None,
             "guest_requests": 0, "guest_posts": 0, "file_requests": 0,
             "announce_cycles": 0, "poll_cycles": 0, "last_inbound": None,
             "last_page": None, "last_stats": None,
             "last_announce": None, "last_poll": None}
    for outcome in OUTCOMES:
        stats[outcome] = 0
    return stats


class HostRouter(LXMRouter):
    """An LXMRouter that defers its stamp-table write (see STAMP_MAX_AGE).

    Only update_stamp_cost is overridden, and it does what the parent's first
    line does: record the cost. The parent's next two lines start a thread per
    cost to rewrite the whole table; the write happens instead on the run()
    tick, once per router per tick, from Host._flush_stamp_tables.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stamps_dirty = False

    def update_stamp_cost(self, destination_hash, stamp_cost):
        self.outbound_stamp_costs[destination_hash] = [time.time(), stamp_cost]
        self.stamps_dirty = True


def flush_stamp_table(router, max_age=STAMP_MAX_AGE):
    """Drop stamp costs older than max_age, then write the table once -- and
    only if it changed since the last flush. Returns whether it was written.

    Ages rather than counts bound the table: the mesh decides how many new
    stamp costs arrive per second, and a count cap would evict live peers
    during a busy hour.

    ponytail: the prune iterates a dict the library mutates from its own
    threads without a lock (its own clean_outbound_stamp_costs does the same),
    so a dictionary-changed-size RuntimeError is possible under a stamp flood.
    Host._flush_stamp_tables catches it and skips that router for one tick --
    the exposure is the library's, and closing it here would mean a lock the
    parent never takes.
    """
    now = time.time()
    table = router.outbound_stamp_costs
    stale = [dest for dest, entry in table.items() if now - entry[0] > max_age]
    for dest in stale:
        del table[dest]
    if not stale and not getattr(router, "stamps_dirty", False):
        return False
    router.stamps_dirty = False
    router.save_outbound_stamp_costs()
    return True


class Host:
    # /proc/self/stat over a shorter span than this is page-render noise, not
    # a measurement; the value from the last real window is kept instead
    CPU_MIN_SPAN = 10

    def __init__(self, data_dir, games_dir, name="🕹️ J-Machine Games 🕹️",
                 seed=None, port=4242, announce_interval=None,
                 propagation_node=None, propagation_pull=None):
        self.data_dir = Path(data_dir)
        self.games_dir = Path(games_dir)
        self.name = name
        self.seed = seed
        self.port = port
        self.announce_interval = (announce_interval
                                  if announce_interval is not None
                                  else DEFAULT_ANNOUNCE_INTERVAL)
        self.lock = threading.Lock()
        # A reply is a link transfer to the player. A phone on a slow mesh
        # often cannot hold that link open for a multi-packet transcript: the
        # link closes mid-transfer, LXMF exhausts its attempts and drops the
        # message -- the turn is played, the player sees nothing. With a node
        # set, a failed reply is handed to the LXMF network instead and the
        # player's own router holds it until their next inbox poll.
        self.propagation_node = (bytes.fromhex(propagation_node.replace(":", ""))
                                 if propagation_node else None)
        self.propagation_pull = (propagation_pull
                                 if propagation_pull is not None
                                 else DEFAULT_PROPAGATION_PULL)
        self.sessions = {}            # {(game, sender): GameState}
        self.store = FileSaveStore(self.data_dir / "saves")
        self.logfilter = None         # set in start(); RNS log destination
        self.routers = {}             # stem -> HostRouter
        self._cpu_sample = None       # (t, /proc/self/stat ticks) for cpu_pct
        self._cpu_pct_value = None
        self.identities = {}          # stem -> RNS.Identity (the mail's owner)
        self.destinations = {}        # stem -> delivery Destination
        self.stories = {}             # stem -> story Path
        self.manuals = {}             # stem -> games/<stem>.pdf Path
        # games/names.txt: 'stem=Display Title' lines, read once at startup.
        # Display only — identities, saves and stats stay keyed by stem, so a
        # title is never a migration. Same convention as <stem>.pdf: an asset
        # that sits next to the game it labels (both under gitignored games/).
        self.names = {}
        nf = self.games_dir / "names.txt"
        if nf.exists():
            for line in nf.read_text().splitlines():
                stem, eq, shown = line.partition("=")
                if eq and stem.strip() and not stem.lstrip().startswith("#"):
                    self.names[stem.strip()] = shown.strip()
        # one durable outcome per inbound message (spec §3, jhost/ledger.py)
        self.ledger = Ledger(self.data_dir / "ledger.jsonl")
        # the permanent day log, folded forward from the ledger on a timer
        self.days = read_days(self.data_dir / DAYS_FILE)
        self.rollup_error = None
        # current-state counters for data/health.json; the per-message detail
        # is the ledger, this is the snapshot a check reads without parsing it
        self.started = None
        self.stats = fresh_stats()
        # guestbook log + operator denylist (spec §6): plain files under
        # data/, read per request, so pruning/moderating needs no restart
        self.gb_log = self.data_dir / "guestbook.jsonl"
        self.gb_ban = self.data_dir / "guestbook-banned.txt"
        self.page_dest = None
        self.ban_file = self.data_dir / BAN_FILE
        self.ban_lock = threading.Lock()
        self.banned_seen = set()
        self.watch = SenderWatch()
        self._vocabs = {}

    # ------------------------------------------------ lifecycle
    def start(self):
        cfg_dir = self.data_dir / "rns"
        existed = (cfg_dir / "config").exists()
        write_rns_config(cfg_dir, "host", self.port)
        if not existed:
            print(f"jhost: scaffolded RNS config at {cfg_dir / 'config'} "
                  f"(loopback only) — add your transports there and "
                  f"restart", file=sys.stderr)
        # Own the RNS log line: hub churn is expected and voluminous, and at
        # that volume the journal hides the failures that matter (spec §5).
        self.logfilter = LogFilter()
        RNS.Reticulum(str(cfg_dir), logdest=self.logfilter.emit)

        page_ident = self._identity("page")
        self.page_dest = RNS.Destination(page_ident, RNS.Destination.IN,
                                         RNS.Destination.SINGLE,
                                         "nomadnetwork", "node")
        self.page_dest.register_request_handler(
            "/page/index.mu", self._page_handler,
            allow=RNS.Destination.ALLOW_ALL)
        # the board is a second path on the SAME page destination: a micron
        # form submits to its own link's path with the field data attached, so
        # posting and viewing need no new identity and no extra announce
        self.page_dest.register_request_handler(
            "/page/guestbook.mu", self._guest_handler,
            allow=RNS.Destination.ALLOW_ALL)
        # third path on the same page destination (no new identity, no new
        # announce): the activity breakdown the main page leaves off
        self.page_dest.register_request_handler(
            "/page/stats.mu", self._stats_handler,
            allow=RNS.Destination.ALLOW_ALL)

        for story in sorted(self.games_dir.glob("*.z[3458]")):
            self._add_game(story)

        self._announce_all()
        self._write_destinations()
        print(f"jhost: serving {len(self.routers)} game(s):",
              file=sys.stderr)
        for stem in sorted(self.destinations):
            d = self.destinations[stem]
            print(f"jhost:   {stem}: {RNS.prettyhexrep(d.hash)}",
                  file=sys.stderr)

    def run(self):
        """Block: re-announce on self.announce_interval (spec §3) and collect
        each game's propagated mail on self.propagation_pull. start() already
        announced, so both timers start from now."""
        now = time.time()
        self.started = now
        next_announce = now + self.announce_interval
        polling = bool(self.propagation_node and self.propagation_pull)
        next_pull = now if polling else None
        next_health = now
        next_rollup = now
        next_stamps = now
        while True:
            time.sleep(RUN_TICK)
            now = time.time()
            if now >= next_stamps:
                self._flush_stamp_tables()
                next_stamps = now + STAMP_FLUSH_INTERVAL
            if now >= next_health:
                self.write_health()
                next_health = now + HEALTH_INTERVAL
            if now >= next_rollup:
                self._advance_rollup()
                next_rollup = now + ROLLUP_INTERVAL
            if now >= next_announce:
                self._announce_all()
                next_announce = now + self.announce_interval
            if next_pull is not None and now >= next_pull:
                self._pull_propagation()
                next_pull = now + self.propagation_pull

    def _pull_propagation(self):
        """Ask the outbound propagation node for anything it is holding for
        each game identity. Anything it has arrives through the same
        register_delivery_callback path as a direct send, so _on_message needs
        no second entry point.

        One node, and only one: this collects what the node named by
        --propagation-node holds. A client that stored its turn on a different
        node is still out of reach -- the complete fix is for this host to run
        as a propagation node itself (enable_propagation) so players' clients
        have a node here to store to, which is an operator decision with disk
        and peering costs, not a default."""
        if self.propagation_node is None or not self.propagation_pull:
            return
        self.stats["poll_cycles"] += 1
        self.stats["last_poll"] = time.time()
        for stem in sorted(self.routers):
            router = self.routers[stem]
            if getattr(router, "propagation_transfer_state", 0) in PR_IN_FLIGHT:
                continue        # mid-download: a second request resets it
            try:
                router.request_messages_from_propagation_node(
                    self.identities[stem])
            except Exception as e:
                print(f"jhost: {stem}: propagation poll failed ({e})",
                      file=sys.stderr)
        print("jhost: polled propagation node for "
              f"{len(self.routers)} game(s)", file=sys.stderr)

    def _flush_stamp_tables(self):
        """One stamp-table write per router per tick, instead of one per stamp
        cost the mesh happens to announce (HostRouter, STAMP_MAX_AGE).

        One router failing must not stop the others: the table is a cache of
        postage prices, and losing it costs a re-learn, never a turn.
        """
        for stem in sorted(self.routers):
            try:
                flush_stamp_table(self.routers[stem])
            except Exception as e:
                print(f"jhost: {stem}: stamp table not saved ({e})",
                      file=sys.stderr)

    # ------------------------------------------------ internals
    def _identity(self, stem):
        """Persisted identity = stable address across restarts (spec §3:
        destination hash is a deterministic function of identity)."""
        p = self.data_dir / "identities" / stem
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            return RNS.Identity.from_file(str(p))
        ident = RNS.Identity()
        ident.to_file(str(p))
        return ident

    def _add_game(self, story):
        stem = story.stem
        ident = self._identity(stem)
        router = HostRouter(identity=ident,
                            storagepath=str(self.data_dir / "lxmf" / stem),
                            name=stem)
        if self.propagation_node:
            router.set_outbound_propagation_node(self.propagation_node)
        # stamp_cost=0: free to play (spec §9; stamps are PoW, no credits).
        # register_delivery_identity creates AND registers the lxmf/delivery
        # RNS destination and returns it (a second manual RNS.Destination for
        # the same identity raises "already registered" — verified 1.1.1)
        dl = router.register_delivery_identity(ident, display_name=stem,
                                               stamp_cost=0)
        router.register_delivery_callback(
            lambda msg: self._on_message(stem, msg))
        self.routers[stem] = router
        self.identities[stem] = ident
        self.destinations[stem] = dl
        self.stories[stem] = story
        manual = self.games_dir / f"{stem}.pdf"
        if manual.exists():
            # served from the PAGE destination (the public one) under the
            # /file path — NomadNet's convention for downloadable files
            # (NomadNet Guide: pages /page, files /file); exact-path handler
            # (RNS has no wildcards). Response is the canonical NomadNet
            # serve_file shape: [open file handle, {name: filename}] —
            # RNS turns that into a streaming Resource response with
            # metadata (Link.handle_request), and that is what the clients
            # expect (verified: NomadNet Node.py serve_file, meshchat's
            # NomadnetFileDownloader). auto_compress off: PDFs are binary.
            # ponytail: no per-request path validation beyond the exact
            # registered path (the handler map IS the allow-list)
            self.page_dest.register_request_handler(
                f"/file/{stem}.pdf", self._manual_handler(manual),
                allow=RNS.Destination.ALLOW_ALL, auto_compress=False)
            self.manuals[stem] = manual

    def _manual_handler(self, manual):
        def handler(path, data, request_id, remote_identity, requested_at):
            # the 5-parameter shape is required (RNS inspects the signature);
            # the response is the canonical NomadNet serve_file shape
            self.stats["file_requests"] += 1
            if not manual.exists():
                # registered at startup, so this only happens if the file went
                # away while running -- name it instead of a bare traceback
                print(f"jhost: manual {manual.name} is gone from {manual}",
                      file=sys.stderr)
            return [open(manual, "rb"), {"name": manual.name.encode()}]
        return handler

    def _page_handler(self, path, request_data, request_id,
                      remote_identity, requested_at):
        # RNS 1.5.0 response generators must take exactly 5 (or 6) params
        # (Link.handle_request inspects the signature — verified 1.5.0)
        self.stats["page_requests"] += 1
        self.stats["last_page"] = time.time()
        try:
            return self._render_page().encode()
        except Exception as e:
            # a page that fails to render otherwise looks exactly like a page
            # nobody asked for -- and it is the one thing a first-time visitor
            # uses, so count it and say it before RNS swallows it
            self.stats["page_errors"] += 1
            print(f"jhost: page render failed ({type(e).__name__}: {e})",
                  file=sys.stderr)
            raise

    def _render_page(self):
        games = [(stem, RNS.prettyhexrep(d.hash))
                 for stem, d in sorted(self.destinations.items())]
        # page is rendered per request (spec §6): stats computed fresh from
        # the slot tree — a file stat per player plus one small sidecar read,
        # no cache to invalidate
        stats = player_stats(self.store.root)
        page_hex = RNS.hexrep(self.page_dest.hash, delimit=False)
        # micron URL format (NomadNet Guide): <32-hex dest hash>:<path>
        # — rns:// URLs are for terminal tools (rngit/rnsh), not micron
        manuals = {s: f"{page_hex}:/file/{s}.pdf" for s in self.manuals}
        return render_page(self.name, games, stats, manuals=manuals,
                           guestbook=f"{page_hex}:/page/guestbook.mu",
                           names=self.names,
                           stats_page=f"{page_hex}:/page/stats.mu")

    def _stats_handler(self, path, request_data, request_id,
                       remote_identity, requested_at):
        """The activity page: totals, per game, recent days, and what happened
        to the replies. Rendered per request like the page and the board, and
        counted, because a link that returns nothing is indistinguishable from
        a node that is not answering (see _page_handler).

        The reply counts label their own window: the ledger is size-rotated, so
        an unlabelled count would read as all-time and then quietly shrink."""
        self.stats["stats_requests"] += 1
        self.stats["last_stats"] = time.time()
        try:
            ledger = self.ledger.path
            page_hex = RNS.hexrep(self.page_dest.hash, delimit=False)
            return render_stats(
                self.name, player_stats(self.store.root),
                activity=window.activity([ledger.with_name(ledger.name + ".1"),
                                          ledger]),
                back=f"{page_hex}:/page/index.mu",
                names=self.names, service=self._service(),
                days=self.days).encode()
        except Exception as e:
            # same reason _page_handler counts: RNS swallows a handler that
            # raises, so a broken stats page would look like nobody reading it
            self.stats["stats_errors"] += 1
            print(f"jhost: stats page render failed ({type(e).__name__}: {e})",
                  file=sys.stderr)
            raise

    def _guest_handler(self, path, request_data, request_id,
                       remote_identity, requested_at):
        """Board view, and the post target when a field came in. A micron
        submit arrives as request_data["field_message"] — that prefix is what
        both NomadNet (Browser.py:425-440) and meshchat (meshchat.py:2198-2212)
        send — so one handler serves both; request_data is b"" for a plain
        fetch, which is what the dict test separates. The 5-parameter shape is
        required (RNS 1.5.0 inspects the handler signature).

        remote_identity is None for most visitors while browsing (guestbook.py
        cites why), so an unidentified post is stored with who: null and reads
        as 'anon' — nobody gets turned away for not identifying."""
        self.stats["guest_requests"] += 1
        note = None
        if isinstance(request_data, dict) and "field_message" in request_data:
            who = (RNS.hexrep(remote_identity.hash, delimit=False)
                   if remote_identity is not None else None)
            note = guestbook.post(self.gb_log, self.gb_ban, who,
                                  request_data.get("field_message"))
        if note == "saved":
            self.stats["guest_posts"] += 1
        return guestbook.render(
            self.name, RNS.hexrep(self.page_dest.hash, delimit=False),
            guestbook.entries(self.gb_log), note).encode()

    def _sign(self, sender, line):
        """"sign: <line>" in any game conversation -> the same board, on the
        channel that always identifies its sender, so the reply can promise a
        verified tag (guestbook.py: the two message boards in the wild work the
        same way). Not advertised on the page; posting never requires it."""
        note = guestbook.post(self.gb_log, self.gb_ban, sender, line)
        if note != "saved":
            return guestbook.NOTES[note]
        return f"{guestbook.NOTES[note]} #{sender[:guestbook.TAG]}"

    def _record(self, seq, state, **fields):
        """The only place a message outcome is written: the ledger line and
        the health counter come from one call, so they cannot disagree."""
        self.ledger.close(seq, state, **fields)
        if state in OUTCOMES:
            self.stats[state] += 1

    def _is_banned(self, sender):
        """Read the operator denylist per message so adding/removing a line
        takes effect without a restart. Comments and blank lines ignored."""
        try:
            lines = self.ban_file.read_text().splitlines()
        except OSError:
            return False
        return sender in {ln.split("#", 1)[0].strip().lower()
                          for ln in lines if ln.strip()}

    def _ban_sender(self, sender, reason):
        with self.ban_lock:
            self.ban_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ban_file, "a", encoding="utf-8") as f:
                when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                f.write(f"{sender}  # auto {when}: {reason}\n")
        print(f"jhost: banned {sender} ({reason})", file=sys.stderr)

    def _vocab(self, stem):
        """Cached per-game dictionary for the content heuristic; None when the
        story is unavailable/corrupt, in which case we do not judge its text."""
        if stem in self._vocabs:
            return self._vocabs[stem]
        path = self.stories.get(stem)
        vocab = None
        if path is not None:
            try:
                story = StoryFile.load(str(path))
                probe = SimpleNamespace(
                    version=story.header.version, story=story,
                    mem=Memory(story), fwords=story.header.fwords)
                probe.zscii_extra, probe.alphabet = read_custom_tables(story)
                words = Vocabulary(probe)
                if words.map:
                    vocab = words
            except Exception:
                vocab = None
        self._vocabs[stem] = vocab
        return vocab

    def _junk_input(self, stem, content):
        """True for text a Z-machine parser cannot plausibly accept: invalid
        UTF-8, over the host cap, multiple non-empty lines, or a line whose
        words are not in this story's dictionary. Creative but parseable
        commands (and the host's own again/sign verbs) stay clean; empty lines
        are the valid status/first-contact probe."""
        if content is None:
            return True
        if content == "":
            return False
        text = content.strip()
        if not text:
            return False
        if len(content) > INPUT_CAP:
            return True
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if len(lines) != 1:
            return True
        line = lines[0]
        if line[:5].lower() == "sign:":
            return False
        vocab = self._vocab(stem)
        if vocab is None:
            return False
        words = []
        for _, word in vocab.split(line):
            if word in vocab.seps:
                continue
            words.append(word.lower())
        if not words:
            return True
        if words[0] == "again":
            return False
        return not all(w.isdigit() or vocab.lookup(w) for w in words)

    def _on_message(self, stem, msg):
        """One inbound message, from arrival to recorded outcome.

        The try/except is the point: LXMF calls this from its own delivery
        path and wraps the handler call in an except that logs one line
        (LXMessage.py:568-570 is the same shape), so an exception anywhere
        below is how a player sends a turn and hears nothing at all. Nothing
        here is allowed to escape unrecorded.
        """
        try:
            sender = msg.source_hash.hex()
        except Exception as e:
            print(f"jhost: {stem}: inbound message with unusable source "
                  f"({type(e).__name__}: {e}); ignored", file=sys.stderr)
            return
        short = sender[:guestbook.TAG]
        if self._is_banned(sender):
            if sender not in self.banned_seen:
                self.banned_seen.add(sender)
                print(f"jhost: ignoring banned sender {short}",
                      file=sys.stderr)
            return
        # A ping is answered before a record is opened, and opens none: no
        # ledger line, no session, no slot, no move counted. That is the design,
        # not an optimisation. An instrument that increments the numbers it
        # exists to check would be the third thing on the activity page lying
        # about players (the others being an unlabelled rotated window and a
        # self-reported health dot). The verb is matched exactly, never as a
        # prefix, so a player typing "ping the wizard" plays normally.
        try:
            content = msg.content_as_string()
            verb = (content or "").strip().lower()
        except Exception:
            content = None
            verb = ""
        if verb == PING:
            self._answer_ping(stem, msg)
            return
        if verb == PING_ACK or verb.startswith(PING_ACK + " "):
            # The only attestation of the outbound leg anywhere: the host cannot
            # see a player's client collect a reply, so an outside checker that
            # says "it arrived" is the evidence, and it is inbound traffic, so
            # it cannot be faked from this side.
            self.stats["acks"] += 1
            self.stats["last_roundtrip_ok"] = time.time()
            return
        junk = self._junk_input(stem, content)
        if content and content[:5].lower() == "sign:":
            junk = False
        reason = self.watch.note(sender, stem, junk=junk)
        if reason:
            self._ban_sender(sender, reason)
            return
        seq = self.ledger.open(stem, short)
        self.stats["inbound"] += 1
        self.stats["last_inbound"] = time.time()
        try:
            self._serve(stem, sender, short, msg, seq)
        except Exception as e:
            self._record(seq, "abandoned", why=f"{type(e).__name__}: {e}")
            print(f"jhost: {stem}/{short}: message failed before any reply "
                  f"({type(e).__name__}: {e})", file=sys.stderr)

    def _answer_ping(self, stem, msg):
        """Reply to an external check without touching a player's data.

        The reply needs what a turn needs: a recalled identity to address. An
        un-recallable source is counted and said out loud, because "nobody could
        reach them" and "nobody checked" must not become the same observation."""
        self.stats["pings"] += 1
        self.stats["last_ping"] = time.time()
        src = RNS.Identity.recall(msg.source_hash)
        if src is None:
            RNS.Transport.await_path(msg.source_hash, timeout=15)
            src = RNS.Identity.recall(msg.source_hash)
        if src is None:
            self.stats["ping_unanswered"] += 1
            print("jhost: ping could not be answered (sender identity "
                  "unknown); round trip not possible", file=sys.stderr)
            return
        payload = ping_reply(self.ledger.boot, len(self.stories)).encode()
        dest = RNS.Destination(src, RNS.Destination.OUT,
                               RNS.Destination.SINGLE, "lxmf", "delivery")
        m = LXMessage(dest, self.destinations[stem], content=payload,
                      title=stem)
        self.routers[stem].handle_outbound(m)

    def _service(self):
        """The facts behind the status pill, read from the same readiness
        snapshot health.json carries, so the page and the file never hold two
        opinions about what is wrong."""
        h = self.readiness()
        return {"faults": self._faults(h),
                "verified_at": self._verified_at(h)}

    def _faults(self, h):
        """The verdict on a readiness snapshot, split out from _service so the
        rules can be pointed at a captured set of numbers as well as at a live
        host -- the arithmetic that stayed silent through a six-day outage is
        worth being able to run against the numbers from that outage."""
        faults = []
        if h["games_missing_story"]:
            faults.append("story file missing: "
                          + ", ".join(h["games_missing_story"][:3]))
        if not h["saves_writable"]:
            faults.append("save store is not writable")
        if h["ledger_unresolved"]:
            faults.append(f"{h['ledger_unresolved']} turns with no outcome")
        # Both rules below are about a process that has been running long enough
        # for its uplinks to have connected, and a host that has not entered
        # run() yet has no uptime to judge, so it counts as just started.
        since = max(time.time() - (self.started or time.time()), 1.0)
        if h["interfaces_total"] and not h["interfaces_online"]:
            faults.append("no interface online")
        elif (h["interfaces_total"] > h["interfaces_online"]
                and since > UPLINK_GRACE):
            # "Is any uplink up" was the only question asked, so a node running
            # on 8 of 10 looked fine (2026-11-23): two hubs were resetting us
            # every few seconds and both had hit "experienced an unrecoverable
            # error and is being torn down. Restart Reticulum to attempt to open
            # this interface again". RNS cannot reopen one, so a lost uplink
            # stays lost until this process restarts, and nothing else in a
            # snapshot moves while a node gets deader by one hub at a time.
            faults.append(f"{h['interfaces_total'] - h['interfaces_online']} "
                          f"of {h['interfaces_total']} uplinks down "
                          "(RNS cannot reopen one; needs a restart)")
        # Those resets are suppressed from the journal by design (jhost/logs.py)
        # so health.json's counters are the only place the churn exists, and no
        # rule read them: ~1,900 reconnects in 83 minutes, against a historical
        # 17 a day, was invisible to a green light.
        churn = sum((h.get("log_suppressed") or {}).values())
        if since > UPLINK_GRACE and churn / since * 3600.0 > CHURN_PER_HOUR:
            faults.append(f"uplink churn: {int(churn / since * 3600.0)} "
                          "reconnects/errors per hour since start")
        errs = h["page_errors"] + h["stats_errors"]
        if errs:
            faults.append(f"{errs} page render failure{'s' if errs > 1 else ''}")
        # Whether a reply actually reached a player is the question the pill
        # was not asking (2026-11-23): it stayed green for six days while every
        # turn ended `lost over link`, because every check here is a capability
        # check and the counters that named the outage were already being
        # written and never read. A ratio, not a rate, so a node with no
        # players stays green. handed_off is not a loss (it means handed to the
        # mesh) and propagated means a node holds the reply for the player.
        lost = h["failed"] + h["dropped"] + h["abandoned"]
        reached = h["delivered"] + h["propagated"]
        if lost and lost > reached:
            faults.append(f"{lost} repl{'y' if lost == 1 else 'ies'} lost to "
                          f"the mesh, {reached} reached a player")
        cpu = h.get("cpu_pct")
        if cpu is not None and cpu > CPU_SATURATED:
            faults.append(f"host CPU saturated ({cpu}% of one core)")
        # A failed external check is a fault only until a later round trip
        # succeeds; after that it is history, and history belongs in the ledger,
        # not on the face of the page. Without this rule the pill would sit on
        # whichever verdict arrived first.
        if (h.get("probe_ok") is False
                and (h.get("probe_t") or 0) > (h.get("last_roundtrip_ok") or 0)):
            faults.append("external check failed: "
                          + (h.get("probe_detail") or "no detail recorded"))
        # the day log advancing is a condition, not a rate: today has begun, so
        # today should be in the file. If it is not, the recorder is broken and
        # history is being lost right now — worth a red button even though every
        # player-facing number still looks fine.
        if h.get("rollup_error"):
            faults.append("day log not updating: " + h["rollup_error"])
        elif h.get("rollup_days") and newest_day(self.days) != time.strftime(
                "%Y-%m-%d", time.localtime()):
            faults.append("day log has not recorded today")
        return faults

    def _verified_at(self, h):
        # Green is "the check ran and the engine answered", which is exactly
        # what a successful probe record says: a client outside this process put
        # an LXMF query to a game address and received the reply. That single
        # fact covers both directions — the query arrived and the answer came
        # back — so it needs no receipt to corroborate it. The ack a probe also
        # sends is counted (pings/acks) and is the newer observation when both
        # exist, so the newest of the two wins. Neither is required across a
        # restart: the record on disk outlives the process, and "the last check
        # succeeded" is not made false by this process having started since.
        evidence = [t for t in (h.get("probe_t")
                                if h.get("probe_ok") else None,
                                h.get("last_roundtrip_ok")) if t]
        return max(evidence) if evidence else None

    def _serve(self, stem, sender, short, msg, seq):
        if not msg.signature_validated and \
                msg.unverified_reason == LXMessage.SOURCE_UNKNOWN:
            # source was unknown when LXMF parsed the message (fresh node,
            # or the sender's delivery announce hasn't propagated — the
            # ~1/hour announce rate limit). Request the path, which is
            # answered with the sender's announce, then re-parse so the
            # signature validates against the now-known identity.
            RNS.Transport.await_path(msg.source_hash, timeout=15)
            try:
                msg = LXMessage.unpack_from_bytes(msg.packed)
            except Exception as e:
                print(f"jhost: {stem}: re-parse after path request failed "
                      f"({e})", file=sys.stderr)
        text = msg.content_as_string()  # None if not valid UTF-8
        n_in = len(text) if text else 0

        # Identity BEFORE the game, not after it. Resolving it after
        # handle_message meant the turn was fed, the slot autosaved, and only
        # then the reply abandoned — the player's story advanced with nothing
        # to show for it. A turn that cannot be answered is not played.
        src = RNS.Identity.recall(msg.source_hash)
        if src is None:
            # sender not in our known-destinations table yet (fresh node, or
            # its delivery announce hasn't propagated — the ~1/hour announce
            # rate limit). Ask the network for its path; a path request is
            # answered with the sender's announce, which lets us recall it.
            RNS.Transport.await_path(msg.source_hash, timeout=15)
            src = RNS.Identity.recall(msg.source_hash)
        if src is None:
            self._record(seq, "abandoned", bytes_in=n_in,
                         why="no_recalled_identity")
            print(f"jhost: {stem}/{short}: cannot recall sender for reply "
                  f"(path request failed); turn not played", file=sys.stderr)
            return

        with self.lock:
            reply = handle_message(stem, sender, text,
                                   msg.signature_validated, self.sessions,
                                   self.store, str(self.stories[stem]),
                                   self.seed, sign=self._sign)
        payload = reply.encode()
        dest = RNS.Destination(src, RNS.Destination.OUT,
                               RNS.Destination.SINGLE, "lxmf", "delivery")
        # reply pattern verified spec §2; LXMessage requires an explicit
        # source (the game's delivery destination); output uncapped. One
        # message per reply, however long: RNS re-advertises a resource until
        # the recipient pulls it and never cancels, so a slow phone gets the
        # whole reply in one readable message instead of parts that arrive
        # out of order.
        m = LXMessage(dest, self.destinations[stem],
                      content=payload, title=stem)
        m.failed_callback = lambda _m: self._reply_failed(stem, short, dest,
                                                          payload, seq, _m)
        # the other half of the record: without this, a reply that never
        # finishes and a reply that arrived are the same event (nothing), and
        # "is the server working" has no answer. DELIVERED here means the
        # transfer completed into the recipient's side, NOT that a human read
        # it — the player's next command is the only receipt of that.
        m.register_delivery_callback(
            lambda _m: self._settled(stem, short, seq, _m))
        self.routers[stem].handle_outbound(m)
        # our own boundary ends here; what the mesh does with it is a second,
        # later line (§3: what can be certified and what cannot)
        self._record(seq, "handed_off", bytes_in=n_in,
                     bytes_out=len(payload))

    def _settled(self, stem, short, seq, m):
        """LXMF's terminal signal for a reply. DELIVERED (state 0x08) is the
        transfer completing; a PROPAGATED message arrives here as SENT with
        method PROPAGATED, meaning a node is holding it until the player
        collects. Neither is proof anyone saw it."""
        if m.state == LXMessage.DELIVERED:
            state = "delivered"
        elif getattr(m, "method", None) == LXMessage.PROPAGATED:
            state = "propagated"
        elif m.state == LXMessage.REJECTED:
            state = "rejected"
        else:
            state = f"concluded_{m.state}"
        self._record(seq, state,
                     attempts=getattr(m, "delivery_attempts", None))

    def _reply_failed(self, stem, short, dest, payload, seq, m=None):
        """LXMF drops a reply once its direct attempts run out (only a debug
        log line says so). Say it, record it, and hand the text to the
        propagation network if the operator named a node that can hold it for
        the player."""
        print(f"jhost: {stem}: reply to {short} lost over link",
              file=sys.stderr)
        self._record(seq, "failed", why="link_delivery_failed",
                     bytes_out=len(payload),
                     attempts=getattr(m, "delivery_attempts", None))
        # LXMF keeps reusing a link the peer abandoned ("Using available direct
        # link" + "Waiting for proof" for an hour, in the log), so every later
        # reply to that player queues behind a link that can never deliver.
        # Drop it: the next attempt builds a fresh one. This is the state a
        # service restart used to be the only way to clear.
        dead = self.routers[stem].direct_links.pop(dest.hash, None)
        if dead is not None:
            try:
                dead.teardown()
            except Exception:
                pass
        if self.propagation_node is None:
            self._record(seq, "dropped", why="no_propagation_node")
            print(f"jhost: {stem}: no --propagation-node set; reply dropped",
                  file=sys.stderr)
            return
        m = LXMessage(dest, self.destinations[stem], content=payload,
                      title=stem, desired_method=LXMessage.PROPAGATED)
        m.failed_callback = lambda _m: self._propagation_lost(stem, short, seq)
        m.register_delivery_callback(
            lambda _m: self._settled(stem, short, seq, _m))
        try:
            self.routers[stem].handle_outbound(m)
        except OSError as e:
            self._record(seq, "dropped",
                         why=f"propagation_handoff_{type(e).__name__}")
            print(f"jhost: {stem}: propagation handoff failed ({e})",
                  file=sys.stderr)

    def _propagation_lost(self, stem, short, seq):
        self._record(seq, "dropped", why="propagation_failed")
        print(f"jhost: {stem}: reply to {short} lost via propagation too",
              file=sys.stderr)

    def _advance_rollup(self):
        """Fold what the ledger currently remembers into the permanent day log.

        Bookkeeping about the host's own files, not a judgement about whether the
        host is working — that is the probe's job, and it stays outside this
        process where a lie is impossible. It reads the same bounded tail the
        stats page reads and only ever raises counts, so running it twice is the
        same as running it once and running it often costs one small file write.

        It starts on boot for a specific reason: the ledger rotates, so a host
        that restarts inside a quiet stretch could otherwise lose the day it was
        in the middle of.
        """
        try:
            ledger = self.ledger.path
            act = window.activity([ledger.with_name(ledger.name + ".1"),
                                   ledger])
            before = repr(self.days)
            merge_days(self.days, act)
            if repr(self.days) != before:
                write_days(self.data_dir / DAYS_FILE, self.days)
            self.rollup_error = None
        except Exception as e:
            # never let bookkeeping break serving; say so loudly and keep going,
            # and let readiness() turn it into a visible fault
            self.rollup_error = f"{type(e).__name__}: {e}"
            print(f"jhost: day log not updated ({self.rollup_error})",
                  file=sys.stderr)

    def _announce_all(self):
        # the announce itself is silent at loglevel 6 — this line is the
        # operator's proof the re-announce cycle (and the startup announce)
        # is actually firing
        print("jhost: announcing page + games", file=sys.stderr)
        self.stats["announce_cycles"] += 1
        self.stats["last_announce"] = time.time()
        self.page_dest.announce(app_data=self.name.encode())
        for stem, d in self.destinations.items():
            # router.announce() carries the LXMF delivery app_data
            # (stamp cost) the client needs — verified 1.1.1
            self.routers[stem].announce(d.hash)

    def _write_destinations(self):
        out = {"page": RNS.prettyhexrep(self.page_dest.hash),
               "games": {s: RNS.prettyhexrep(d.hash)
                         for s, d in sorted(self.destinations.items())}}
        (self.data_dir / DEST_JSON).write_text(json.dumps(out, indent=1))

    # ------------------------------------------------ readiness
    def readiness(self):
        """What has to be true for the next player to be served, checked
        rather than assumed (spec §3).

        Deliberately traffic-independent: from the message counters alone, a
        healthy node with no players is indistinguishable from a broken one, so
        these are capability checks, not rates. What is NOT here, on purpose:
        whether the mesh can reach this host, and whether anyone read a reply.
        There is no inside view of either, and a health file that implied one
        would be the worst kind of green light."""
        now = time.time()
        # LocalServer/LocalClientInterface is the local shared-instance IPC
        # bridge, not a network uplink; RNS leaves LocalServerInterface.online
        # False, so counting it makes every healthy node look one uplink down.
        interfaces = [i for i in getattr(RNS.Transport, "interfaces", [])
                      if type(i).__name__ not in
                      ("LocalServerInterface", "LocalClientInterface")]
        online = [i for i in interfaces if getattr(i, "online", False)]
        try:
            free = shutil.disk_usage(self.data_dir).free
        except OSError:
            free = None
        health = {
            "t": round(now, 3),
            "boot": self.ledger.boot,
            "uptime": round(now - self.started, 1) if self.started else None,
            "cpu_pct": self._cpu_pct(),
            "interfaces_total": len(interfaces),
            "interfaces_online": len(online),
            "transport_configured": self._transport_configured(),
            "enable_transport": self._config_flag("enable_transport"),
            "saves_writable": self._saves_writable(),
            "disk_free_bytes": free,
            "log_suppressed": (self.logfilter.stats()
                               if self.logfilter else {}),
            "games": len(self.stories),
            "games_missing_story": sorted(s for s in self.stories
                                          if not self.stories[s].exists()),
            "sessions": len(self.sessions),
            "ledger_unresolved": len(self.ledger.unresolved()),
            # the day log's own state: if it stopped advancing, the history the
            # page promises is quietly being lost, which is exactly the kind of
            # slow silent failure this file exists to catch
            "rollup_days": len(self.days),
            "rollup_newest": newest_day(self.days),
            "rollup_error": self.rollup_error,
        }
        # The last external check, if anyone has run one. Read here rather than
        # at render time so the page and health.json answer from one snapshot.
        probe = read_probe(self.data_dir)
        health["probe_ok"] = None if probe is None else bool(probe.get("ok"))
        health["probe_t"] = (probe or {}).get("t")
        health["probe_detail"] = (probe or {}).get("detail")
        health.update(self.stats)
        return health

    def write_health(self):
        """data/health.json, atomically. A failed write never disturbs the
        service it is describing."""
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.data_dir / "health.json.tmp"
            tmp.write_text(json.dumps(self.readiness(), indent=1))
            os.replace(tmp, self.data_dir / "health.json")
        except OSError as e:
            print(f"jhost: health write failed ({e})", file=sys.stderr)

    def _cpu_pct(self):
        """Percent of one core this process used over the last measurement
        window, read from /proc/self/stat. None where there is no /proc (this
        is Linux-only bookkeeping about a Linux-only fault) or where no window
        has closed yet.
        """
        try:
            with open("/proc/self/stat") as f:
                fields = f.read()
            fields = fields[fields.rindex(")") + 2:].split()
            # fields are post-comm: utime and stime are the 12th and 13th
            ticks = int(fields[11]) + int(fields[12])
            hz = os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, AttributeError):
            return None
        if not hz:
            return None
        now = time.time()
        prev = getattr(self, "_cpu_sample", None)
        if prev is None:                    # first look: open a window
            self._cpu_sample = (now, ticks)
            return None
        if now - prev[0] < self.CPU_MIN_SPAN:
            return getattr(self, "_cpu_pct_value", None)
        self._cpu_sample = (now, ticks)
        self._cpu_pct_value = round(100.0 * (ticks - prev[1])
                                    / (hz * (now - prev[0])), 1)
        return self._cpu_pct_value

    def _saves_writable(self):
        probe = self.store.root / ".write-probe"
        try:
            probe.parent.mkdir(parents=True, exist_ok=True)
            probe.write_text("ok")
            probe.unlink()
            return True
        except OSError:
            return False

    def _config_lines(self):
        try:
            return (self.data_dir / "rns" / "config").read_text().splitlines()
        except OSError:
            return None

    def _config_flag(self, key):
        lines = self._config_lines()
        if lines is None:
            return None
        for raw in lines:
            name, _, value = raw.split("#")[0].partition("=")
            if name.strip().lower() == key:
                return value.strip().lower() in ("yes", "true", "1", "on")
        return None

    def _transport_configured(self):
        """Is there any interface in the config a stranger could use?

        The scaffolded first-run config is loopback-only on purpose, and says
        so once, to stderr, at startup. Such a node announces, serves its page
        to itself and is invisible to everyone else: healthy process, printed
        addresses, nothing reachable. Nothing else about it looks wrong, which
        is exactly why it is checked here."""
        lines = self._config_lines()
        if lines is None:
            return False
        for _name, opts in self._interface_sections(lines):
            if opts.get("enabled", "yes") != "yes":
                continue
            if opts.get("type", "") == "tcpserverinterface":
                # a loopback-only bind proves nothing about reachability
                if opts.get("listen_ip", "127.0.0.1") not in (
                        "127.0.0.1", "localhost", "::1"):
                    return True
            else:
                # a TCP client link out is a way in as well, and anything else
                # (RNode, Auto, UDP, Serial) is a real wire
                return True
        return False

    @staticmethod
    def _interface_sections(lines):
        """[[Name]] blocks -> [(name, {key: value})]. RNS's own config parser
        handles nested sections; this only reads what health needs, so it
        stays a scanner and not a second parser."""
        sections, current = [], None
        for raw in lines:
            line = raw.split("#")[0].strip()
            if line.startswith("[[") and line.endswith("]]"):
                current = {}
                sections.append((line[2:-2].strip(), current))
            elif line.startswith("["):
                current = None
            elif "=" in line and current is not None:
                key, _, value = line.partition("=")
                current[key.strip().lower()] = value.strip().lower()
        return sections

