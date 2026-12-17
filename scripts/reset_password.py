#!/usr/bin/env python3
"""Local operator recovery; requires direct database access and interactive terminal."""
import argparse
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"apps/api"))

def reset(path,email,password):
    from app import db,engine
    from app.main import password_hash
    if not path.is_file():raise ValueError("Database does not exist")
    if not 10<=len(password)<=128:raise ValueError("Use a password of 10–128 characters")
    db.DB_PATH=str(path)
    db.init()
    digest=password_hash(password)
    with db.db() as con:
        con.execute("BEGIN IMMEDIATE")
        user=con.execute("SELECT * FROM users WHERE email=?",(email.strip().lower(),)).fetchone()
        if not user:raise ValueError("No such account")
        _,prefs=engine.user_data(user);prefs["agent_paused"]=True;prefs["schedule"]=False;prefs["mode"]="review"
        con.execute("UPDATE users SET password=?,preferences=?,next_run=0 WHERE id=?",(digest,json.dumps(prefs),user["id"]))
        con.execute("DELETE FROM sessions WHERE user_id=?",(user["id"],))
        con.execute("DELETE FROM intake_keys WHERE user_id=?",(user["id"],))
        db.event(con,user["id"],"security","Operator password recovery; sessions and intake token revoked, automation paused")

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database",type=Path);parser.add_argument("email")
    args=parser.parse_args()
    if not sys.stdin.isatty():parser.exit(1,"Run from an interactive terminal.\n")
    p1=getpass.getpass("New password: ");p2=getpass.getpass("Confirm new password: ")
    if p1!=p2:parser.exit(1,"Passwords do not match.\n")
    try:reset(args.database,args.email,p1)
    except ValueError as exc:parser.exit(1,f"Recovery failed: {exc}\n")
    print("Password reset; other sessions and intake token revoked, automation paused.")
