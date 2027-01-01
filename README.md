# Bttorr

磁力下载器

这个项目给独立的 qBittorrent 增加自动补源。它能让两个进度互补的任务共享已验证的文件内容，也能在没有公网 BT 节点的环境下，从已接入的发行目录和 HTTPS 镜像恢复部分裸磁力任务。

当前自动匹配的在线目录限 Arch Linux 和 Ubuntu，另查 Internet Archive 里的同名发行版条目。普通磁力仍需要 Peer、本地种子或已接入的目录提供元数据。所有来源都缺同一段数据时，任务会等待，无法保证完成或固定速度。

## 使用

在运行服务的 Linux 主机上进入项目目录。新环境请先按下文部署。数据保存在该主机的项目目录。

```bash
cd Bttorr
./dev.sh status
./dev.sh add -
```

最后一步粘贴一行完整磁力链接并回车。也可以用 `./dev.sh add /绝对路径/文件.torrent`。提交命令会加上 `boost` 标签，拒绝覆盖已存在的任务。只提交有权下载和分享的内容。

| 入口 | 用途 |
| --- | --- |
| `runtime/downloads/` | qBittorrent 默认下载目录。其他有 boost 标签的公开任务可提供已选文件的内容 |
| `inbox/` | 将已有的 .torrent 放在这里，供裸磁力按完整 BTIH 匹配。只读取顶层，文件最大 4 MiB |
| `library/` | 可选的只读素材目录。放入完整文件或按原始长度和偏移保留的残缺文件，可改名 |
| `runtime/status.json` | 后台最近一次状态。命令行用 `./dev.sh status` 同时查看客户端连接和任务总数 |
| `runtime/access.json` | 本机随机登录密码和内部访问密钥。不得提交或分发 |

默认 `peer_mode=local`。BT 只在回环接口运行，后台仍会通过 HTTPS 访问公开软件目录和镜像。测试普通公网磁力前，可在这个实例的任务列表为空时运行 `./dev.sh mode standard`，再运行 `./dev.sh status` 核对。此操作允许 qBittorrent 在普通接口上连接和监听 Peer，开启 DHT 和 PEX，完成后可能继续做种。只改变本项目实例的 BT 偏好。空队列时可用 `./dev.sh mode local` 恢复。切换到 standard 的写入逻辑仅做了模拟测试。

需要图形界面时，在本机另一个 PowerShell 窗口运行以下命令并保持窗口打开。

```powershell
ssh -N -L 18932:127.0.0.1:18932 user@host
```

访问 [qBittorrent WebUI](http://127.0.0.1:18932/)。账号为 admin。仅在自己终端的项目目录下运行 `.venv/bin/python -c 'import json; print(json.load(open("runtime/access.json"))["password"])'` 查看密码。通过 WebUI 新建的任务需要手动添加 `boost` 标签才能启用补源。去掉标签会撤销后台添加的来源，原有 WebSeed 保留。

## 下载卡住时发生什么

1. 后台每 2 秒检查标签。元数据等待 8 秒后，优先查 inbox，再查两个公开发行目录。通过 BTIH 校验后启动本机临时 Peer，只提供 info 字典，不导入外层 Tracker。暂停、完成、取消标签或移除任务时释放临时来源。
2. 已有元数据但剩余字节数连续 8 秒不变时，导出目标种子，读取选中文件和分片状态。客户端在零进度时可能返回空分片表，后台只在所有文件进度均为零时按全缺片处理。
3. 按精确文件大小筛选 library 和其他带标签任务的文件，然后按原目标分片边界读数据并校验。允许名称、种子哈希和分片大小不同。后台不会直接改写目标文件。qBittorrent 通过回环 WebSeed 读取并自行复核。
4. 如果单文件任务仍有缺片，查支持的公开目录。发行镜像探测与归档候选搜索并行。HTTP 源必须支持正确的 Range 响应，且三个位置的抽样分片通过校验。首个合格来源可立即供数。转发时再次完整核对每片，失败则尝试其他已验证来源。不会自动添加仅有长度相同的其他磁力。
5. 任务完成或停用后，后台按归属记录删除自己加的 WebSeed，读回确认。已经发出的网络请求可能要等到返回或超时。基础 BT 调度、暂停和续传仍由 qBittorrent 负责。

| 状态或计数 | 解释 |
| --- | --- |
| awaiting_metadata | 还缺元数据，可把匹配的 .torrent 放入 inbox |
| watching / probing | 正常观察中，或正在探测公网来源 |
| no_source | 当前没有合格来源，本地约 45 秒后重查，公网搜索间隔约 30 分钟 |
| supplemented | 已登记补充源，是否有效还要看已验证分片和剩余字节 |
| covered / missing | 上次扫描本地可提供的分片数和扫描时的缺片数。完成时 missing 归零 |
| served_bytes | 回环服务送出的字节数，包含重复请求和预读，不能当成磁盘已完成字节 |
| complete / inactive / private | 已完成、暂不处理或私有任务 |

## 部署与验证

目标环境为 Linux x86-64、Python 3.12、venv 和 systemd。新机器先检查端口 18932、18933、18934 及服务名没有冲突。启动脚本通过 sudo -n systemd-run 创建以当前用户运行的临时服务。查看并接受 qBittorrent 的使用提示后再启动，脚本会传入确认参数。

```bash
chmod 700 dev.sh
./dev.sh setup
./dev.sh start
./dev.sh status
./dev.sh stop
```

setup 使用项目虚拟环境，按 prepare.py 中的固定版本下载 [userdocs 的 qBittorrent 静态构建](https://github.com/userdocs/qbittorrent-nox-static/releases/tag/release-5.3.2_v2.1.3)，并核对 SHA-256。两个服务名分别为 magnet-boost-qbt 和 magnet-boost-worker。没有设置开机自启，主机重启后需执行 `./dev.sh start`。启动后可用 `journalctl -u magnet-boost-worker -n 30 --no-pager` 查看状态变化。

在 local 模式和空测试实例上依次运行。前三个联调使用生成的数据，最后一个实际访问公网并取少量发行版数据。测试任务和临时文件会在正常退出时清理。

```bash
.venv/bin/python -BW error -m unittest discover
.venv/bin/python -Bu e2e.py
.venv/bin/python -Bu e2e_donors.py
.venv/bin/python -Bu e2e_metadata.py
.venv/bin/python -Bu e2e_public.py
```

## 目前的限制

- 支持带 BTIH 的 v1 或混合种子。纯 v2、私有任务和跨种任意分片写入不在这版支持范围。不要把私有资源放入共享素材目录。目录中的源文件要保留原始偏移，截短片段不会自动拼接。
- 公网镜像转发限单文件、分片最大 4 MiB。每任务按需取片并小量缓存，当前不保证多镜像带宽叠加。大文件的本地分片扫描仍会占用磁盘和后台轮询时间。
- `find.py --folder` 可独立枚举其他种子里的等长文件。`--rcm` 需要自行配置本地 BiglyBT 及关联内容插件，查询会透露文件长度。该扩展默认未启用。示例公开归档索引只供手动复核，后台使用实时目录。
- 测试只证明特定条件下能补回数据。要判断相对原生 qBittorrent 的完成率增益，仍需对同一批真实冷门任务做隔离、同条件、等时长的对照。详见 [实测记录](VERIFY.md)。
