"""Online SQLite backup and offline restore. Run as python -m web.backup."""
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path


def folder(database):
    return Path(database).resolve().parent / 'backups'


def snapshots(database):
    return sorted(folder(database).glob('daily-*.sqlite'),reverse=True)


def copy_db(src,dest,reset=False):
    with closing(sqlite3.connect(src.as_uri()+'?mode=ro',uri=True,timeout=10)) as source, closing(sqlite3.connect(dest,timeout=10)) as target:
        source.backup(target,pages=256)
        target.execute('pragma journal_mode=delete')
        if target.execute('pragma quick_check').fetchone()!=('ok',):
            raise ValueError('备份未通过完整性检查')
        target.execute('select id from sources limit 1')
        if reset:
            for table in ('sessions','mailcodes'):
                target.execute('delete from '+table)
            target.execute('update alerts set pending=0')
            if target.execute("select 1 from sqlite_master where type='table' and name='member_prefs'").fetchone():
                target.execute('update member_prefs set rss_token=null')
            target.commit()


def backup(database,manual=False):
    src=Path(database).resolve(strict=True)
    dest=folder(src)
    dest.mkdir(mode=0o700,exist_ok=True)
    name=datetime.now().strftime('manual-%Y%m%d-%H%M%S-%f' if manual else 'daily-%Y%m%d')
    final=dest/(name+'.sqlite')
    if not final.exists():
        tmp=dest/(name+f'.{os.getpid()}.tmp')
        try:
            copy_db(src,tmp)
            tmp.chmod(0o600)
            tmp.replace(final)
        finally:
            tmp.unlink(missing_ok=True)
    keep=max(1,min(30,int(os.getenv('BACKUP_KEEP') or 3)))
    for old in snapshots(src)[keep:]:
        old.unlink(missing_ok=True)
    return final


def restore(database,name):
    src=folder(database)/name
    if src.name!=name or not name.endswith('.sqlite') or not src.is_file() or src.is_symlink():
        raise ValueError('请指定备份文件名')
    dest=Path(database).resolve()
    tmp=dest.with_suffix(f'.{os.getpid()}.restore.tmp')
    copy_db(src,tmp,True)
    if dest.exists():
        print('恢复前已保存',backup(database,True))
        with closing(sqlite3.connect(dest,timeout=10)) as conn:
            conn.execute('pragma wal_checkpoint(truncate)')
            conn.execute('pragma journal_mode=delete')
    if any(Path(str(dest)+ext).exists() for ext in ('-wal','-shm','-journal')):
        raise RuntimeError('请先停止应用并检查数据库占用')
    tmp.chmod(0o600)
    tmp.replace(dest)


if __name__=='__main__':
    db=os.getenv('WEB_DB','data/web.sqlite')
    if sys.argv[1:]==['list']:
        for file in sorted(folder(db).glob('*.sqlite')):
            print(file.name,file.stat().st_size)
    elif sys.argv[1:]==['save']:
        print(backup(db,True))
    elif len(sys.argv)==3 and sys.argv[1]=='restore':
        restore(db,sys.argv[2])
        print('数据库已恢复')
    else:
        raise SystemExit('list | save | restore FILE')
