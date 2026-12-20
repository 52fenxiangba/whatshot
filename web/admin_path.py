"""Read or reset the admin path from the deployment terminal."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys


def main():
    db=Path(os.getenv('WEB_DB','data/web.sqlite')).resolve(strict=True)
    with closing(sqlite3.connect(db.as_uri()+'?mode=rw',uri=True)) as conn, conn:
        if sys.argv[1:]==['reset']:
            conn.execute("delete from settings where k='admin_path'")
            print('已恢复 /admin，请重启 web 服务')
        elif sys.argv[1:] in ([],['show']):
            row=conn.execute("select v from settings where k='admin_path'").fetchone()
            print(row[0] if row else '/admin')
        else:
            raise SystemExit('python -m web.admin_path [show|reset]')


if __name__=='__main__':
    main()
