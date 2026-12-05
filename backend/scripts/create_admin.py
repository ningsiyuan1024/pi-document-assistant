"""在部署的 MongoDB 中创建系统管理员。重复执行会保留现有账号和口令。"""
from __future__ import annotations

import argparse
import asyncio
from getpass import getpass

from pymongo.errors import DuplicateKeyError

from app.auth import AuthService
from app.config import get_settings
from app.storage.mongodb import MongoDB


async def create_admin(username: str) -> int:
    settings = get_settings()
    if settings.storage_mode != "mongo":
        raise ValueError("创建持久账号需要 STORAGE_MODE=mongo")
    username = username.strip()
    if not username:
        raise ValueError("用户名不能为空")
    mongo = MongoDB(settings)
    try:
        await mongo.connect()
        users = mongo.collection("users")
        existing = await users.find_one({"_id": username})
        if existing:
            print(f"账号 {username} 已存在，保留现有角色和口令。")
            return 0 if existing.get("role") == "admin" and not existing.get("dept_id") else 1
        password = getpass("新管理员口令: ")
        if not password or password != getpass("确认口令: "):
            raise ValueError("口令为空或两次输入不同")
        user = AuthService._to_user({"username": username, "password": password, "role": "admin"})
        try:
            await users.insert_one(user)
        except DuplicateKeyError:
            print(f"账号 {username} 已由其他进程创建。请重新检查角色。")
            return 1
        print(f"已创建系统管理员 {username}")
        return 0
    finally:
        await mongo.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(create_admin(args.username)))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
