"""命令行管理账号（首个管理员 / 重置密码 / 查看账号）。

用法：
    python scripts/manage_users.py create-admin --username admin --password "至少8位"
    python scripts/manage_users.py create-user --username 张三 --password "至少8位"
    python scripts/manage_users.py reset-password --username admin --password "新密码"
    python scripts/manage_users.py list
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import auth  # noqa: E402
from db import SessionLocal, init_db  # noqa: E402
from models import User  # noqa: E402


def _get_password(args) -> str:
    password = getattr(args, "password", "") or ""
    if not password:
        password = getpass.getpass("密码（至少 8 位）: ")
        confirm = getpass.getpass("再输入一次: ")
        if password != confirm:
            raise SystemExit("两次密码不一致")
    return password


def main() -> None:
    parser = argparse.ArgumentParser(description="YPCX 账号管理")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-admin", help="创建管理员")
    p.add_argument("--username", required=True)
    p.add_argument("--password", default="")

    p = sub.add_parser("create-user", help="创建普通员工")
    p.add_argument("--username", required=True)
    p.add_argument("--password", default="")

    p = sub.add_parser("reset-password", help="重置密码（下次登录强制改密）")
    p.add_argument("--username", required=True)
    p.add_argument("--password", default="")

    sub.add_parser("list", help="列出账号")

    args = parser.parse_args()
    init_db()
    with SessionLocal() as db:
        if args.command == "list":
            for u in db.query(User).order_by(User.id.asc()).all():
                status = "启用" if u.is_active else "停用"
                print(f"{u.id}\t{u.username}\t{u.role}\t{status}")
            return
        if args.command == "reset-password":
            user = db.query(User).filter(User.username == args.username.strip()).first()
            if not user:
                raise SystemExit(f"账号不存在: {args.username}")
            auth.set_user_password(db, user, _get_password(args), must_change=True)
            auth.revoke_user_sessions(db, user.id)
            print(f"已重置 {user.username} 密码，下次登录需改密")
            return

        role = "admin" if args.command == "create-admin" else "user"
        user = auth.create_user(
            db, args.username, _get_password(args), role=role,
            must_change_password=True,
        )
        print(f"已创建{'管理员' if role == 'admin' else '普通员工'}：{user.username}")


if __name__ == "__main__":
    main()
