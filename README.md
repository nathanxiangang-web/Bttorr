# Bttorr

磁力下载器

给 qBittorrent 提交一条磁力，Bttorr 会在下载停滞时寻找相同文件的其他种子，从多个 BT 节点群并行取片。每个分片均按原始种子的哈希校验，最终成品仍由 qBittorrent 管理。已有残缺文件和受支持的 HTTPS 镜像也可用于补片。

本地索引适用于任意文件类型。自动搜索公网候选支持 Arch Linux、Ubuntu、Internet Archive 上的相关发行版，并可选接入 BiglyBT 的按大小搜索。普通磁力仍需要 Peer、本地种子或已接入的目录提供元数据。所有来源都缺同一段数据时，任务会等待，无法保证完成或固定速度。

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
| `inbox/` | 放入已有的公开 .torrent。按 BTIH 恢复元数据，按文件长度查找其他种子。只读顶层，单个种子最大 4 MiB |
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
4. 对仍缺片的选中文件，自动查找其他种子并在独立的 libtorrent 会话中并行取片。详情见下节。
5. 对支持的单文件任务探测发行镜像与归档直链。HTTP 源必须支持正确的 Range 响应，且三个位置的抽样分片通过校验。首个合格来源可立即供数。转发时再次核对完整分片，失败则尝试其他已验证来源。
6. 任务完成、停用或撤销标签后，后台停止辅助会话并清理临时数据，按归属记录删除自己添加的 WebSeed。已经发出的网络请求可能要等到返回或超时。基础 BT 调度、暂停和续传仍由 qBittorrent 负责。

## 跨种搜索与并行取片

在 standard 模式下，把已有的公开种子放到 `inbox/`，或为其他已加入 qBittorrent 的公开任务加上 `boost` 标签。随后正常提交目标磁力即可。辅助种子无需手工加入下载列表。

- **搜索范围**　目录按文件精确字节数建立增量索引，最多 512 份种子、32 MiB 元数据、32,768 个文件。还会查看至多 32 条其他带标签的活跃任务。已完成或未选择的目标文件不参与缺片匹配。
- **候选证据**　分片边界可对齐时，比较双方落在文件内部的完整分片。任意已比对分片不匹配即排除。状态里的 full、partial、size 分别表示完整覆盖、部分覆盖、仅大小匹配。后两类先小范围试取，不能通过目标校验的字节不会发给原任务。
- **调度**　同时处理至多 2 个目标，每个目标最多 4 个候选种子。结合各源已持有和对端可用分片分配任务，根据文件在集合中的偏移换算分片。候选分片通过 libtorrent 校验后，重新切成目标分片并复核，再由只监听回环地址的临时 Peer 发给 qBittorrent。
- **公网查找**　standard 模式允许辅助会话走 DHT 和受限的公开 Tracker。不会直接导入候选的任意下载地址。网络查询会暴露相关哈希，辅助会话可能向其他 Peer 上传已取得的数据。local 模式的跨种 BT 传输仅用于回环联调，不能连接公网种子。
- **通用文件的可选索引**　如已配置本机 BiglyBT、xmwebui 和 aercm，可在启动时使用 `./dev.sh start --rcm`。仅在 standard 模式启用，查询至少 50 MiB 的文件，最多选取两个文件长度和四个候选哈希，再用 DHT 取元数据。仅开启此参数不会安装或更改 BiglyBT。服务已运行时启动命令不会重设参数。使用 `--local-only` 可关闭后台的公网搜索，不改变 qBittorrent 自身模式。

| 状态或计数 | 解释 |
| --- | --- |
| awaiting_metadata | 还缺元数据，可把匹配的 .torrent 放入 inbox |
| watching / probing | 正常观察中，或正在探测公网来源 |
| no_source | 当前没有合格来源，本地约 45 秒后重查，公网搜索间隔约 30 分钟 |
| supplemented | 已登记补充源，是否有效还要看已验证分片和剩余字节 |
| cross_downloading | 后台正在从其他种子补片。原任务恢复进度后顶层可能显示 watching |
| local_candidates / remote_candidates | 本地与外部索引发现的候选数量，候选可能没有在线 Peer |
| cross.sources | 以候选哈希为键，分别记录收到的字节、按原任务校验通过的分片与有效字节、拒绝次数 |
| cross.parallel_seconds | 至少两个不同来源都有新增数据的一秒时间窗数量 |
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

在 local 模式和空测试实例上依次运行。前五个联调使用生成的数据，最后一个实际访问公网并取少量发行版数据。测试任务和临时文件会在正常退出时清理。

```bash
.venv/bin/python -BW error -m unittest discover
.venv/bin/python -Bu e2e.py
.venv/bin/python -Bu e2e_donors.py
.venv/bin/python -Bu e2e_metadata.py
.venv/bin/python -Bu e2e_parallel.py
.venv/bin/python -Bu e2e_parallel.py --packed
.venv/bin/python -Bu e2e_public.py
```

## 目前的限制

- 支持带 BTIH 的 v1 或混合种子。纯 v2 和私有任务不参与。跨种 BT 支持分片最大 16 MiB，目标分片跨越多个文件时留给原任务或已有本地文件补齐。候选可以是多文件种子。目录中的残缺文件要保留原始偏移。
- 辅助分片临时写到 `runtime/`，可能同时保存来源分片和重组的目标分片。预留足够空间。空闲 120 秒或剩余空间低于 256 MiB 时终止本轮辅助取片。
- 公网镜像转发限单文件、分片最大 4 MiB。每任务按需取片并小量缓存，当前不保证多镜像带宽叠加。大文件的本地分片扫描仍会占用磁盘和后台轮询时间。
- `find.py --folder` 可独立枚举其他种子里的等长文件。`--rcm` 需要自行配置本地 BiglyBT 及关联内容插件，查询会透露文件长度。该扩展默认未启用。示例公开归档索引只供手动复核，后台使用实时目录。
- 测试只证明特定条件下能补回数据。要判断相对原生 qBittorrent 的完成率增益，仍需对同一批真实冷门任务做隔离、同条件、等时长的对照。详见 [实测记录](VERIFY.md)。
