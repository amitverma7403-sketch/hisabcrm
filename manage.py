"""Create or reset the boss login:  python manage.py boss"""
import getpass
import sys

from app import db, security


def boss():
    db.init()
    username = input("Boss username: ").strip()
    name = input("Your name: ").strip() or username
    password = getpass.getpass("Password (min 8 characters): ")
    if not username or len(password) < 8 or password != getpass.getpass("Password again: "):
        sys.exit("Username empty, password too short, or passwords do not match.")
    row = db.one("SELECT id FROM users WHERE username=?", username)
    hashed = security.hash_password(password)
    if row:
        db.run("UPDATE users SET name=?, password=?, role='boss', active=1 WHERE id=?", name, hashed, row["id"])
        db.run("DELETE FROM sessions WHERE user_id=?", row["id"])
    else:
        db.run("INSERT INTO users(username, name, password, role) VALUES(?,?,?,'boss')", username, name, hashed)
    print("Done. You can log in now.")


if __name__ == "__main__":
    if sys.argv[1:] != ["boss"]:
        sys.exit(__doc__)
    boss()
