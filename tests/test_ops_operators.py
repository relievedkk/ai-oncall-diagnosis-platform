"""Operator account CLI tests use only a disposable SQLite schema and fake terminal."""

import json
import secrets
import warnings
from unittest.mock import Mock

import pytest
from pwdlib import PasswordHash
from sqlalchemy import create_engine, text

from oncall_ops import operators

ADD = ["add", "Duty.One", "--display-name", "首班"]


@pytest.fixture
def database(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.execute(
            text(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, "
                "display_name TEXT, password_hash TEXT, role TEXT, is_active BOOLEAN, "
                "failed_login_count INTEGER, updated_at TEXT)"
            )
        )
        db.execute(text("CREATE TABLE web_sessions (user_id INTEGER, token_hash TEXT)"))
        db.execute(
            text(
                "INSERT INTO users VALUES (1,'chief','主管','test-hash','admin',TRUE,0,NULL), "
                "(2,'reader','访客','test-hash','viewer',TRUE,0,NULL)"
            )
        )
        db.execute(text("INSERT INTO web_sessions VALUES (1, 'admin-session')"))
    dispose = engine.dispose
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.setattr(operators, "_engine", lambda: engine)
    monkeypatch.setenv("ADMIN_USERNAME", "reserved-admin")
    monkeypatch.setattr(operators.getpass, "getpass", Mock(return_value=secrets.token_urlsafe(20)))
    yield engine
    dispose()


def test_add_list_and_disable_revoke_only_the_target_sessions(database, capsys):
    password = operators.getpass.getpass.return_value
    assert operators.main(ADD) == 0
    assert operators.getpass.getpass.call_count == 2
    with database.begin() as db:
        row = db.execute(text("SELECT * FROM users WHERE username='duty.one'")).one()
        assert row.role == "operator" and row.is_active
        assert row.password_hash.startswith("$argon2id$")
        assert PasswordHash.recommended().verify(password, row.password_hash)
        db.execute(text("INSERT INTO web_sessions VALUES (:id,'one'), (:id,'two')"), {"id": row.id})
    assert operators.main(["disable", "DUTY.One"]) == 0
    with database.connect() as db:
        assert db.scalars(text("SELECT user_id FROM web_sessions")).all() == [1]
    output = capsys.readouterr()
    assert (
        password not in output.out + output.err and row.password_hash not in output.out + output.err
    )
    assert operators.main(["list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed == [{"username": "duty.one", "display_name": "首班", "is_active": False}]
    assert operators.main([*ADD[:-1], "覆盖尝试"]) == 1
    with database.connect() as db:
        existing = db.execute(text("SELECT * FROM users WHERE id=:id"), {"id": row.id}).one()
        assert existing.display_name == "首班" and not existing.is_active
        assert existing.password_hash == row.password_hash


def test_rejected_names_roles_and_unsupported_arguments(database, capsys):
    for name in ("admin", "Reserved-Admin", "aa", "not valid", "chief", "reader"):
        assert operators.main(["add", name, "--display-name", "值班员"]) == 1
        assert operators.main(["disable", name]) == 1
    assert operators.main([*ADD[:-1], " "]) == 1
    for option in ("--role", "--password"):
        with pytest.raises(SystemExit) as exc:
            operators.main([*ADD, option, "never-print-me"])
        assert exc.value.code == 2
    output = capsys.readouterr()
    assert "never-print-me" not in output.out + output.err
    with database.connect() as db:
        assert db.scalar(text("SELECT COUNT(*) FROM users WHERE is_active")) == 2
        assert db.scalar(text("SELECT COUNT(*) FROM web_sessions")) == 1


def test_password_failure_never_falls_back_to_echo(database, capsys):
    for password in ("too-short", "replace-with-random-admin-password", "x" * 129):
        operators.getpass.getpass.side_effect = [password, password]
        assert operators.main(ADD) == 1
    operators.getpass.getpass.side_effect = ["do-not-print-this", "different-secret"]
    assert operators.main(ADD) == 1

    def unsafe_prompt(prompt):
        warnings.warn("no tty", operators.getpass.GetPassWarning, stacklevel=1)
        pytest.fail("getpass continued after an unsafe fallback")

    operators.getpass.getpass.side_effect = unsafe_prompt
    assert operators.main(ADD) == 1
    output = capsys.readouterr()
    assert "do-not-print-this" not in output.out + output.err
    with database.connect() as db:
        assert db.scalar(text("SELECT COUNT(*) FROM users WHERE role='operator'")) == 0


def test_session_revocation_error_rolls_back_disable_without_logging(database, capsys):
    assert operators.main(ADD) == 0
    with database.begin() as db:
        db.execute(
            text("INSERT INTO web_sessions SELECT id, 'active' FROM users WHERE role='operator'")
        )
        db.execute(
            text(
                "CREATE TRIGGER fail_delete BEFORE DELETE ON web_sessions "
                "BEGIN SELECT RAISE(ABORT, 'private-driver-detail'); END"
            )
        )
    assert operators.main(["disable", "duty.one"]) == 1
    output = capsys.readouterr()
    assert "private-driver-detail" not in output.out + output.err
    with database.connect() as db:
        assert db.scalar(text("SELECT is_active FROM users WHERE role='operator'"))
        assert db.scalar(text("SELECT COUNT(*) FROM web_sessions")) == 2


def test_cli_requires_explicit_postgresql_and_only_opens_the_driver(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(operators.OperatorError):
        operators._engine()
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    with pytest.raises(operators.OperatorError):
        operators._engine()
    driver = Mock()
    monkeypatch.setattr(operators, "create_engine", driver)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/example")
    operators._engine()
    assert driver.call_args.args[0].drivername == "postgresql+psycopg"
    assert driver.call_args.kwargs["hide_parameters"] is True
