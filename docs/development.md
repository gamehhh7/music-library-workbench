# 开发与验收

## 运行源码

Windows x64 是受测环境。源码使用 Tk、FFmpeg、FFprobe 与 requirements.txt 中列出的 Python 库。日常使用可直接解压 Windows 发行包。Git 仓库保存应用、夹具生成器、构建配方和上游许可。两份约 100 MB 的 FFmpeg 程序随 Releases 分发。

1. 从同一版本的发行页下载 ZIP 和 `SHA256SUMS.txt`。在 PowerShell 使用 `Get-FileHash -Algorithm SHA256 <ZIP文件>` 核对摘要。
2. 完整解压 ZIP，将包中 `vendor/ffmpeg/` 下的 `bin` 目录放回源码中的同一构建子目录。解释器与依赖既可取自该发行包，也可使用带 Tk 的本机 CPython 安装。
3. 在源码根运行 `python -B desktop_entry.py --cli selftest`。图形界面入口为 `python -B desktop_entry.py`，独立合并向导为 `python -B desktop_entry.py --library-merge`。若使用发行包的私有解释器执行维护脚本，请使用下一节说明的常规 Python。便携解释器将模块搜索路径固定在其安装目录。

## 自动检查

Windows CI 使用标准库即可验证活动源码语法、Win32 读保护、源包指纹、跨进程互斥，停止所拥有的进程树时保留独立进程，以及含中文的后端目录在启动器退出后仍可用、子进程退出后释放临时盘符。如下命令均从仓库根目录运行。每次使用新的工作目录。

```powershell
$run = Join-Path ([IO.Path]::GetTempPath()) ("music-workbench-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $run | Out-Null
python -B dev/windows_contracts.py --work "$run/contracts"
```

完整的桌面与音频测试还需要带 Tk 的本机 Python、项目依赖与上述媒体工具。使用专用状态目录。回归生成短音频、MOVPKG、测试资料库与歌单。涉及回收的情形会把生成的测试文件移入 Windows 回收站。需要可操作 Tk 的 Windows 会话。

```powershell
New-Item -ItemType Directory -Path "$run/state","$run/temp" | Out-Null
$env:MOVPKG_STATE_DIR = "$run/state"
$env:TEMP = "$run/temp"
$env:TMP = $env:TEMP
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
python -B dev/v1_regressions.py --work "$run/scenarios"
python -B dev/release_regressions.py --work "$run/release"
```

后端和窗口联动另有两套检查。将 `$serviceDir` 指向独立配置的本地服务程序目录。`backend_service_smoke.py` 复制指定的程序文件，自建空白测试磁盘，可指定支持 ext4 的 `mke2fs.exe`。桌面用例需要 127.0.0.1:12340 空闲。关闭 Apple Music 与 Apple Devices 后运行合并测试。

```powershell
python -B dev/backend_ui_regressions.py --work "$run/ui-http" --runtime $serviceDir
python -B dev/backend_service_smoke.py --work "$run/service" --runtime $serviceDir --mke2fs $mkfs --boots 1 --desktop
```

发布前另在维护副本中跑 14 个依赖旧夹具的镜像脚本。公开仓库中的回归可以用生成材料运行。正式资料库原生导入、订阅账户、云端回写和 USB 设备同步各需独立环境。

## 制作目录版发行包

`dev/build_release.py` 按白名单装配应用文件。使用常规 CPython 3.12 运行构建器。先准备与目标位数匹配的完整 CPython 3.12.16 安装（含 Tk），以及 Windows x64 的 Pillow 13.0.0；提供含 mutagen 1.48.1、temari 0.3.1 的 site-packages 目录，以及含 pycryptodome 3.15.0 的 site-packages 目录。构建器保留依赖许可证并只取 Windows x64 库。构建输出都应位于源码之外，目标目录和目标文件使用新路径。

```powershell
python -B dev/build_release.py runtime --python-root $pythonRoot --pillow-site $pillowSite --extra-site $extraSite --crypto-site $cryptoSite --runtime "$run/private-runtime"
python -B dev/build_release.py package --runtime "$run/private-runtime" --stage "$run/stage" --archive "$run/MusicLibrary-Workbench-v1.1.0-Windows-x64.zip" --manifest "$run/file-manifest.json"
```

安装目录校验清单记录各文件的大小和 SHA-256。将同一 ZIP 分别解压到英文路径和含中文、空格的路径，以其他目录作为当前工作目录运行三个入口。在新配置目录检查自检、扫描、导出后重新解码、主题、合并向导及服务启停，然后再次核对安装目录摘要。

本版运行时使用 Astral 发布的 python-build-standalone 20261124，文件为 `cpython-3.12.16+20261124-x86_64-pc-windows-msvc-install_only.tar.gz`，下载摘要为 `8152ff5b6c6c044ddbbaa3531dda59cb9ce5bd6cb670d4c9ac2e3ab91afa8778`。构建器会在生成 ZIP 前用私有解释器创建启用证书验证的 TLS 上下文和 urllib 客户端，然后初始化 Tk。
