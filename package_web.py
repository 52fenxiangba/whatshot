"""Build a Baota release from a clean Git tag and optionally its predecessor."""
import subprocess
import sys
import zipfile
from io import BytesIO
from pathlib import Path

version=sys.argv[1]
dest=Path(sys.argv[2]).resolve()
target=dest/version
target.mkdir(parents=True,exist_ok=False)
def read_tag(tag):
    return zipfile.ZipFile(BytesIO(subprocess.check_output(['git','-c','safe.directory=*','archive','--format=zip',tag,'web','whats_hot_api','README.md','LICENSE','THIRD_PARTY_NOTICES.md','pyproject.toml','Dockerfile','.dockerignore','compose.yaml','install.sh','rollback.sh','宝塔部署.md'])))
with read_tag(version) as z:
    for path in z.namelist():
        if path.endswith('/'):
            continue
        folder={'rollback.sh':'恢复','宝塔部署.md':'说明'}.get(path,'更新')
        z.extract(path,target/folder)
if len(sys.argv)>3:
    with read_tag(sys.argv[3]) as old:
        old.extractall(target/'恢复',members=[n for n in old.namelist() if n!='rollback.sh'])
elif version!='v0.1.0':
    raise ValueError('需要指定上一版本标签')
archive=dest/f'whatshot-baota-{version}.zip'
with zipfile.ZipFile(archive,'x',zipfile.ZIP_DEFLATED) as z:
    for p in target.rglob('*'):
        if p.is_file():
            z.write(p,p.relative_to(target))
with zipfile.ZipFile(archive) as z:
    assert not z.testzip()
    assert {p.split('/')[0] for p in z.namelist()}=={'更新','恢复','说明'}
    assert not any(Path(p).name=='.env' or p.endswith(('.sqlite','.pyc','.log')) for p in z.namelist())
    print(archive,len(z.namelist()))
