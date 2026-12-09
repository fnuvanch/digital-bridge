"""``serve --mock-port`` moves the embedded mock; the default stays 8410."""
import pytest

from digital_bridge import __main__ as cli


@pytest.fixture
def captured(monkeypatch):
    seen = {}

    async def fake_serve(args, settings, mock_app=None):
        seen.update(args=args, settings=settings, mock_app=mock_app)

    monkeypatch.setattr(cli, "serve", fake_serve)
    return seen


def test_mock_port_defaults_to_8410(captured, tmp_path):
    cli.main(["serve", "--with-mock"], env={"BRIDGE_DB_PATH": str(tmp_path / "b.db"),
                                            "BRIDGE_AUDIT_PATH": str(tmp_path / "a.jsonl")})
    assert captured["args"].mock_port == 8410
    assert captured["settings"].snow_instance_url == "http://127.0.0.1:8410"


def test_mock_port_flag_changes_instance_url_and_port(captured, tmp_path):
    cli.main(["serve", "--with-mock", "--port", "9301", "--mock-port", "9302"],
             env={"BRIDGE_DB_PATH": str(tmp_path / "b.db"),
                  "BRIDGE_AUDIT_PATH": str(tmp_path / "a.jsonl")})
    assert captured["args"].port == 9301 and captured["args"].mock_port == 9302
    assert captured["settings"].snow_instance_url == "http://127.0.0.1:9302"


async def _sync_demo(settings, now):
    import contextlib
    import io

    import httpx

    from digital_bridge.audit import AuditLog
    from digital_bridge.sources.servicenow import ServiceNowSource
    from digital_bridge.store import BridgeStore
    from digital_bridge.sync import SyncWorker
    from mock_servicenow.server import create_app

    app = create_app("u", "p", seed=cli.dated_demo_incidents(now), clock=lambda: now)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://snow")
    src = ServiceNowSource("http://snow", "u", "p", client=client, retry_base_delay=0)
    store = BridgeStore(settings.db_path)
    with contextlib.redirect_stderr(io.StringIO()):
        await SyncWorker(src, store, AuditLog(settings.audit_path), clock=lambda: now).run_once()
    await client.aclose()
    return store.list_incidents(500)


async def test_demo_reruns_do_not_duplicate_incidents(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.chdir(tmp_path)
    t = datetime.now(timezone.utc).replace(microsecond=0)
    for k in range(2):  # two separate runs, each with its own mock and fresh random sys_ids
        settings, _u, _p = cli.build_demo({})
        cli.reset_demo_db({}, settings)
        rows = await _sync_demo(settings, t + timedelta(minutes=10 * k))
        assert len(rows) == 7 and len({r.number for r in rows}) == 7


def test_demo_defaults_use_demo_audit_file():
    settings, _u, _p = cli.build_demo({})
    assert settings.audit_path.as_posix() == "data/audit-demo.jsonl"
    settings, _u, _p = cli.build_demo({"BRIDGE_AUDIT_PATH": "/x/a.jsonl"})
    assert settings.audit_path.as_posix() == "/x/a.jsonl"


def test_reset_removes_default_demo_db_and_sidecars(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings, _u, _p = cli.build_demo({})
    audit = settings.audit_path
    audit.parent.mkdir(parents=True)
    audit.write_text("keep\n")
    files = [settings.db_path, settings.db_path.with_name(settings.db_path.name + "-wal"),
             settings.db_path.with_name(settings.db_path.name + "-shm")]
    for f in files:
        f.write_text("x")
    cli.reset_demo_db({}, settings)
    assert not any(f.exists() for f in files)
    assert audit.read_text() == "keep\n"


def test_reset_never_touches_user_supplied_db(tmp_path):
    mine = tmp_path / "mine.db"
    mine.write_text("precious")
    env = {"BRIDGE_DB_PATH": str(mine)}
    settings, _u, _p = cli.build_demo(env)
    cli.reset_demo_db(env, settings)
    assert mine.read_text() == "precious"


def test_main_resets_demo_db_before_serving(captured, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    old = tmp_path / "data" / "bridge-demo.db"
    old.write_text("stale")
    cli.main(["serve", "--with-mock"], env={})
    assert not old.exists()


def test_cleartext_http_warning(capsys):
    cli.warn_if_cleartext("http://snow.example.com")
    assert "cleartext" in capsys.readouterr().err
    for ok in ("https://snow.example.com", "http://127.0.0.1:8410", "http://localhost:1", "http://[::1]:2"):
        cli.warn_if_cleartext(ok)
    assert capsys.readouterr().err == ""


def test_cleartext_warning_does_not_echo_credentials(capsys):
    cli.warn_if_cleartext("http://user:secret@example.com:8080/path")
    err = capsys.readouterr().err
    assert "secret" not in err and "user" not in err
    assert "example.com:8080" in err
