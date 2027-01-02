"""Failures that raise nothing: a hung thread, an answer with an error code, old data."""
import io
import logging
import threading
import time
import tomllib
import urllib.error
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from alert_colors import cli, http
from alert_colors.config import App
from alert_colors.domain import AlertStatus, Color, Coverage
from alert_colors.effects import Solid
from alert_colors.frame import Frame
from alert_colors.lighting import aura_sdk, razer_chroma
from alert_colors.outputs import BackendWorker
from alert_colors.sources.cross_check import CrossCheck, merge
from alert_colors.sources.failover import FailoverSource, Member
from alert_colors.supervisor import LIMIT_FACTOR, Watch
from tests_helpers import FakeOutput

ROOT = Path(__file__).resolve().parents[1]
RED, BLUE = Color(255, 0, 0), Color(0, 0, 255)
WAIT_S, STEP_S, HANG_S = 5.0, 0.01, 0.05
LONG_S = 60.0
STALE_S = 180.0
CITY_ALERT = AlertStatus(Coverage.FULL, frozenset({"air_raid"}), source="a")
CITY_THREAT = AlertStatus(Coverage.FULL, frozenset({"threat"}), source="b")
NEARBY = AlertStatus(Coverage.PARTIAL, frozenset({"air_raid"}), source="b")
QUIET = AlertStatus(Coverage.NONE, source="b")


def frame_of(color=RED):
    return Frame(Solid(color), 0.0)


def wait_for(predicate):
    stop_at = time.monotonic() + WAIT_S
    while not predicate() and time.monotonic() < stop_at:
        time.sleep(STEP_S)
    return predicate()


# ---- network ------------------------------------------------------------------
@pytest.fixture
def private_dns(monkeypatch):
    monkeypatch.setattr(http.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("10.0.0.1", 443))])


def test_a_private_dns_answer_is_refused_and_counts_as_no_network(private_dns):
    with pytest.raises(http.UnsafeRequestError, match="private address") as caught:
        http.request_json("https://api.example.com/", timeout_s=1)
    assert http.no_network(caught.value)


def test_a_private_address_in_the_config_is_not_a_network_problem():
    with pytest.raises(http.UnsafeRequestError) as caught:
        http.request_json("https://10.0.0.1/", timeout_s=1)
    assert not http.no_network(caught.value)


def test_private_dns_answers_give_no_long_skip_of_the_sources(private_dns):
    class Remote:
        name = "remote"

        def fetch(self):
            return http.request_json("https://api.example.com/", timeout_s=1)

    clock = [0.0]
    members = [Member(Remote()), Member(Remote())]
    source = FailoverSource(members[0], members[1:], after_s=30, retry_s=10, retry_max_s=120,
                            offline_retry_s=3, monotonic=lambda: clock[0])
    for step in range(200):
        clock[0] = step * 3.0
        with pytest.raises((OSError, http.PrivateAnswerError)) as caught:
            source.fetch()
    assert caught.value.no_network  # the error of the whole chain
    assert all(member.skip_until <= clock[0] for member in members)


def test_a_network_change_never_stops_a_request_to_a_local_sdk(monkeypatch):
    seen = []

    class Opener:
        def open(self, req, timeout):
            seen.append(http.abort_active_requests())
            answer = io.BytesIO(b'{"result": 0}')
            return answer

    monkeypatch.setattr(http, "_opener_for", lambda url, policy: Opener())
    assert http.local_request_json("http://127.0.0.1:9/", timeout_s=1) == {"result": 0}
    assert seen == [0]


# ---- razer --------------------------------------------------------------------
class Chroma:
    """Answers each device with the given result code or error."""

    def __init__(self, answers):
        self.answers, self.puts = answers, []

    def __call__(self, url, method="GET", body=None, timeout_s=None):
        if method == "POST":
            return {"uri": "http://localhost:1/s"}
        device = url.rsplit("/", 1)[-1]
        self.puts.append((method, device))
        answer = self.answers.get(device, 0)
        if isinstance(answer, int) and answer >= 0:
            return {"result": answer}
        raise urllib.error.HTTPError(url, 500, "broken", None, None)


@pytest.fixture
def razer(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(razer_chroma.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(razer_chroma.time, "sleep", lambda s: None)

    def make(answers):
        server = Chroma(answers)
        monkeypatch.setattr(razer_chroma, "local_request_json", server)
        backend = razer_chroma.RazerChromaBackend("http://localhost:1", ["keyboard", "mouse"], "t", 5.0, 0, 5)
        return backend, server, clock
    return make


@pytest.mark.parametrize("answer", [1167, -1])  # a result code; an HTTP error
def test_one_razer_device_with_a_problem_is_logged_once_and_the_other_goes_on(razer, caplog, answer):
    backend, server, clock = razer({"keyboard": answer})
    with caplog.at_level(logging.INFO):
        for tenth in range(101):  # 10 s, 10 frames for each second
            clock[0] = tenth / 10
            backend.show(frame_of())
        assert caplog.text.count("Razer keyboard does not take the color") == 1
        assert server.puts.count(("PUT", "mouse")) == server.puts.count(("PUT", "keyboard")) == 3  # 0, 5, 10 s
        assert ("DELETE", "s") not in server.puts
        server.answers.clear()
        clock[0] = 15.0
        backend.show(frame_of())
    assert "Razer keyboard works again" in caplog.text


def test_razer_result_codes_of_every_device_keep_the_session(razer):
    backend, _server, _clock = razer({"keyboard": 1167, "mouse": 1167})
    backend.show(frame_of())
    assert backend._uri is not None


@pytest.mark.parametrize("hangs_in", ["POST", "keyboard"])
def test_an_abandoned_razer_backend_sends_no_old_color_when_it_wakes_up(razer, monkeypatch, hangs_in):
    backend, server, _clock = razer({})
    deletes = []

    def hang(url, method="GET", **kwargs):
        if method == "DELETE":
            deletes.append(url)
            return None
        answer = server(url, method=method, **kwargs)
        if hangs_in in (method, url.rsplit("/", 1)[-1]):
            backend.abandon()  # the replacement came while this request hung
        return answer

    monkeypatch.setattr(razer_chroma, "local_request_json", hang)
    with pytest.raises(razer_chroma.AbandonedError):
        backend.show(frame_of())
    assert ("PUT", "mouse") not in server.puts
    assert len(deletes) == (1 if hangs_in == "POST" else 0)


def test_razer_http_errors_of_every_device_go_to_the_worker(razer):
    backend, _server, _clock = razer({"keyboard": -1, "mouse": -1})
    with pytest.raises(urllib.error.HTTPError):
        backend.show(frame_of())


# ---- a hung backend -----------------------------------------------------------
@dataclass
class Hanging:
    hang: bool = True
    replace_when_hung: bool = True
    name: str = "fake"
    shown: list = field(default_factory=list)
    releases: int = 0
    gate: threading.Event = field(default_factory=threading.Event)

    def show(self, frame):
        if self.hang:
            self.gate.wait(WAIT_S)
        self.shown.append(frame.color())

    abandoned: bool = False

    def abandon(self):
        self.abandoned = True

    def reclaim(self):
        pass

    def release(self):
        self.releases += 1


def supervise_until(worker, predicate):
    return wait_for(lambda: worker.supervise() or predicate())


def test_a_hung_backend_is_replaced_and_the_old_thread_changes_nothing_more(caplog):
    old, new = Hanging(), Hanging(hang=False)
    worker = BackendWorker(old, retry_s=LONG_S, close_timeout_s=HANG_S, rebuild=lambda: new)
    with caplog.at_level(logging.INFO):
        worker.show(frame_of(RED))
        assert supervise_until(worker, lambda: worker._backend is new)
        worker.show(frame_of(BLUE))
        assert wait_for(lambda: new.shown == [BLUE])
        assert supervise_until(worker, lambda: "backend fake works again" in caplog.text)
    assert "hangs for" in caplog.text and "self.gate.wait" in caplog.text  # the stack shows the place
    count = worker.completed
    old.gate.set()
    worker._thread.join(WAIT_S)
    assert not worker._thread.is_alive() and old.abandoned and old.releases == 0 and worker.completed == count
    worker.close()
    assert new.releases == 1


def test_a_hung_backend_without_permission_is_only_logged_once(caplog):
    backend = Hanging(replace_when_hung=False)
    worker = BackendWorker(backend, retry_s=LONG_S, close_timeout_s=HANG_S, rebuild=lambda: pytest.fail("replaced"))
    worker.show(frame_of())
    assert supervise_until(worker, lambda: "hangs for" in caplog.text)
    for _ in range(5):
        worker.supervise()
    assert caplog.text.count("hangs for") == 1
    backend.gate.set()
    worker.close()


def test_the_retry_wait_after_an_error_is_not_a_hang(caplog):
    class Broken(Hanging):
        def show(self, frame):
            raise OSError("gone")

    worker = BackendWorker(Broken(), retry_s=LONG_S, close_timeout_s=HANG_S, rebuild=Hanging)
    worker.show(frame_of())
    assert wait_for(lambda: "gone" in caplog.text)
    time.sleep(HANG_S * 2)
    worker.show(frame_of())
    worker.supervise()
    assert "hangs for" not in caplog.text
    worker.close()


def test_an_idle_backend_is_not_a_hang(caplog):
    worker = BackendWorker(Hanging(hang=False), retry_s=LONG_S, close_timeout_s=HANG_S, rebuild=Hanging)
    worker.show(frame_of())
    assert wait_for(lambda: worker.completed == 1 and worker.busy_since is None)
    time.sleep(HANG_S * 2)
    worker.supervise()
    assert "hangs for" not in caplog.text
    worker.close()


@dataclass
class Target:
    busy_since: float | None = 0.0
    thread_id: int | None = None
    completed: int = 0


def test_the_limit_doubles_after_each_replacement_and_a_refused_thread_is_tried_again():
    clock, target, calls = [0.0], Target(), []

    def start():
        calls.append(clock[0])
        if len(calls) == 1:
            raise RuntimeError("can't start new thread")
        target.busy_since = clock[0]

    watch = Watch("x", target, 10.0, start, lambda: clock[0])
    for second in range(200):
        clock[0] = float(second)
        watch.check()
    assert calls == [11.0, 21.0, 62.0, 143.0]  # more than 10, 20 (old start), 40, 80
    assert watch._limit == 10.0 * LIMIT_FACTOR ** 4
    target.completed += 1
    watch.check()
    assert watch._limit in (10.0, 10.0 * LIMIT_FACTOR)


def test_the_sleep_of_the_pc_is_not_a_hang(caplog):
    clock, calls = [0.0], []
    watch = Watch("x", Target(), 10.0, lambda: calls.append(clock[0]), lambda: clock[0])
    for now in (1.0, 30000.0, 30005.0, 30010.0):
        clock[0] = now
        watch.check()
    assert calls == [] and "hangs" not in caplog.text
    clock[0] = 30011.0
    watch.check()
    assert calls == [30011.0]


def test_only_the_razer_backend_allows_a_replacement():
    assert razer_chroma.RazerChromaBackend.replace_when_hung
    assert not getattr(aura_sdk.AuraSdkBackend, "replace_when_hung", False)


# ---- the daemon ---------------------------------------------------------------
def raw_config(**failover):
    raw = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    raw["failover"].pop("cross_check", None)
    raw["failover"].update(failover)
    return raw


def make_daemon(**settings):
    clock = [0.0]
    daemon = App(raw_config(), ROOT).daemon(dry_run=True)
    for output in daemon.outputs:
        output.close()
    daemon.outputs, daemon.tuning = [FakeOutput("aura_sdk")], None
    daemon.settings = replace(daemon.settings, stale_after_s=STALE_S, **settings)
    daemon.monotonic = lambda: clock[0]
    return daemon, clock


def test_a_hung_poller_is_replaced_and_its_late_answer_is_dropped(caplog):
    daemon, _clock = make_daemon(frame_interval_s=STEP_S)
    daemon.settings = replace(daemon.settings, stale_after_s=HANG_S, poll_interval_s=STEP_S)
    daemon.monotonic = time.monotonic
    gate, calls = threading.Event(), []

    class Source:
        name = "slow"

        def fetch(self):
            calls.append(threading.get_ident())
            if len(calls) == 1:
                gate.wait(WAIT_S)
                return QUIET
            return CITY_ALERT

    daemon.source, stop = Source(), threading.Event()
    old_source, daemon.rebuild_source = daemon.source, Source
    runner = threading.Thread(target=daemon.run, args=(stop,))
    with caplog.at_level(logging.INFO):
        runner.start()
        assert wait_for(lambda: len(set(calls)) == 2 and "the poller works again" in caplog.text)
        gate.set()
        time.sleep(HANG_S)
        assert daemon._sample.status == CITY_ALERT
        assert daemon.source is not old_source  # the late answer changes only the old object
        stop.set()
        runner.join(WAIT_S)
    assert not runner.is_alive() and "the poller hangs for" in caplog.text


def test_a_poller_that_cannot_be_replaced_stays_in_charge(monkeypatch):
    daemon, _clock = make_daemon()
    daemon.busy_since, daemon.thread_id = 1.0, 7

    def refuse(*_args):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr("alert_colors.daemon._thread.start_new_thread", refuse)
    source = daemon.source
    with pytest.raises(RuntimeError):
        daemon._replace_poller(threading.Event())
    assert daemon.source is source
    assert (daemon._poller, daemon.busy_since, daemon.thread_id) == (0, 1.0, 7)


def test_an_error_in_the_display_step_is_logged_once_and_does_not_end_the_app(caplog):
    daemon, clock = make_daemon()
    good = daemon.step
    daemon.step = lambda: 1 / 0
    with caplog.at_level(logging.INFO):
        for second in (0.0, 1.0, STALE_S):
            clock[0] = second
            daemon._guarded_step()
        assert caplog.text.count("the display step failed") == 1
        daemon.step = good
        daemon._guarded_step()
        assert "the display step works again" in caplog.text


def test_display_errors_for_too_long_release_the_leds_and_end_the_run():
    daemon, clock = make_daemon()
    closed = []
    daemon.outputs[0].close = lambda: closed.append(1)

    class Source:
        name = "s"

        def fetch(self):
            return QUIET

    daemon.source = Source()

    def broken():
        clock[0] += STALE_S
        raise ZeroDivisionError

    daemon.step = broken
    with pytest.raises(ZeroDivisionError):
        daemon.run(threading.Event())
    assert closed == [1]


def test_an_error_of_run_gives_an_exit_code_and_no_dialog(monkeypatch, caplog):
    def broken(app, args):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "_run", broken)
    monkeypatch.setattr(App, "configure_logging", lambda self, to_file=True: None)
    assert cli.main(["--config", str(ROOT / "config.toml"), "run", "--dry-run"]) == 1
    assert "boom" in caplog.text


# ---- two sources --------------------------------------------------------------
@pytest.mark.parametrize(("first", "second", "expected"), [
    (QUIET, CITY_ALERT, CITY_ALERT), (CITY_ALERT, QUIET, CITY_ALERT), (QUIET, NEARBY, NEARBY),
    (NEARBY, CITY_ALERT, CITY_ALERT), (None, QUIET, QUIET), (QUIET, None, QUIET), (None, None, None)])
def test_the_wider_alert_wins(first, second, expected):
    assert merge(first, second) == expected


def test_the_same_coverage_joins_the_kinds_so_that_red_wins_over_a_threat():
    merged = merge(CITY_THREAT, CITY_ALERT)
    assert merged.kinds == {"air_raid", "threat"}
    assert App(raw_config(), ROOT).policy().select(merged) == "alert"


def test_old_data_of_the_first_source_does_not_hide_an_alert_and_a_long_disagreement_is_logged(caplog):
    daemon, clock = make_daemon()

    class Source:
        def __init__(self, name, status):
            self.name, self.status = name, status

        def fetch(self):
            return self.status

    daemon.source = Source("a", replace(QUIET, source="a"))
    daemon.cross_check = CrossCheck(Source("b", replace(CITY_ALERT, source="b")), 10, 60, STALE_S,
                                    monotonic=daemon.monotonic)
    for second in range(0, int(STALE_S) + 20, 10):
        clock[0] = float(second)
        daemon.poll_once()
        daemon.cross_check.poll_once()
        daemon.step()
        assert daemon._scene == "alert"
    assert caplog.text.count("the sources disagree") == 1


def test_the_second_source_counts_only_while_its_data_is_fresh_and_backs_off(caplog):
    clock, answers = [0.0], [CITY_ALERT, OSError("down"), OSError("down"), OSError("down")]

    class Source:
        name = "b"

        def fetch(self):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    check = CrossCheck(Source(), 10, 30, STALE_S, monotonic=lambda: clock[0])
    assert check.poll_once() == 10 and check.status() == CITY_ALERT
    assert [check.poll_once() for _ in range(3)] == [20, 30, 30]
    assert caplog.text.count("cross-check source b failed") == 1
    clock[0] = STALE_S + 1
    assert check.status() is None


def test_old_data_time_of_the_second_source_does_not_count():
    now = datetime(2027, 1, 1, tzinfo=UTC)
    old = replace(CITY_ALERT, observed_at=now - timedelta(seconds=STALE_S + 1))
    source = type("S", (), {"name": "b", "fetch": lambda self: old})()
    check = CrossCheck(source, 10, 60, STALE_S, wall_clock=lambda: now)
    check.poll_once()
    assert check.status() is None


def test_a_check_source_without_its_token_is_no_error(caplog):
    app = app_with(cross_check="alerts_in_ua")
    assert app.cross_check(app.alert_source()) is None
    assert "no token saved" in caplog.text


def test_the_real_first_source_counts_when_the_first_entry_cannot_start(monkeypatch, caplog):
    monkeypatch.setenv("ALERTS_IN_UA_TOKEN", "x")
    app = app_with(cross_check="siren_pp_ua")
    del app.raw["source"]["vars"]["district_id"]
    source = app.alert_source()
    with caplog.at_level(logging.INFO):
        assert source.primary.name == "siren_pp_ua" and app.cross_check(source) is None
    assert "nothing to compare" in caplog.text


def test_the_check_follows_the_new_source_of_a_new_poller(monkeypatch):
    monkeypatch.setenv("ALERTS_IN_UA_TOKEN", "x")
    daemon = app_with(cross_check="siren_pp_ua").daemon(dry_run=True)
    for output in daemon.outputs:
        output.close()
    daemon.source = type("S", (), {"active_name": lambda self: "siren_pp_ua"})()
    assert daemon.cross_check.in_use() == "siren_pp_ua"


def test_the_check_pauses_while_the_failover_reads_the_same_source():
    in_use = ["a"]

    class Source:
        name = "b"
        fetches = 0

        def fetch(self):
            self.fetches += 1
            return CITY_ALERT

    check = CrossCheck(Source(), 10, 60, STALE_S, in_use=lambda: in_use[0])
    check.poll_once()
    in_use[0] = "b"
    check.poll_once()
    assert check.source.fetches == 1 and check.status() is None


@pytest.fixture(autouse=True)
def no_tokens(monkeypatch):
    for name in ("UKRAINEALARM_API_KEY", "ALERTS_IN_UA_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def app_with(**failover):
    raw = raw_config(**failover)
    raw["source"]["vars"].update(region_id="0", district_id="0", oblast_id="0", oblast_name="Test")
    return App(raw, ROOT)


def test_cross_check_is_off_by_default_and_the_first_source_is_not_compared_with_itself():
    app = app_with()
    assert app.cross_check(app.alert_source()) is None
    app = app_with(cross_check="siren_pp_ua")
    assert app.cross_check(app.alert_source()) is None


def test_cross_check_takes_a_source_of_the_chain_at_the_slower_interval(monkeypatch):
    monkeypatch.setenv("ALERTS_IN_UA_TOKEN", "x")
    app = app_with(cross_check="siren_pp_ua")
    check = app.cross_check(app.alert_source())
    assert (check.source.name, check.interval_s, check.in_use()) == ("siren_pp_ua", 10.0, "alerts_in_ua")


@pytest.mark.parametrize("name", ["ubilling", "no_such_source"])
def test_a_wrong_cross_check_is_an_error_for_check_but_never_stops_the_app(name, caplog):
    app = app_with(cross_check=name)
    with pytest.raises(ValueError, match="cross_check"):
        app.cross_check(app.alert_source())
    daemon = app.daemon(dry_run=True)
    for output in daemon.outputs:
        output.close()
    assert daemon.cross_check is None and "cross-check not used" in caplog.text


# ---- aura ---------------------------------------------------------------------
class Strip:
    def __init__(self, name):
        self.Name, self.Lights, self.applies = name, type("L", (), {"Count": 0})(), 0

    def Apply(self):  # noqa: N802
        self.applies += 1


@pytest.fixture
def aura(monkeypatch):
    backend, found, scans = aura_sdk.AuraSdkBackend(include=["*"]), [], []
    backend._sdk = type("Sdk", (), {"SwitchMode": lambda self: None})()
    backend._checked = lambda name, item: item
    backend._enumerate = lambda: scans.append(1) or list(found)
    return backend, found, scans


def test_aura_devices_that_come_late_are_found_at_the_next_reclaim(aura, caplog):
    backend, found, scans = aura
    backend.show(frame_of())
    assert "no devices" in caplog.text
    for _ in range(3):
        backend.reclaim()
    assert len(scans) == 4  # no device at all: it scans each time
    found.append(Strip("Board"))
    backend.reclaim()
    backend.show(frame_of())
    assert found[0].applies == 1
    for _ in range(3):
        backend.reclaim()
    assert len(scans) == 6  # one more scan found nothing new: no scan after it


def test_aura_looks_for_late_devices_for_the_whole_first_window(aura, monkeypatch):
    backend, found, scans = aura
    clock = [1000.0]
    monkeypatch.setattr(aura_sdk.time, "monotonic", lambda: clock[0])
    backend._connected_at = clock[0]
    found.append(Strip("Card"))
    backend.show(frame_of())
    for _ in range(3):
        clock[0] += 5
        backend.reclaim()
    found[:] = [Strip("Board")]  # one device left, and one came: the same count
    backend.reclaim()
    assert [d.Name for d in backend._devices] == ["Board"]
    clock[0] += aura_sdk.LATE_DEVICES_S
    backend.reclaim()
    count = len(scans)
    backend.reclaim()
    assert len(scans) == count


def test_aura_keeps_its_devices_when_a_scan_finds_fewer(aura):
    backend, found, _scans = aura
    found += [Strip("Board"), Strip("Strip")]
    backend.show(frame_of())
    del found[1]
    backend.reclaim()
    assert [d.Name for d in backend._devices] == ["Board", "Strip"]
