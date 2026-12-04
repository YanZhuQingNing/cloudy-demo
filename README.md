# Cloudy 冷文件归档

Cloudy 在普通目录中筛选冷文件，把内容分块加密上传。它从目标完整读回每个分块并核对整文件 SHA-256，随后在原位置留下 `.cloudy` 标记，释放本地文件内容。原生 Tk 桌面窗口和 CLI 共用 SQLite 数据库、密钥和归档引擎。GUI 大约每秒刷新一次，后台调度可在窗口关闭后继续运行。

## 先试一次

从发布页下载 Windows 桌面程序、Windows 命令行程序或 Linux 的 Python 安装包。要直接使用下方命令，把所需安装包放在项目根目录的 `dist` 文件夹中。[下载 Cloudy 0.9.0](https://github.com/YanZhuQingNing/cloudy-demo/releases/tag/v0.9.0)

Windows x64 双击 `dist/Cloudy-0.9.0.exe` 打开无终端桌面窗口。PowerShell 使用 `dist/cloudy-cli-0.9.0.exe`，两个程序共用已连接的网盘和任务。任务页可逐项设置自动调度和跳过目录。以下示例使用空目录和独立状态。

```powershell
.\dist\cloudy-cli-0.9.0.exe demo .\cloudy-example
.\dist\Cloudy-0.9.0.exe --state .\cloudy-example\state gui
```

Linux 需要 Python 3.11 或更新版。桌面窗口还需要系统 Tk。在 Debian 或 Ubuntu 可安装 `python3-tk` 和 `python3-venv`。安装目录中的 wheel 后，`cloudy` 命令可以从任意目录运行。

Linux 包附带 `Terminal=false` 的应用菜单入口。使用独立虚拟环境时，可将 `linux/cloudy-archive.desktop` 复制到 `~/.local/share/applications/`，并将其中的 `Exec` 改为该虚拟环境里 `cloudy-gui` 的绝对路径。

```sh
python3 -m venv .venv
.venv/bin/pip install dist/cloudy_archive_demo-0.9.0-py3-none-any.whl
.venv/bin/cloudy demo ./cloudy-example
.venv/bin/cloudy-gui --state ./cloudy-example/state gui
```

从源码运行可用 `python -m pip install -r requirements.txt`，然后运行 `python app.py gui`。Windows 从源码双击 `app.pyw` 也可无终端打开界面。后续示例中的 `cloudy` 可替换成 `.\dist\cloudy-cli-0.9.0.exe` 或 `python app.py`。

## 接入百度和夸克

1. 打开「存储目标 → 打开网关」，或运行 `cloudy gateway start`。首次启动会下载 OpenList v4.2.10 的官方原生发行包并核对固定的 SHA-256。网关使用独立数据目录，默认监听本机 127.0.0.1 的 5244 端口。打开本机管理页，按初始化向导设置管理员。[OpenList 管理页](http://127.0.0.1:5244/) · [上游发行包](https://github.com/OpenListTeam/OpenList/releases/tag/v4.2.10)
2. 选择「连接网盘」。夸克使用 Cookie，远端目录可指定文件夹 ID。百度使用按 OpenList 百度驱动指引取得的 refresh token，远端目录可指定已有文件夹路径。百度快捷配置采用驱动自带的在线续签服务。如果使用自己的百度开放平台应用，可以在 OpenList 管理页配置自有客户端凭据，再用「已有目标」接入。凭据在本机输入。[夸克驱动说明](https://doc.oplist.org/guide/drivers/quark) · [百度驱动说明](https://doc.oplist.org/guide/drivers/baidu)
3. 连接成功后，Cloudy 为该挂载创建独立的 WebDAV 用户，执行随机对象的写入、回读和清理。已有 OpenList 或其他 WebDAV 服务可以直接填写已存在目录的 URL 和凭据。外部服务器使用 HTTPS。用户需要 WebDAV 读取、管理、创建或上传、删除权限。

```sh
cloudy gateway connect quark quark --admin admin
cloudy gateway connect baidu baidu --admin admin
cloudy target list
cloudy target test quark
```

管理员密码和网盘凭据由命令交互读取。可传 `--root` 指定云端归档目录，传 `--otp` 输入管理员的双重验证码。若上游授权失效，在 OpenList 管理页更新相应挂载，再运行 `target test`。如果创建网盘挂载成功、后续步骤失败，可在管理页检查 `/cloudy-目标名` 的状态，修复后用「已有目标」继续接入。

离线安装网关可运行 `cloudy gateway install --archive 文件路径`，使用相同的校验值。`cloudy gateway serve` 适合让系统服务在前台托管网关。Linux 的官方网关二进制面向 glibc 系统。

## 创建任务与恢复

新任务默认每 7 天扫描一次，归档超过 30 天未读且未修改的普通文件，使用 4 MiB 分块。新任务的自动调度默认暂停，开启后到期即可执行。已有任务沿用保存的扫描间隔和冷却天数。GUI 中对应「新建任务 → 预览 → 立即归档」。

在「新建任务」或选中任务后的「备份设置」中，可点选多个存储目标。每个目标保存同一份完整的加密归档。全部目标回读通过后才提交标记、释放该项原件。恢复时按标记中记录的目标逐块验证，遇到离线、缺块或认证失败会尝试其他副本。目标、块大小和最大同时上传数可在任务运行期间保存，从下一轮扫描生效，已有标记仍使用归档时记录的目标。

```sh
cloudy job add "/home/me/Games" quark baidu --granularity directory --chunk-mib 128
cloudy job backup d1 --targets quark baidu --chunk-mib 256 --max-uploads 4
cloudy job backup d1 --max-uploads 2
cloudy job backup d1
```

分块容量可设为 1–256 MiB。末块按实际内容写入，密文和恢复清单有少量额外开销。Cloudy 在内存中对整块进行认证加密和回读校验，块越大，同时处理的文件或分块越少。通过 WebDAV 传输大块时，临时目录会暂存正在传输的密文。升级时，正在运行的旧调度进程需退出并从新版启动，才能执行多目标、大分块或自定义并发数的任务。

```sh
cloudy job add "/home/me/资料" quark --days 30 --policy both --minutes 10080 --chunk-mib 4
cloudy job list
cloudy job preview 1
cloudy job run 1
cloudy job schedule 1 on
cloudy job schedule 1 status
cloudy restore "/home/me/资料/照片集.zip.cloudy"
```

- Windows 路径可以直接写成 `"D:\资料"`。任务编号由 `job add` 返回。
- 「归档粒度」默认是「按文件」。游戏库可选「按一级子目录」，CLI 对应 `cloudy job add "D:\Games" quark --days 30 --granularity directory`。每个直接子目录独立判断，任意深度的文件近期被访问或修改都会让整个子目录跳过。源目录直属普通文件逐个判断，每个符合条件的文件各有一个恢复标记。直属文件和相邻子目录分别判断。预览会显示候选文件和目录，以及因近期活动而跳过的目录和触发该规则的文件。
- 整个子目录通过检查后，Cloudy 把所有成员内容与目录索引合在一起，按任务设定的容量分块加密上传。内容和索引合计能装进一块时，云端只有一个文件。较大的目录按块容量向上取整，末块带有恢复清单。各一级子目录分别打包，源目录直属普通文件仍逐个归档。完成远端回读校验和本地复核后，整棵子树替换为一个同级的 `游戏名.cloudy`。恢复该标记即可还原文件、空文件和空子目录。完全没有文件的一级目录保持原样。遇到无可靠访问时间、不可读取的内容、链接、已存在的标记或不支持的特殊属性时，整个子目录保留。
- 默认使用最近访问和修改两个时间。Windows 对应启用最后访问更新的本地 NTFS，Linux 从挂载选项识别 `noatime`。若系统不能提供可用访问时间，任务会报错。按文件归档时可选 `--policy mtime`，只检查修改时间。文件系统的延迟更新时间会影响阈值附近的判断。
- `schedule stop` 会让调度器完成正在执行的一轮后退出。未开启开机自启时，重启电脑后需要手动开启调度。若已有 cron、systemd timer 或 Windows 任务计划，可以直接定期调用 `cloudy worker --once`，它只执行已到期任务。
- 「操作记录」和 `cloudy events` 都可以查看归档与恢复记录。打开标记需要显式执行恢复，也可以用 GUI 的「从标记恢复」。同名文件已经存在时，恢复会停止。
- 从云端恢复会保留原修改时间，并将访问时间更新为本次恢复时间。若任务明确选择「仅修改时间超期」，恢复的旧文件在下一轮仍可能符合该规则。

## 单个任务的自动调度

任务页每行显示扫描目录、目标、自动调度、下次执行和跳过目录数。点击该行的调度状态，或选中该行后使用下方的「开启自动调度」「暂停自动调度」。开启时会按需启动共享后台。暂停后，已经开始的一次归档可以完成，下一轮跳过这个任务；手动预览和立即归档仍可使用。后台运行时关闭 GUI 也会继续处理已开启的到期任务。

```sh
cloudy job schedule d1 on
cloudy job schedule d1 off
cloudy job schedule d1 status
```

新建任务可用 `job add ... --schedule on` 立即启用。升级已有任务时，若原先启用了后台调度或开机自启，则沿用开启状态，否则初始为暂停。升级前通过外部定时器直接执行 `worker --once` 的用户，需要为要自动归档的任务开启调度。每个任务保留原有间隔、下次执行时间和跳过目录。`schedule start/stop` 只控制共享后台进程。开机自启仍在「设置」中统一管理。

## 按任务跳过指定目录

新建任务时在「跳过目录」点「批量添加…」。已有任务可以点自己那一行的「跳过目录」数量，或选中任务再点「管理跳过目录」。弹窗显示任务编号和源目录；批量增删只作用于这个任务。

- Windows 会打开系统文件夹选择器。按住 Ctrl 点选多个文件夹，或用 Shift 连选，然后点「添加所选」。需要从其他位置继续添加时，先勾选「添加后继续选择其他位置」再点「添加所选」。回到选择器后，标题会显示暂选数量。最后一批直接点「添加所选」，中途点「取消」会丢弃整批暂选。
- Linux 在目录树中勾选文件夹，可以展开其他层级继续勾选，最后点「添加选中」。

任务窗口会列出所选目录。点「保存」后，下一次预览、手动归档和定时扫描都会使用新清单。

- 按文件归档时，扫描会绕过选中的整个子树，其他位置的同名目录独立处理。
- 按一级子目录归档时，如果任务源是 `D:\Games`，排除 `GameA\Saves` 会让整个 `GameA` 留在本地。其他游戏和源目录直属文件继续独立判断。
- CLI 可使用源目录内的绝对路径或相对路径。尚未创建的目录可以提前登记。选择源目录本身或指定 `.` 会跳过整个任务。已有云端归档仍可照常恢复。

```powershell
cloudy job add "D:\Games" quark --granularity directory --exclude "GameA\Saves" --exclude "Downloads"
cloudy job exclude d1 --add "GameB" --add "GameC"
cloudy job exclude d1
cloudy job exclude d1 --remove "GameB"
```

示例中的 `d1` 换成实际任务编号。任务列表显示排除数量，预览会说明排除路径。设置排除项后，需使用 0.5.3 或更新的后台调度器执行该任务。升级前已打开的窗口或在运行的旧调度器需重新启动。

## 递归恢复文件夹

在桌面右上角选择「恢复 ▾ → 递归恢复文件夹…」，然后选择仍在本地的父目录。Cloudy 会查找所有层级的文件标记和目录标记，把每一项恢复到标记所在的原位置。若整个目录已归档成一个同级标记，选择「从标记恢复…」并打开该标记即可。

```powershell
cloudy restore --recursive "$env:USERPROFILE\Documents\报销"
```

CLI 也接受 `restore -r 目录` 和 `restore 目录`。结果里的 `found` 是找到的标记数，`restored` 是已还原的标记数，一个目录标记可能包含多个文件。每个文件经过解密与 SHA-256 校验才会发布。若原位置已有内容、标记损坏或网盘下载失败，该项会列入错误，其余标记继续处理。已有内容和未完成项的标记都会保留，可修复问题后重跑。传输列表可中断整批，已完成项保留。遍历会跳过链接、其他挂载卷和 Cloudy 暂存目录，选择卷根目录时也会跳过卷保留项。

## 传输列表与中断

在「归档任务」选中一行，可以点「恢复…」选择单个标记或递归恢复该任务，也可以点「立即终止」停止这次运行。按钮会随所选任务的实际状态更新。暂停自动调度只影响今后的定时扫描。CLI 对应 `cloudy job restore 任务编号` 和 `cloudy job cancel 任务编号`。

分析线程会提前筛选候选项，队列满时等待。「最大同时上传数」可按任务设为 1–16，默认 3。每个目标独立计数。例如设为 2 后，夸克和百度可以各传 2 个，合计 4 个。按文件模式可并行处理多个文件，按目录模式可并行上传多个分块。大块会降低同时准备的块数，实际并发还取决于待传对象数。每个块均会完整回读校验，提交前还会复核本地内容。不同任务共用归档工作锁。

在「传输列表」选择正在运行的记录，点「强制中断」。GUI、CLI 和后台调度共享传输编号。列表显示当前路径、阶段以及已经完成的上传和下载字节数。归档时的远端回读也计入下载。一次扫描对应一条记录，文件或目录字段随进度更新。

```sh
cloudy transfer list
cloudy transfer cancel 12
```

中断会结束正在等待网络响应的传输子进程。未提交的源文件保留，恢复中的临时文件会清理，原标记可再次恢复。已经提交的归档各有独立的标记。若在释放已提交目录的期间中断，目录旁可能同时存在标记和本地暂存目录。从标记恢复能还原已验证的完整目录。网关已接收的未提交密文可能留在云端。中断只影响所选传输，定时任务仍按配置执行。

单文件归档的云端对象名含原文件名。0.8 起，新目录归档的云端对象名由一级目录名、归档编号和分卷序号组成，目录内部的文件名保存在加密索引中。过长的名称会截短，特殊字符会替换。0.8 可从旧版目录标记恢复。新目录标记需要 0.8 或更高版本恢复。升级仅影响后续归档。

Windows 普通文件的只读属性和不超过 8 KiB 的 NTFS 下载来源数据流（`Zone.Identifier`）随文件归档。带来源标记的文件需要在支持该数据流的 Windows 卷还原。其他命名流、EFS 加密和离线占位文件仍受保护，目录任务的记录会列出具体原因。WebDAV 上传遇到 429 或临时服务端错误时，先回读判断分块是否已经提交，再有限重试。操作记录会同时显示上传和回滚清理失败的原因。

## 开机自启、负载与颜色

GUI 顶部「设置」提供「开机自启后台调度」「CPU 或硬盘繁忙时延后自动扫描」和界面颜色。两个开关默认关闭。默认使用暖纸方格，也可选松林绿、海湾蓝、石墨夜色。已明确保存的主题继续生效。设置按状态目录保存，GUI 和 CLI 共用。

```sh
cloudy autostart on
cloudy autostart status
cloudy autostart off
cloudy busy on
cloudy busy status
cloudy busy off
cloudy theme ocean
```

- 自启从下次系统启动生效。后台进程打开原状态目录，执行到期任务并继续原有间隔。如果现在就要开始，选中对应任务点「开启自动调度」，或运行 `cloudy job schedule 任务编号 on`。关闭自启只取消将来的开机启动，停止本次后台调度用 `cloudy schedule stop`。任务依赖此前配置的本机 OpenList 时，调度器会按需拉起该网关。
- Windows 注册系统启动触发的任务。首次开启时，以管理员身份启动 GUI 或 CLI，输入当前 Windows 账户的登录密码。任务以该账户的普通权限运行，登录凭据交给系统任务计划程序。程序和任务目录应放在开机时可用的位置。移动程序或升级到新文件名后，使用新程序重新注册自启。[Windows 启动触发器](https://learn.microsoft.com/en-us/windows/win32/taskschd/boottrigger)
- Linux 优先安装到当前用户的 systemd 服务，并通过 `loginctl enable-linger` 让它在登录前运行。若系统要求授权，请按本机策略为当前账户启用 linger。关闭自启会移除本程序的服务，用户级 linger 供同账户的其他服务继续使用。非 systemd 系统使用当前用户的 `@reboot` crontab，需安装并启用支持该语法的 cron 守护进程。[systemd 用户管理](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html)
- 开启繁忙延后后，自动任务先采样 1 秒；扫描中每隔约 15 秒，在安全的遍历边界重新采样。CPU 或任一磁盘利用率达到 80%，或系统计数不可用，会将这次自动任务延后 5 分钟，并在「操作记录」中记录原因。已开始归档的文件或整个游戏目录会完成校验和提交。手动预览、立即归档及恢复仍可直接使用。
- `cloudy theme paper|forest|ocean|night` 切换颜色，`cloudy theme status` 查看当前颜色。要单独配置另一套任务，可在子命令前加 `--state 状态目录`。

## 扫描整个数据卷

Windows 在「归档任务 → 新建任务 → 源目录」可直接选择非系统盘根目录。以每个一级目录对应一个游戏的 D 盘为例，以下命令创建目录任务，随后用返回的编号预览。

```powershell
.\dist\cloudy-cli-0.9.0.exe job add D:/ quark --granularity directory --days 30
.\dist\cloudy-cli-0.9.0.exe job preview v1
```

Windows 根据实际 Windows 安装卷识别系统盘。Linux 可以选择独立数据卷的挂载点，例如 `/mnt/games`，系统根目录 `/` 继续受限。创建整盘任务时会记住卷标识，预览和执行都会核对；卷已卸载或挂载位置换盘时会停止扫描。扫描范围应与其他任务、状态目录、本地存储目标分开。

整盘任务跳过根目录的回收站、卷维护项和运行 Cloudy 的程序所在一级目录，并跳过子挂载点。按一级子目录归档时，盘根的普通文件也逐个判断冷却时间并独立归档。新版整盘任务只在新版调度器中执行；已在使用旧调度器或自启的用户请按「先试一次」与「开机自启」两节切换到新版程序。

## 恢复所需材料

请单独备份 **vault.key**，同时保留本地标记和目标配置。Windows 默认状态目录为 `%LOCALAPPDATA%\CloudyArchive`，Linux 默认为 `${XDG_STATE_HOME:-~/.local/state}/cloudy-archive`。可通过 `--state` 或 `CLOUDY_HOME` 指定目录。默认密钥文件依赖本机账户目录权限保护。

每份单文件归档或整目录归档使用独立随机的 AES-256-GCM 密钥。每块使用独立 nonce，认证数据绑定归档 ID 和分块序号。目录索引记录每个文件的原始时间、长度与 SHA-256。目录恢复清单的加密副本同时存放在本地标记和云端末块。恢复时逐块认证、逐文件核对散列，全部成功后才将暂存目录发布到原位置。

换电脑恢复时，可将 `vault.key` 放入一个新的状态目录，在其中创建同名目标并指向原网盘目录，再运行 `restore`。这条路径不依赖旧数据库。若复用原数据库，应一起迁移密钥；使用自带网关还需保留其数据目录或重新授权挂载。

## 验证与实现取舍

| 上游 | 查过的实现 | 本项目采用的做法 |
|---|---|---|
| git-annex | `Command.Drop` 在释放内容前检查远端副本，恢复路径依赖 annex 仓库和对象元数据。[源码](https://hackage-content.haskell.org/package/git-annex-10.20250102/src/Command/Drop.hs) | 普通目录使用独立标记，释放前执行远端完整回读。 |
| HuskHoard | Linux 守护进程通过 `fanotify` 拦截文件访问，按需回迁。[源码](https://github.com/HuskHoard/HuskHoard/blob/main/src/daemon.rs) | 两个平台都显式恢复，不依赖内核拦截器。 |
| OpenList | 夸克驱动处理分片上传与提交，百度驱动处理预创建、分片上传和最终创建。其 WebDAV 层另行检查读写权限。[夸克源码](https://github.com/OpenListTeam/OpenList/blob/v4.2.10/drivers/quark_uc/driver.go) · [百度源码](https://github.com/OpenListTeam/OpenList/blob/v4.2.10/drivers/baidu_netdisk/driver.go) · [WebDAV 权限](https://github.com/OpenListTeam/OpenList/blob/v4.2.10/server/webdav.go) | 直接运行原生 OpenList，复用两个驱动。归档端经 WebDAV 写入和回读密文。 |

`python -m unittest discover -s tests -v` 可复现测试。设置 `CLOUDY_OPENLIST_BIN` 为真实 OpenList 可执行文件后，集成测试会启动临时服务，检查两个驱动已注册，创建独立 WebDAV 用户，并在 **Local 驱动** 上完成两个配置的加密往返。这个测试覆盖真实网关传输；百度、夸克云端鉴权和账户配额需要用各自账号运行「测试读写」和一次小文件归档恢复验证。

## Demo 的数据边界

- 面向普通、不再被写入的文件和支持硬链接的本地文件系统，例如 NTFS、ext4。跳过符号链接、目录联接、硬链接文件、Windows 自定义命名数据流及部分特殊属性、Linux 用户扩展属性和 POSIX ACL。恢复普通文件内容、时间和基本权限。Windows 独立安全描述符、所有者等完整文件系统元数据未纳入归档格式。
- 上传或回读失败时保留原件。多次失败可能在网盘留下未引用的密文块。每个所选目标各保存一份完整副本，恢复后远端副本继续保留。
- 在发布标记后中断时，如果原件已经移动到同目录的 `.cloudy-hold-…`，文件模式会优先找回这份本地数据。目录模式会从网盘完整恢复整个子目录，同时保留中断时的本地暂存目录，便于找回其中的新改动。如果原件和标记都还在，恢复会拒绝覆盖原件。归档过程会检查源文件身份、大小、修改时间和内容。持续有其他程序写入的文件需要先关闭写入者或使用文件系统快照。
