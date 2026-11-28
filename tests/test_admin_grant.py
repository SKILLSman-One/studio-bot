from dataclasses import replace
from unittest.mock import Mock

import pytest

from studio_bot.auth import AdminAuth
from studio_bot.config import Settings, UserError
from studio_bot.store import Store


async def test_explicit_grant_preserves_existing_admin_and_requires_password(ui, capsys):
    assert await ui.auth.login(99, "correct-password")
    original_epoch = ui.store.callback_epoch
    people = [tuple(row) for row in ui.store.all("SELECT * FROM people")]
    settings = replace(ui.settings, admin_ids=(99, 30), admin_grant_request="new-admin:30")
    auth = AdminAuth(ui.store, settings, clock=ui.store.clock)
    assert auth.logged_in(99) and auth.allowed(30) and not auth.logged_in(30)
    assert auth.recipients() == (99,)
    assert not await auth.login(40, "correct-password")
    assert not await auth.login(30, "incorrect")
    assert await auth.login(30, "correct-password")
    assert auth.logged_in(30) and set(auth.recipients()) == {99, 30}
    assert ui.store.callback_epoch == original_epoch
    assert [tuple(row) for row in ui.store.all("SELECT * FROM people")] == people
    settings.admin_grant_request = ""
    assert AdminAuth(ui.store, settings).allowed(30)
    output = capsys.readouterr().out
    assert "Admin grant: OK; user_id=30; state=applied" in output
    assert settings.password_hash not in output and "correct-password" not in output


def test_grant_is_one_off_and_cannot_reauthorize_a_removed_member(ui):
    settings = replace(ui.settings, admin_ids=(99, 30), admin_grant_request="once:30")
    AdminAuth(ui.store, settings)
    AdminAuth(ui.store, settings)
    assert len(ui.store.all("SELECT * FROM audit WHERE action='server_grant_admin'")) == 1
    with ui.store.db:
        ui.store.db.execute("DELETE FROM admin_members WHERE user_id=30")
    assert not AdminAuth(ui.store, settings).allowed(30)
    settings.admin_grant_request = "once:99"
    with pytest.raises(UserError, match="уже использована"):
        AdminAuth(ui.store, settings)
    assert {r[0] for r in ui.store.all("SELECT * FROM admin_members")} == {99}


def test_disallowed_or_banned_grant_is_not_recorded(ui):
    settings = replace(ui.settings, admin_grant_request="restricted:20")
    with pytest.raises(UserError, match="ADMIN_IDS"):
        AdminAuth(ui.store, settings)
    settings.admin_ids = (99, 20)
    ui.store.set_banned(20, True, 99)
    with pytest.raises(UserError, match="заблокирован"):
        AdminAuth(ui.store, settings)
    assert not ui.store.one("SELECT * FROM runtime_state WHERE key='admin_grant:restricted'")
    assert not ui.store.one("SELECT * FROM admin_members WHERE user_id=20")
    assert not ui.store.one("SELECT * FROM audit WHERE action='server_grant_admin'")


def test_explicit_grant_with_no_config_filter_does_not_open_other_accounts(ui):
    settings = replace(ui.settings, admin_ids=(), admin_grant_request="one:30")
    auth = AdminAuth(ui.store, settings)
    assert auth.allowed(99) and auth.allowed(30)
    assert not auth.allowed(20) and not auth.allowed(40)


@pytest.mark.parametrize("value", ["no-id", "../path:30", "x:0", "x:-1", "x:30,40", "x:9223372036854775808", "x:３０", "x:30\n"])
def test_invalid_grant_configuration_fails_closed(tmp_path, monkeypatch, value):
    (tmp_path / "studio.toml").write_text('rooms=["4"]', encoding="utf-8")
    monkeypatch.setenv("STUDIO_ADMIN_GRANT_REQUEST", value)
    with pytest.raises(UserError, match="STUDIO_ADMIN_GRANT_REQUEST"):
        Settings.load(tmp_path, False)


def test_grant_setting_loads_from_environment(tmp_path, monkeypatch):
    (tmp_path / "studio.toml").write_text('rooms=["4"]', encoding="utf-8")
    monkeypatch.setenv("STUDIO_ADMIN_GRANT_REQUEST", "new-admin:30")
    assert Settings.load(tmp_path, False).admin_grant() == ("new-admin", 30)


def test_startup_snapshots_old_roster_before_grant(tmp_path, monkeypatch):
    import studio_bot.__main__ as cli

    settings = Settings(tmp_path, admin_ids=(99, 30))
    store = Store(settings.data / "studio.sqlite3")
    with store.db:
        store.db.execute("INSERT INTO admin_members VALUES (99)")
        store.db.execute("INSERT INTO runtime_state VALUES ('admin_roster_frozen','1')")
    store.close()
    settings.admin_grant_request = "startup:30"
    monkeypatch.setattr(cli.Settings, "load", Mock(return_value=settings))
    monkeypatch.setattr(cli, "validate_local", Mock())
    monkeypatch.setattr("sys.argv", ["studio_bot", "run"])

    async def local_run(loaded):
        working = Store(loaded.data / "studio.sqlite3")
        try:
            assert AdminAuth(working, loaded).allowed(30)
        finally:
            working.close()

    monkeypatch.setattr(cli, "run", local_run)
    assert cli.main() == 0
    import sqlite3

    with sqlite3.connect(settings.data / "backups/studio-before-admin-startup.sqlite3") as saved:
        assert saved.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert saved.execute("SELECT * FROM admin_members").fetchall() == [(99,)]


def test_grant_without_working_database_stops_before_runtime(tmp_path, monkeypatch):
    import studio_bot.__main__ as cli

    settings = Settings(tmp_path, admin_grant_request="missing:30")
    settings.data.mkdir()
    monkeypatch.setattr(cli.Settings, "load", Mock(return_value=settings))
    monkeypatch.setattr(cli, "validate_local", Mock())
    runtime = Mock()
    monkeypatch.setattr(cli, "run", runtime)
    monkeypatch.setattr("sys.argv", ["studio_bot", "run"])
    assert cli.main() == 1
    runtime.assert_not_called()
    assert not (settings.data / "studio.sqlite3").exists()
