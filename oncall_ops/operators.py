"""Manage local operator accounts against an already migrated PostgreSQL database."""

import argparse
import getpass
import json
import os
import re
import sys
import warnings

from pwdlib import PasswordHash
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from app.core.credentials import secrets_equal
from app.local_env import PLACEHOLDERS
from app.models.auth import USERNAME_PATTERN


class OperatorError(Exception):
    """Only fixed, non-sensitive messages may reach the terminal."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes unknown arguments, possibly including a password.
        super().error("参数无效。请查看 --help，密码只能在终端提示后输入。")


def _parse(argv):
    parser = _Parser(prog="python -m oncall_ops.operators", description="管理本地值班员账号")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="创建值班员", allow_abbrev=False)
    add.add_argument("username")
    add.add_argument("--display-name", required=True)
    disable = commands.add_parser("disable", help="停用值班员并撤销全部登录会话")
    disable.add_argument("username")
    commands.add_parser("list", help="列出所有值班员，包括已停用账号")
    args = parser.parse_args(argv)
    if args.command != "list":
        name = args.username.strip()
        if not 3 <= len(name) <= 64 or not re.fullmatch(USERNAME_PATTERN, name):
            raise OperatorError("用户名须为 3–64 位字母、数字或 _ . @ -")
        args.username = name.casefold()
        if args.username in {"admin", os.getenv("ADMIN_USERNAME", "").strip().casefold()}:
            raise OperatorError("不能用此命令管理管理员账号")
    if args.command == "add":
        args.display_name = args.display_name.strip()
        if not 1 <= len(args.display_name) <= 100 or not args.display_name.isprintable():
            raise OperatorError("显示名须为 1–100 个可打印字符")
    return args


def _password_hash() -> str:
    # Abort before getpass can fall back to an echoing stdin prompt.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("新密码：")
        confirm = getpass.getpass("再次输入密码：")
    if not secrets_equal(password, confirm):
        raise OperatorError("两次输入的密码不一致")
    if len(password.strip()) < 12 or len(password) > 128 or password.strip() in PLACEHOLDERS:
        raise OperatorError("密码须为 12–128 个字符，不能使用配置占位符")
    return PasswordHash.recommended().hash(password)


def _engine() -> Engine:
    # Avoid application startup, implicit .env loading, schema changes and bootstrap users.
    value = os.environ.get("DATABASE_URL")
    if not value:
        raise OperatorError("请在受控环境中设置 DATABASE_URL")
    url = make_url(value)
    if url.get_backend_name() != "postgresql":
        raise OperatorError("仅支持 PostgreSQL")
    return create_engine(url.set(drivername="postgresql+psycopg"), hide_parameters=True)


def _execute(engine: Engine, args) -> str:
    if args.command == "list":
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT username, display_name, is_active FROM users "
                    "WHERE role = 'operator' ORDER BY username"
                )
            )
            return json.dumps([dict(row) for row in rows.mappings()], ensure_ascii=False, indent=2)
    if args.command == "add":
        values = {
            "username": args.username,
            "display_name": args.display_name,
            "password_hash": _password_hash(),
        }
        with engine.begin() as connection:
            created = connection.scalar(
                text(
                    "INSERT INTO users (username, display_name, password_hash, role, is_active, "
                    "failed_login_count) VALUES (:username, :display_name, :password_hash, "
                    "'operator', TRUE, 0) ON CONFLICT (username) DO NOTHING RETURNING id"
                ),
                values,
            )
            if created is None:
                raise OperatorError("用户名已存在，未修改原账号")
        return "值班员已创建"
    with engine.begin() as connection:
        uid = connection.scalar(
            text(
                "UPDATE users SET is_active = FALSE, updated_at = CURRENT_TIMESTAMP "
                "WHERE username = :username AND role = 'operator' RETURNING id"
            ),
            {"username": args.username},
        )
        if uid is None:
            raise OperatorError("未找到可停用的值班员账号")
        connection.execute(text("DELETE FROM web_sessions WHERE user_id = :id"), {"id": uid})
    return "值班员已停用，全部登录会话已撤销"


def main(argv=None) -> int:
    try:
        args = _parse(argv)
        engine = _engine()
        try:
            result = _execute(engine, args)
        finally:
            engine.dispose()
        print(result)
        return 0
    except OperatorError as exc:
        print(str(exc), file=sys.stderr)
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("输入已取消或当前终端无法隐藏密码", file=sys.stderr)
    except Exception:
        # Do not print driver diagnostics, bound parameters, DSNs or password hashes.
        print("操作失败，请检查数据库连接、权限及迁移状态", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
