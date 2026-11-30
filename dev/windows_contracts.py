"""Dependency-free Windows checks for file ownership, source identity and service teardown."""
import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from file_state import digest, operation_lock, package_digest, read_guard
from process_owner import stop_tree


def verify(work):
    for module in sorted((*PROJECT.glob('*.py'), *(PROJECT/'src').glob('*.py'), *(PROJECT/'dev').glob('*.py'))):
        parse = ast.parse(module.read_text(encoding='utf-8-sig'), filename=str(module))
        compile(parse, str(module), 'exec')
    work.mkdir(parents=True,exist_ok=False)
    path = work/'owned.data'
    path.write_bytes(b'original')
    before = digest(path)
    attempts = [sys.executable,'-B','-c',
                "from pathlib import Path\nimport sys\ntry: Path(sys.argv[1]).write_bytes(b'changed')\n"
                "except PermissionError: sys.exit(32)", str(path)]
    with read_guard(path):
        assert subprocess.run(attempts,timeout=10).returncode == 32
    assert digest(path) == before and subprocess.run(attempts,timeout=10).returncode == 0
    assert before != digest(path)
    source = work/'source.movpkg';source.mkdir()
    (source/'media.frag').write_bytes(b'first')
    initial=package_digest(source)
    (source/'next.frag').write_bytes(b'next')
    assert package_digest(source) != initial
    contender = [sys.executable,'-B','-c',
                 "import sys\nfrom file_state import operation_lock\ntry:\n"
                 " with operation_lock(sys.argv[1], wait_ms=150): pass\nexcept TimeoutError: sys.exit(5)",str(path)]
    with operation_lock(path):
        assert subprocess.run(contender,cwd=PROJECT,timeout=10).returncode==5
    assert subprocess.run(contender,cwd=PROJECT,timeout=10).returncode==0
    marker=work/'child.pid'
    sleeper='import time;time.sleep(55)'
    owner=subprocess.Popen([sys.executable,'-B','-c',
        "import subprocess,sys\nfrom pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-B','-c',sys.argv[2]])\n"
        "Path(sys.argv[1]).write_text(str(child.pid),encoding='ascii')\nchild.wait()",str(marker),sleeper])
    unrelated=subprocess.Popen([sys.executable,'-B','-c',sleeper])
    try:
        until=time.monotonic()+8
        while not marker.exists() and time.monotonic()<until:time.sleep(.03)
        assert marker.is_file()
        stop_tree(owner)
        assert owner.poll() is not None and unrelated.poll() is None
        from process_owner import _kernel,_snapshot
        assert int(marker.read_text(encoding='ascii')) not in _snapshot(_kernel())
    finally:
        if owner.poll() is None:stop_tree(owner)
        unrelated.terminate()
        unrelated.wait(timeout=5)
    # Let the creator exit immediately. Only the child owns the temporary name.
    alias_folder=work/'外部 服务'
    alias_folder.mkdir()
    import shutil
    ping=alias_folder/'ping.exe'
    shutil.copyfile(Path(os.environ['SystemRoot'])/'System32/ping.exe',ping)
    code=('import sys,subprocess; from pathlib import Path; from process_owner import spawn_backend; '
          "p=spawn_backend([sys.argv[1],'-n','4','127.0.0.1'],cwd=Path(sys.argv[1]).parent,"
          'stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print(p.args[0])')
    result=subprocess.run([sys.executable,'-B','-c',code,str(ping)],cwd=PROJECT,check=True,
                          capture_output=True,text=True,timeout=10)
    alias=Path(result.stdout.strip())
    assert str(alias).isascii() and alias.drive!=ping.drive and os.path.samefile(alias,ping)
    until=time.monotonic()+12
    while alias.exists() and time.monotonic()<until:time.sleep(.05)
    assert not alias.exists() and ping.is_file()
    results=['temporary Unicode backend path expires with child','source compiles','write guard','package change','cross-process mutex','owned tree and unrelated process']
    (work/'results.json').write_text(json.dumps({'passed':results},indent=2),encoding='utf8')
    print('PASS ' + ', '.join(results))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work',type=Path,required=True)
    path=parser.parse_args().work.resolve()
    if os.name!='nt' or path.is_relative_to(PROJECT) or PROJECT.is_relative_to(path):
        parser.error('choose a new directory outside the project on Windows')
    verify(path)
