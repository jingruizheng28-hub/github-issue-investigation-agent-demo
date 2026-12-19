from pathlib import Path
import hashlib,zlib,tempfile
def snapshot(repo,git,label):
    assert repo.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
    folder=repo/'.git'
    ref=folder/(folder/'HEAD').read_text().strip().removeprefix('ref: ')
    assert ref.resolve().is_relative_to((folder/'refs/heads').resolve())
    tree=git('write-tree')
    parent='parent '+ref.read_text().strip()+'\n' if ref.exists() else ''
    author='Fixture <fixture@example.test> 1797465600 +0000'
    data=f'tree {tree}\n{parent}author {author}\ncommitter {author}\n\n{label}\n'.encode()
    raw=b'commit '+str(len(data)).encode()+b'\0'+data
    oid=hashlib.sha1(raw).hexdigest()
    obj=folder/'objects'/oid[:2]/oid[2:]
    obj.parent.mkdir(exist_ok=True)
    if not obj.exists():obj.write_bytes(zlib.compress(raw))
    ref.write_bytes(oid.encode()+b'\n')
    return oid
