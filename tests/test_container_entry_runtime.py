from __future__ import annotations

import uvicorn


def test_container_entry_starts_foreground_without_cli_context(monkeypatch, tmp_path):
    import dewey_service.container_entry as entry

    config_path = tmp_path / "dewey.yaml"
    tapdb_path = tmp_path / "tapdb.yaml"
    config_path.write_text("application: {}\n", encoding="utf-8")
    tapdb_path.write_text("target: {}\n", encoding="utf-8")
    monkeypatch.setenv("DEWEY_CONFIG", str(config_path))
    monkeypatch.setenv("TAPDB_CONFIG_PATH", str(tapdb_path))
    monkeypatch.setenv("PORT", "8914")
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.setenv("DEPLOYMENT_CODE", "inf9")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg" / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg" / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg" / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg" / "cache"))

    observed: dict[str, object] = {}

    def fake_start(app, **kwargs: object) -> None:
        observed.update(app=app, **kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_start)
    entry.main()
    assert observed == {
        "app": "dewey_service.app:create_app",
        "host": "0.0.0.0",
        "port": 8914,
        "factory": True,
        "proxy_headers": False,
    }
