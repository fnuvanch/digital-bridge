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
