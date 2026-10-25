import threading

import runtime_report as rr

STAT = """cpu  100 0 50 800 50 0 0 0 0 0
cpu0 50 0 25 400 25 0 0 0 0 0
"""
STAT_LATER = """cpu  160 0 70 900 70 0 0 0 0 0
"""
MEMINFO = """MemTotal:       16000000 kB
MemFree:         2000000 kB
MemAvailable:    10000000 kB
"""


def test_cpu_percent_from_proc_stat():
    first = rr.parse_cpu_times(STAT)
    assert first == (850, 1000)
    later = rr.parse_cpu_times(STAT_LATER)
    # 合計200のうちアイドル（idle+iowait）が120
    assert rr.cpu_percent(first, later) == 40.0
    assert rr.cpu_percent(None, later) is None
    assert rr.cpu_percent(later, later) is None


def test_parse_memory():
    assert rr.parse_memory(MEMINFO) == (15625 - 9765, 15625)


def test_wall_time_converts_monotonic():
    # 単調時計で100秒前の出来事は、実時刻でも100秒前
    assert rr.wall_time(900.0, 1000.0, 1_800_000_100.0) == "2027-01-15T08:00:00+00:00"
    assert rr.wall_time(None, 1000.0, 0.0) is None


def test_reporter_writes_only_the_latest_pending_report():
    written = []
    first_started = threading.Event()
    release = threading.Event()

    def publish(report):
        written.append(report["n"])
        if report["n"] == 1:
            first_started.set()
            release.wait(5)

    reporter = rr.Reporter(publish)
    reporter.start()
    reporter.submit({"n": 1})
    assert first_started.wait(5)
    # 書き込み中に届いた報告は、最新のものだけが残る
    reporter.submit({"n": 2})
    reporter.submit({"n": 3})
    release.set()
    for _ in range(50):
        if written[-1:] == [3]:
            break
        threading.Event().wait(0.1)
    assert written == [1, 3]


def test_reporter_survives_publish_errors():
    calls = []

    def publish(report):
        calls.append(report["n"])
        raise RuntimeError("boom")

    reporter = rr.Reporter(publish)
    reporter.start()
    reporter.submit({"n": 1})
    for _ in range(30):
        if calls:
            break
        threading.Event().wait(0.1)
    reporter.submit({"n": 2})
    for _ in range(40):
        if len(calls) == 2:
            break
        threading.Event().wait(0.1)
    assert calls == [1, 2]


def test_reporter_copies_report():
    reporter = rr.Reporter(lambda r: None)
    report = {"n": 1}
    reporter.submit(report)
    report["n"] = 2
    assert reporter._take() == {"n": 1}
