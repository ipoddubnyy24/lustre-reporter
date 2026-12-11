import subprocess
import threading
import webbrowser
from datetime import datetime, timedelta

import pytest

import lustre_reporter.emf_publish as emf_pub
import lustre_reporter.publish as pub
from lustre_reporter import __main__ as main_mod


def _no_emf_confluence(cfg):
    cfg.emf = {**cfg.emf, "confluence": {"enabled": False}}


def test_wait_s_rechecks_the_wall_clock():
    due = datetime(2026, 10, 28, 12, 0)
    assert main_mod._wait_s(due, datetime(2026, 10, 28, 0, 5)) == 60        # long wait: re-check each minute
    assert main_mod._wait_s(due, datetime(2026, 10, 28, 11, 59, 30)) == 30  # last stretch: sleep to the slot
    assert main_mod._wait_s(due, datetime(2026, 10, 28, 13, 0)) == 1        # overdue (just woke): 1 s floor


# ---------------- ensure_cert ----------------
def test_ensure_cert_existing(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("c")
    key.write_text("k")
    assert main_mod.ensure_cert(str(tmp_path)) == (cert, key)


def test_ensure_cert_generate(monkeypatch, tmp_path):
    monkeypatch.setattr(main_mod.shutil, "which", lambda n: "/usr/bin/openssl")
    calls = []
    monkeypatch.setattr(main_mod.subprocess, "run",
                        lambda *a, **k: calls.append(a) or
                        subprocess.CompletedProcess(a, 0, "", ""))
    cert, key = main_mod.ensure_cert(str(tmp_path / "new"))
    assert str(cert).endswith("cert.pem") and str(key).endswith("key.pem") and calls


def test_ensure_cert_no_openssl(monkeypatch, tmp_path):
    monkeypatch.setattr(main_mod.shutil, "which", lambda n: None)
    with pytest.raises(SystemExit):
        main_mod.ensure_cert(str(tmp_path / "x"))


def test_ensure_cert_openssl_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(main_mod.shutil, "which", lambda n: "/usr/bin/openssl")

    def boom(*a, **k):
        raise subprocess.CalledProcessError(1, "openssl", stderr="bad")
    monkeypatch.setattr(main_mod.subprocess, "run", boom)
    with pytest.raises(SystemExit):
        main_mod.ensure_cert(str(tmp_path / "x"))


# ---------------- scheduler ----------------
def test_confluence_targets(cfg):
    labels = lambda c: [name for name, _ in main_mod._confluence_targets(c)]
    assert labels(cfg) == ["lustre", "emf"]                       # both on by default
    cfg.confluence = {"enabled": False}
    assert labels(cfg) == ["emf"]                                 # EMF only
    _no_emf_confluence(cfg)
    assert labels(cfg) == []                                      # both off
    cfg.confluence = {"enabled": True, "auto_publish": True}
    assert labels(cfg) == ["lustre"]                              # Lustre only


def test_scheduler_disabled(cfg):
    cfg.confluence = {"enabled": False}
    _no_emf_confluence(cfg)
    before = threading.active_count()
    assert main_mod._start_confluence_scheduler(cfg) is None
    assert threading.active_count() == before


def test_scheduler_auto_off(cfg):
    cfg.confluence = {"enabled": True, "auto_publish": False}
    _no_emf_confluence(cfg)
    before = threading.active_count()
    main_mod._start_confluence_scheduler(cfg)
    assert threading.active_count() == before


def test_scheduler_enabled_starts_thread(monkeypatch, cfg):
    # far-future next update so the daemon thread just sleeps harmlessly
    monkeypatch.setattr(pub, "now_pt", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(pub, "next_update_pt", lambda now=None: datetime(2100, 1, 1))
    monkeypatch.setattr(main_mod, "_confluence_host", lambda c: None)   # don't read real creds
    main_mod._start_confluence_scheduler(cfg)                     # both targets enabled by default
    assert any(t.name == "confluence-scheduler" for t in threading.enumerate())


# ---------------- auto-publish: wait for the network, retry failures ----------------
class _Clock:
    """Fake wall clock: sleep() moves now() forward."""

    def __init__(self, start=datetime(2026, 12, 11, 12, 0)):
        self.t, self.slept = start, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += timedelta(seconds=s)


def _job(outcomes, clock, calls):
    """A publisher returning the next outcome per call (an Exception is raised)."""
    it = iter(outcomes)

    def fn(cfg):
        calls.append(clock.now())
        out = next(it)
        if isinstance(out, Exception):
            raise out
        return out
    return fn


def _run(jobs, clock, *, until_min=12 * 60, online=lambda host: True):
    main_mod._publish_when_online(None, jobs, until=clock.now() + timedelta(minutes=until_min),
                                  host="site", now=clock.now, sleep=clock.sleep, online=online)


def test_publish_waits_for_the_network(capsys):
    clock, calls, up = _Clock(), [], iter([False, False, False, True])
    _run([("lustre", _job([{"ok": True}], clock, calls))], clock, online=lambda host: next(up))
    assert calls == [datetime(2026, 12, 11, 12, 3)] and clock.slept == [60, 60, 60]   # DarkWake: no attempt
    assert "[confluence:lustre] auto-publish 2026-12-11 12:03 : ok" in capsys.readouterr().out


def test_publish_retries_only_the_failed_publisher(capsys):
    clock, lustre, emf = _Clock(), [], []
    dns = {"ok": False, "error": "GET x failed: <urlopen error [Errno 8] nodename nor servname provided>"}
    _run([("lustre", _job([dns, {"ok": True}], clock, lustre)),
          ("emf", _job([{"ok": True}], clock, emf))], clock)
    assert lustre == [datetime(2026, 12, 11, 12, 0), datetime(2026, 12, 11, 12, 2)] and len(emf) == 1
    out = capsys.readouterr().out
    assert "nodename nor servname provided> (retry in 2 min)" in out and out.count(": ok") == 2


def test_publish_retries_stop_at_the_next_slot(capsys):
    clock, calls = _Clock(), []
    _run([("emf", _job([{"ok": False, "results": [{"ok": False}]}] * 3, clock, calls))], clock, until_min=5)
    assert len(calls) == 2                                          # at 12:00 and 12:02; 12:12 is past 12:05
    out = capsys.readouterr().out
    assert "(retry in 2 min)" in out and "(no more retries before the next slot)" in out


def test_publish_gives_up_after_the_last_retry(capsys):
    clock, calls = _Clock(), []
    _run([("lustre", _job([RuntimeError("boom")] * 9, clock, calls))], clock)
    assert len(calls) == 1 + len(main_mod._RETRY_MIN)              # exceptions count as failures
    captured = capsys.readouterr()
    assert "RuntimeError: boom" in captured.err
    assert captured.out.count("FAILED exception") == 5 and "(no more retries before the next slot)" in captured.out


def test_online(monkeypatch):
    assert main_mod._online(None) is True                           # unknown host: let the publish report it

    class _Conn:
        def close(self):
            pass
    monkeypatch.setattr(main_mod.socket, "create_connection", lambda addr, timeout: _Conn())
    assert main_mod._online("site") is True

    def refuse(addr, timeout):
        raise OSError("nodename nor servname provided")
    monkeypatch.setattr(main_mod.socket, "create_connection", refuse)
    assert main_mod._online("site") is False


def test_confluence_host(monkeypatch, cfg):
    from lustre_reporter.sources import atlassian
    cfg.confluence = {"site": "https://wiki.example.net/"}
    assert main_mod._confluence_host(cfg) == "wiki.example.net"
    cfg.confluence = {}
    monkeypatch.setattr(atlassian, "cloud_creds", lambda: ("https://ime.example.net", "e", "t"))
    assert main_mod._confluence_host(cfg) == "ime.example.net"

    def missing():
        raise atlassian.AtlassianError("no creds")
    monkeypatch.setattr(atlassian, "cloud_creds", missing)
    assert main_mod._confluence_host(cfg) is None


# ---------------- slack scheduler ----------------
def test_slack_scheduler_disabled(cfg):
    cfg.slack = {"enabled": False}
    before = threading.active_count()
    assert main_mod._start_slack_scheduler(cfg) is None
    assert threading.active_count() == before


def test_slack_scheduler_enabled_starts_thread(monkeypatch, cfg):
    cfg.slack = {"enabled": True, "webhook_url": "http://hook", "hour": 9}
    import lustre_reporter.daily_report as dr
    monkeypatch.setattr(dr, "now_pt", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(dr, "next_run_pt", lambda hour, now=None: datetime(2100, 1, 1))
    main_mod._start_slack_scheduler(cfg)
    assert any(t.name == "slack-daily-report" for t in threading.enumerate())


# ---------------- main() ----------------
def test_main_publish_now_ok(monkeypatch):
    monkeypatch.setattr(pub, "publish_all", lambda c: {"ok": True})
    monkeypatch.setattr(emf_pub, "publish_all", lambda c: {"ok": False, "error": "emf off"})
    assert main_mod.main(["--publish-now"]) == 0          # Lustre ok -> overall 0


def test_main_publish_now_fail(monkeypatch):
    monkeypatch.setattr(pub, "publish_all", lambda c: {"ok": False, "error": "x"})
    monkeypatch.setattr(emf_pub, "publish_all", lambda c: {"ok": False, "error": "y"})
    assert main_mod.main(["--publish-now"]) == 1          # neither published


def test_main_publish_now_emf_only(monkeypatch):
    monkeypatch.setattr(pub, "publish_all", lambda c: {"ok": False, "error": "lustre off"})
    monkeypatch.setattr(emf_pub, "publish_all", lambda c: {"ok": True})
    assert main_mod.main(["--publish-now"]) == 0          # EMF ok -> overall 0


def test_main_slack_now_ok(monkeypatch):
    import lustre_reporter.daily_report as dr
    monkeypatch.setattr(dr, "send_daily", lambda c: {"ok": True})
    assert main_mod.main(["--slack-now"]) == 0


def test_main_slack_now_fail(monkeypatch):
    import lustre_reporter.daily_report as dr
    monkeypatch.setattr(dr, "send_daily", lambda c: {"ok": False, "error": "x"})
    assert main_mod.main(["--slack-now"]) == 1


class _FakeCtx:
    def load_cert_chain(self, **k):
        pass

    def wrap_socket(self, sock, server_side):
        return sock


class _FakeHttpd:
    def __init__(self):
        self.socket = object()
        self.stopped = False

    def serve_forever(self):
        raise KeyboardInterrupt

    def shutdown(self):
        self.stopped = True


def _patch_serve(monkeypatch, httpd):
    monkeypatch.setattr(main_mod, "ensure_cert", lambda d: ("c", "k"))
    monkeypatch.setattr(main_mod.ssl, "SSLContext", lambda proto: _FakeCtx())
    monkeypatch.setattr(main_mod, "make_server", lambda cfg, cache_ttl=300: httpd)
    monkeypatch.setattr(main_mod, "_start_confluence_scheduler", lambda cfg: None)
    monkeypatch.setattr(main_mod, "_start_slack_scheduler", lambda cfg: None)


def test_main_serves_and_shuts_down(monkeypatch):
    httpd = _FakeHttpd()
    _patch_serve(monkeypatch, httpd)
    assert main_mod.main(["--host", "127.0.0.1", "--port", "0"]) == 0
    assert httpd.stopped is True


def test_main_open_browser(monkeypatch):
    httpd = _FakeHttpd()
    _patch_serve(monkeypatch, httpd)
    opened = {}
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.setdefault("u", url))
    assert main_mod.main(["--open"]) == 0
    assert opened["u"].startswith("https://")


def test_main_bind_error(monkeypatch):
    monkeypatch.setattr(main_mod, "ensure_cert", lambda d: ("c", "k"))
    monkeypatch.setattr(main_mod.ssl, "SSLContext", lambda proto: _FakeCtx())

    def boom(cfg, cache_ttl=300):
        raise OSError("addr in use")
    monkeypatch.setattr(main_mod, "make_server", boom)
    with pytest.raises(SystemExit):
        main_mod.main(["--port", "0"])


def test_ensure_cert_tempfile_fails(monkeypatch, tmp_path):
    # tempfile never created -> ensure_cert's `finally: if cnf_path` false arc
    monkeypatch.setattr(main_mod.shutil, "which", lambda n: "/usr/bin/openssl")

    def boom(*a, **k):
        raise RuntimeError("tmpfail")
    monkeypatch.setattr(main_mod.tempfile, "NamedTemporaryFile", boom)
    with pytest.raises(RuntimeError):
        main_mod.ensure_cert(str(tmp_path / "x"))
