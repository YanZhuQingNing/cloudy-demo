# Cloudy 冷文件归档

Cloudy 帮你把 Windows 或 Linux 上很久没用的文件移到网盘，腾出本地空间。它在本机加密，把完整副本写入你选的每个网盘，逐块读回校验，再把原件替换为同位置的 `.cloudy` 恢复标记。需要文件时，在桌面程序或命令行选中标记即可还原。

例如，把 `Games` 设为扫描源，选「按一级子目录」。只要 `Games/GameA` 中有一个存档最近被读取或修改，整个游戏就留在本地。另一个满足冷却条件的 `Games/GameB` 可以整体归档，原位置留下 `GameB.cloudy`。游戏中的小文件合并分块，恢复时会重建目录结构。

**支持的存储**包括通过 OpenList 接入的百度网盘、夸克网盘，以及已有的 WebDAV 目录和本地文件夹。GUI、CLI 和后台调度共用任务配置，默认每 7 天扫描一次，归档访问和修改时间都已超过 30 天的文件。新任务的自动调度默认暂停。

## 安装与本地演示

在发布页按系统选择文件。下面的命令都在下载目录中运行。[下载 Cloudy 0.9.0](https://github.com/YanZhuQingNing/cloudy-demo/releases/tag/v0.9.0)

| 平台 | 下载文件 | 启动方式 |
| --- | --- | --- |
| Windows x64 桌面 | `Cloudy-0.9.0.exe` | 双击即可打开 GUI |
| Windows x64 命令行 | `cloudy-cli-0.9.0.exe` | 在 PowerShell 中运行 |
| Linux | `cloudy_archive_demo-0.9.0-py3-none-any.whl` | 需要 Python 3.11 或以上，GUI 还需要系统 Tk |

第一次使用可以先跑本地演示。指定一个空目录或尚不存在的目录，程序会在里面创建测试文件和本地存储目标，完成一次归档和恢复。看到 `"verified": true` 表示恢复内容与原件一致。这个演示无需网盘账号。

**Windows PowerShell**

```powershell
.\cloudy-cli-0.9.0.exe demo .\cloudy-example
```

**Linux 终端**

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install ./cloudy_archive_demo-0.9.0-py3-none-any.whl
cloudy demo ./cloudy-example
cloudy-gui
```

## 用 GUI 归档到网盘

1. **连接目标。** 打开「存储目标 → 打开网关」，首次启动按页面提示设置 OpenList 管理员。回到 Cloudy 点「连接网盘」。如果已经在 OpenList 挂载好了网盘，点「已有目标」，填写挂载目录的 WebDAV 地址和有读写权限的 OpenList 账号，再点「测试读写」。[获取百度网盘刷新令牌](#获取百度网盘刷新令牌) · [百度与夸克接入说明](docs/usage.md#接入百度和夸克)
2. **预览候选项。** 在「归档任务 → 新建任务」里选源目录和一个或多个目标。散文件选「按文件」，每个游戏单独一个文件夹时选「按一级子目录」。可以一次添加多个跳过目录。保存后选中任务，点「预览」检查哪些内容符合条件。
3. **归档。** 确认预览结果后点「立即归档」。在「传输列表」查看进度，或在任务页点「立即终止」。要持续扫描，再为这个任务开启自动调度。
4. **恢复。** 选中任务，点「恢复… → 选择标记…」还原单个文件或整目录，也可以选「恢复整个任务」递归还原。原路径有同名内容时，Cloudy 会保留现有内容并提示冲突。

### 获取百度网盘刷新令牌

1. 打开 OpenList 官方令牌工具，在「网盘服务」中选择百度网盘的「验证登录」，勾选「使用 OpenList 提供的参数」，点击「获取 Token」。[打开令牌工具](https://api.oplist.org/)
2. 在跳转后的百度页面登录目标网盘账号，确认应用请求的权限后授权。回到令牌工具，复制 **「刷新令牌（Refresh Token）」** 一栏的完整值。
3. 在 Cloudy 的「存储目标 → 连接网盘」中选择「百度网盘」，把令牌粘贴到 **「网盘授权」** 并保存。如果选择在 OpenList 管理页手动添加挂载，则粘贴到百度网盘驱动的 **「刷新令牌」**，开启「使用在线 API」，客户端 ID 和客户端密钥留空。挂载成功后在 Cloudy 通过「已有目标」接入。

使用这套配置时，本机 OpenList 会将刷新令牌发给该站点，由它向百度换取访问令牌。分享截图或报错前，请遮盖令牌和含令牌的完整网址。若令牌已公开，请先在百度账号中撤销对应应用授权，再重新授权。[在线续签原理](https://doc.oplist.org/ecosystem/official_APIpage) · [百度驱动文档](https://doc.oplist.org/guide/drivers/baidu)

## 用 CLI 管理同一个任务

以下示例假设已经配置名为 `quark` 和 `baidu` 的目标，游戏库位于 `/mnt/games`。把 `d1` 换成创建命令返回的任务编号。Windows 可将 `cloudy` 换成 `.\cloudy-cli-0.9.0.exe`，并使用自己的扫描路径。

```sh
cloudy job add "/mnt/games" quark baidu --granularity directory --exclude "Saves"
cloudy job preview d1
cloudy job run d1
cloudy job restore d1
```

在 GUI 的「备份设置」或用命令可调整已有任务。例如 `cloudy job backup d1 --chunk-mib 128 --max-uploads 2` 表示使用 128 MiB 分块，**每个网盘**最多同时上传 2 个对象。设置从下一轮扫描生效。

## 恢复时需要保留什么

请保留本地 `.cloudy` 标记，另行备份状态目录中的 **`vault.key`**，并保留访问原存储目标的方式。Windows 状态目录默认为 `%LOCALAPPDATA%\CloudyArchive`，Linux 默认为 `${XDG_STATE_HOME:-~/.local/state}/cloudy-archive`。单文件或一级目录的名称会出现在云端对象名中，文件内容和目录内部清单使用加密存储。[换电脑恢复与密钥说明](docs/usage.md#恢复所需材料)

访问时间取决于文件系统是否记录读取操作。受支持的卷、跳过规则、后台自启、分块范围和中断后的处理见[完整使用手册](docs/usage.md)。
