"""目录版入口：正常启动 GUI，显式参数才运行打包验收。"""
import sys
from pathlib import Path
import json
sys.dont_write_bytecode=True
if Path(sys.executable).stem.casefold()=='musiclibrarycli' or sys.argv[1:2] == ['--cli']:
    if sys.argv[1:2] == ['--cli']:del sys.argv[1]
    try:
        if sys.argv[1:2]==['merge']:
            del sys.argv[1]
            from library_migration import main
        elif sys.argv[1:2]==['bridge']:
            del sys.argv[1]
            from library_bridge import main
        else:
            if len(sys.argv)==1 or sys.argv[1] in ('-h','--help'):
                print('附加命令：merge --help（合并及回退），bridge --help（副本准备与备份）')
            from decrypt_movpkg import main
        raise SystemExit(main() or 0)
    except (OSError,ValueError,RuntimeError) as exc:
        print(str(exc),file=sys.stderr)
        raise SystemExit(2)
if sys.argv[1:2] == ['--library-merge']:
    del sys.argv[1]
    from library_merge_ui import main
    raise SystemExit(main())


from gui import main
raise SystemExit(main())
