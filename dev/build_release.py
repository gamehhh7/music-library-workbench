"""Build the Windows x64 onedir release from explicit local runtime and dependency inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import zipfile

PROJECT = Path(__file__).resolve().parents[1]
MODULES = (
    'catalog_id decrypt_movpkg desktop_entry export_store file_state gui gui_layout gui_tasks '
    'library_bridge library_db_candidate library_merge_ui library_migration m4p_source '
    'movpkg_decrypt music_library net_state process_owner project_paths recycle_policy ui_support wrapper_session'
).split()
BIN = 'vendor/ffmpeg/ffmpeg-9.0.2-essentials_build'
FILES = ([n + '.py' for n in MODULES] + ['src/' + n + '.py' for n in ('__init__','alac_fix','defrag','mp4')]
         + ['启动GUI.bat','命令行.bat','资料库合并.bat','requirements.txt','README.md',
            'third_party/NOTICES.md','vendor/prefetch_template.json',BIN+'/bin/ffmpeg.exe',BIN+'/bin/ffprobe.exe',BIN+'/LICENSE'])


def copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(dst)
    shutil.copyfile(src, dst)


def files(root):
    return sorted(p for p in root.rglob('*') if p.is_file())


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def metadata(packages, pattern, dest):
    found, = packages.glob(pattern + '.dist-info')
    for f in files(found):
        rel = f.relative_to(found)
        if (f.name in ('METADATA','WHEEL','top_level.txt')
                or 'licenses' in rel.parts or f.name.startswith(('LICENSE','COPYING','AUTHORS'))):
            copy(f,dest/found.name/rel)


def runtime(a):
    root = a.runtime.resolve()
    if root.is_relative_to(PROJECT) or PROJECT.is_relative_to(root):
        raise ValueError('请在源码之外准备新运行时')
    root.mkdir(parents=True,exist_ok=False)
    python = a.python_root.resolve()
    packages = a.pillow_site or python/'Lib/site-packages'
    site = root/'Lib/site-packages'
    for name in ('python.exe','pythonw.exe','python3.dll','python312.dll','vcruntime140.dll',
                 'vcruntime140_1.dll','LICENSE.txt'):
        copy(python/name,root/name)
    for p in (python/'DLLs').iterdir():
        if p.suffix.lower() in {'.dll','.pyd'} and not p.name.startswith(('_test','_ctypes_test')):
            copy(p,root/'DLLs'/p.name)
    lib=python/'Lib'
    omitted={'site-packages','__pycache__','test','tests','idlelib','turtledemo','ensurepip','venv',
             'lib2to3','pydoc_data','distutils'}
    with zipfile.ZipFile(root/'python312.zip','x',zipfile.ZIP_DEFLATED,compresslevel=7) as standard:
        for p in lib.rglob('*.py'):
            name=p.relative_to(lib)
            if not omitted.intersection(name.parts):
                standard.write(p,name.as_posix())
    for name in ('tcl8','tcl8.6','tk8.6'):
        folder=python/'tcl'/name
        for p in files(folder):
            rel=p.relative_to(folder)
            if 'demos' not in rel.parts:
                copy(p,root/'tcl'/name/rel)
    packages_by_name=[('PIL',packages,'pillow-13.0.0'),('Crypto',a.crypto_site,'pycryptodome-3.15.0'),
                      ('mutagen',a.extra_site,'mutagen-1.48.1'),('temari',a.extra_site,'temari-0.3.1')]
    for name,source,index in packages_by_name:
        for p in files(source/name):
            rel=p.relative_to(source)
            if name=='temari' and rel.as_posix() not in {'temari/__init__.py','temari/lib/windows-x86_64/temari.dll'}:
                continue
            if (not {'__pycache__','SelfTest','tests','test'}.intersection(rel.parts)
                    and p.suffix.lower() in {'.py','.pyd','.dll','.pem','.dat','.txt'}):
                copy(p,site/rel)
        metadata(source,index,site)
    copy(PROJECT/'third_party/temari-LICENSE.txt',site/'temari-0.3.1.dist-info/LICENSE')
    (root/'python312._pth').write_text('python312.zip\nDLLs\n.\nLib/site-packages\n..\n',encoding='ascii')
    # urllib constructs its HTTPS handler even for a local HTTP status request.
    # Exercise the real portable interpreter before any release archive exists.
    subprocess.run([str(root/'python.exe'),'-B','-c',
                    'import ssl, urllib.request, tkinter, PIL, mutagen, temari; '
                    'from Crypto.Cipher import AES; '
                    'assert ssl.create_default_context().verify_mode == ssl.CERT_REQUIRED; '
                    'urllib.request.build_opener(urllib.request.ProxyHandler({})); '
                    'r=tkinter.Tk(); r.withdraw(); r.update(); r.destroy()'],
                   check=True,timeout=30)


def package(a):
    stage,archive,manifest = (p.resolve() for p in (a.stage,a.archive,a.manifest))
    for dest in (stage,archive,manifest):
        if dest.is_relative_to(PROJECT) or PROJECT.is_relative_to(dest) or dest.exists():
            raise ValueError('每个输出须使用项目外的新路径：'+str(dest))
    stage.mkdir(parents=True)
    if not (a.runtime/'python312._pth').is_file():
        raise ValueError('缺少已准备的私有运行时')
    shutil.copytree(a.runtime,stage/'runtime')
    for name in FILES:
        copy(PROJECT/name,stage/name)
    entries=files(stage)
    hashes={p.relative_to(stage).as_posix():dict(size=p.stat().st_size,sha256=digest(p)) for p in entries}
    archive.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(archive,'x',zipfile.ZIP_DEFLATED,compresslevel=6) as z:
        for p in entries:
            z.write(p,'MusicLibrary-1.1/'+p.relative_to(stage).as_posix())
    with zipfile.ZipFile(archive) as z:
        if z.testzip() is not None or len(z.infolist())!=len(entries):
            raise ValueError('ZIP 校验失败')
    manifest.parent.mkdir(parents=True,exist_ok=True)
    manifest.write_text(json.dumps(dict(archive=archive.name,sha256=digest(archive),bytes=archive.stat().st_size,
                                        files=hashes),ensure_ascii=False,indent=2),encoding='utf-8')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    cmd=parser.add_subparsers(dest='cmd',required=True)
    for name,args,fn in [('runtime',('python-root','extra-site','crypto-site','runtime'),runtime),
                         ('package',('runtime','stage','archive','manifest'),package)]:
        sub=cmd.add_parser(name)
        for arg in args:
            sub.add_argument('--'+arg,type=Path,required=True)
        if name=='runtime':
            sub.add_argument('--pillow-site',type=Path,help='site-packages containing the x64 CPython 3.12 Pillow wheel')
        sub.set_defaults(run=fn)
    a=parser.parse_args()
    a.run(a)


if __name__=='__main__':
    main()
