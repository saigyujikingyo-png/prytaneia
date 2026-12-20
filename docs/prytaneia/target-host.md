# Hestia 主机验收与故障恢复

本文记录首次主机演练。后续接入真实权重的工作见[双卡切分结果](tp2-results.md)及[复核说明](tp2-run.md)。

**这版可以在一台 Linux 主机上演练十人协作。** 当两个模型连接都不回应、一个员工还在交大文件时，其他人可以核对交期、发布版本、查看待办和接手缺料问题。撤回其中一份文件的读取授权后，等候中的第三项任务收到答复。

验证使用合成资料。应用只监听本机回环，模型协议测试接入受控的 HTTP 流。双卡测试单独使用 CUDA 驱动。尚未接入候选权重、员工终端、工作网、真实 ERP 或外部消息。本轮没有训练、生产部署或数据库版本变更。

[逐笔样本与测量结果](host-samples.json) · [模型候选与接口](model-selection.md) · [身份、启动和恢复](../alpha/operations.md) · [接手与复查](followup.md)

## 遇到模型服务卡住时

服务可能始终不发响应头，也可能先给一小段文字再停下。如果只在下一行到达后检查撤权，两个任务就能长期占满默认的两个处理位置。另一个失败样本每隔 20 ms 滴入一个字节，持续越过了原来的整次请求时限。

[流读者](../../inference.py)在连接前后检查任务，读期间由一个短寿命线程看守已连接的套接字。它保留同一个套接字的副本，适用于服务在响应头结束时交出连接所有权的情形。收到撤销信号、确认当前文档失效、无法复核或达到总时限后，读者中断这一个连接，退出时回收线程和描述符。独立测量也沿用总时限。

- 对已有任务，复查间隔上限参数为 100 ms。系统调度和等待事务锁都可能额外耗时。等待连接建立或套接字可写时也会检查资格与剩余时间。
- 撤权事务提交后才发信号。事务回滚不会杀掉原本有效的任务。最终入账依旧由中央在事务内复核任务版本和证据。断开客户端连接不能证明模型服务已经释放显存，也无法收回对方已读的字节。
- 模型可能给出 JSON 能解析的孤立代理码位。先在流中核 UTF-8，再由[中央](../../central.py)核最终文本。非法文本不进收件箱，办公任务按失败路径转待复核。其他适配器的异常文字也应能安全记账。
- 协调任务与确定性字段确认沿用原账和权限。处理线程没有获得代办审批、代替员工发信或扩大收件范围的权力。

### 撤权到底能挡住什么

上一版在连接建立后检查授权。刻意在检查之后、`request` 进入实际写入之前暂停，等撤权事务提交再放行，模拟服务读到了整份提示，员工收件箱没有收到结果。这个问题即使在合成入口也必须处理。

本次将每次实际发送与授权提交放在同一把锁下。等待套接字可写、连接建立、读取回复和模型计算期间都不占用这把锁。写入前复核权限、任务版本和期限，单次只允许一次非阻塞写。出现短写会对余下部分重新检查。该顺序适用于中央持有提交锁的任务，独立调用方提供的普通回调只支持轮询。

- 同一事务切点复测，收到提示 0 份，发布 0 次。另一个测试让内核先接收 17 字节正文，再模拟发送缓冲区满。撤权可在等待期间提交，对端只收到已经写出的前 17 字节。已经交给内核的部分无法追回。
- 本地地址只使用 `127.0.0.1` 和 `::1`。`localhost` 先试 IPv4，在发送请求前遇到不支持地址、地址不可用或拒绝连接时可再试 IPv6。保留原 HTTP Host。连接后不换端点或重发正文。
- 从相同版本的独立导出做 32 批合成连接测试，每批 10 项。192 项分两轮撤销，96 项正常返回，32 项因非法字符被拒。每批第一次撤销后，剩下三条挂起连接均可单独保留。退出时进程的打开描述符与线程数回到测试前的值。这个检查使用本机 TCP 与合成信号，事务顺序另由前两项真实合成库用例验证。
- 遇到归属路径为 `/` 的受限 cgroup，若可见根目录有自己的内存计数，也按它的剩余额度计算。完整 Linux 根目录没有这些计数时仍可报告物理可用内存。计数只出现一部分时，组内余量保留未知。

[首次实测记录](https://github.com/saigyujikingyo-png/prytaneia/blob/ca20363f8caa7bc2dd70e19a0baf06f015439c2a/docs/prytaneia/host-samples.json)保留。下面是修订后的主机复测。GPU 复制单列，复用第一次逐笔回件。

## 目标机实测

同一版 Python 源码在开发机和目标机各通过 631 项测试。目标机采用 Ryzen 9 9950X、Ubuntu 24.04.5 x86-64、Python 3.12.3、SQLite 3.45.1。以下是不同演练的结果，各用各自时钟。换机复测应核对行为、分母和计时边界，耗时会变化。

| 演练 | 观察到的结果 | 测量范围 |
| --- | --- | --- |
| 10 个工位查工作安排 | 单次请求 p95 9.473 ms，整批 p95 10.346 ms | 20 批共 200 读，5 个接手阶段，模型关闭 |
| 同一记录连续更新 | 100 次备注变化后，简报读取 p95 14.453 ms。第 101 次改包装后为 13.743 ms | 每个测点 5 批，每批 10 人。前 100 次没有错误升级成包装复核，最后 4 个受影响的读者收到复核 |
| 并行取同一文件 | 10 × 250 MiB 全部核对，含客户端工作共 1.820 s | 回环 HTTP，单个已存对象。另两次超限上传在读正文前拒绝 |
| 下载中发现交期冲突 | 确认并读完双方收件箱用时 72.011 ms | 冲突 3 天。未参与者收件箱为空，修正后双方旧通知均撤下 |
| 双流阻塞与上传并存 | 发起撤权到对端观察到断开 54.087 ms，到观察到第三项答复 76.053 ms | 同一笔合成演练，只有一次观察。第二个阻塞连接继续有效直到主动取消。文件完整回读，未授权读取返回 404 |
| 退出、重开、实查 SQLite | 4 次处理分别为失效、关闭、排队后发布、确定性确认发布 | 没有重新发起旧请求，前两项账内无邮件。7 个无关工位的视图保持不变 |
| 升级与恢复 | v4 至 v10 各自升级到 v11，7 条路径通过 | 各自旧写者建库、故障回滚、重开、旧写入者拒绝。另验陈旧备份受阻和恢复后撤权有效 |

双流阻塞与上传并存演练在一次临时的 3 GiB 高水位和 4 GiB 硬上限中运行，确认在该限制下完成。该结果没有测量达到内存压力时系统的行为。单独的受限进程读到两项相符的 cgroup 数值。私有文件上传中途故意暂停，暂停区间只用于验证其余工作仍可继续。

## 两张卡究竟能传什么

两张 RTX PRO 4000 Blackwell 均返回可访问对方。每侧单独开启 CUDA 同伴访问。测试将同一尺寸的独立合成内容从一张卡送到另一张，比较 `cuMemcpyPeer` 与显式走一块锁页主存的两程复制。后者为串行对照。复制后两端的链路快照均为 32 GT/s ×8。

| 单向载荷 | 0→1 同伴调用 | 1→0 同伴调用 | 0→1 主存中转 | 1→0 主存中转 |
| --- | ---: | ---: | ---: | ---: |
| 128 KiB | 10.024 µs | 9.978 µs | 18.860 µs | 18.775 µs |
| 8 MiB | 309.102 µs | 308.967 µs | 604.629 µs | 604.719 µs |
| 32 MiB | 1207.966 µs | 1208.772 µs | 2346.857 µs | 2349.532 µs |

表内均为中位数。每尺寸、方向、路径各预热一次、计时 20 次，共 252 次。每次源内容随方向、样本和路径改变。主机单调钟计入复制调用、切换上下文和完成同步，排除源数据生成、源上传和最终核读。每次先清空主机核读缓冲区，再把整个目标显存读回逐字节比较。包括预热在内，252 次全部相等。两条 API 路径的驱动内部传输方式仍为 `UNKNOWN`。本测试没有运行集合通信、张量并行、跨人 KV 共享或模型推理。

`qa_host.py` 分开报告静态预算与瞬时数据。主存从 [Linux meminfo](https://docs.kernel.org/filesystems/proc.html) 读取，逐级检查进程可见的 [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) 限制。`memory.high` 作为保守的规划参考，`memory.max` 另列。不可见的限制保持未知。显存与链路来自 [NVIDIA SMI](https://docs.nvidia.com/deploy/nvidia-smi/index.html) 和本机 PCI 设备记录。板卡支持的最大值和瞬时协商值分列。驱动调用参见 [CUDA 同伴访问](https://docs.nvidia.com/cuda/cuda-driver-api/group__CUDA__PEER__ACCESS.html)与[设备内存复制](https://docs.nvidia.com/cuda/cuda-driver-api/group__CUDA__MEM.html)。

## 离线复验

在新解包的源码根下运行。只用合成数据。每次选取新的私有目录，预留文件测试空间。无需接入企业账号。不要向公网开放测试服务或模型端口。

```sh
umask 077
R=$(mktemp -d)
mkdir "$R/tmp"
export TMP="$R/tmp" TEMP="$R/tmp" TMPDIR="$R/tmp"
python3 -SB -W error::ResourceWarning -m unittest discover -v
python3 -SB qa_host.py --out "$R/inventory.json"
python3 -SB qa_host_load.py --out "$R/overlap.json" --size-mib 4
python3 -SB qa_host_load.py --out "$R/large-overlap.json" --size-mib 250
python3 -SB bench_followup.py --out "$R/http.json"
python3 -SB qa_record_load.py --out "$R/records.json"
python3 -SB qa_large_files.py --out "$R/files.json"
python3 -SB qa_recovery.py --out "$R/restore.json"
```

若要重现临时限制，在提供用户级资源控制的 Linux 主机上将 `systemd-run --user --quiet --scope -p MemoryHigh=3G -p MemoryMax=4G` 放在单条 `qa_host.py` 或 `qa_host_load.py` 命令之前。限制在该命令的临时作用域内。

只在有权使用且空闲的双卡主机上显式启用以下两项。首条查询设备，第二条会创建进程自己的 CUDA 上下文引用，分配每卡 32 MiB 测试区和 32 MiB 锁页主存，驱动还有自身开销。检测到已有计算客户、未知负载、任一卡利用率达到 10% 或空闲显存不足 2 GiB 时停止。这个检查只看当时的状态，不能预留设备。程序不重置 GPU。缺少双向能力时跳过同伴路径，已开始但失败的测量标记未知。

```sh
python3 -SB qa_host.py --gpu --out "$R/boards.json"
python3 -SB qa_gpu_pair.py --exercise-idle-pair --out "$R/transfers.json"
```

下面的核算只读已附样本，按最近秩取 p95。`python_sources_sha256` 由本次源码树中所有跟踪的 Python 文件逐件取 SHA-256 后，将相对路径到摘要的映射按键排序、紧凑 JSON 编码，再取 SHA-256。请在本版的干净解包目录内核对，避免把虚拟环境或未跟踪的脚本计入。后续改动不会改变这份历史样本。

```sh
python3 -ISB - <<'PY'
from pathlib import Path
from statistics import median
from hashlib import sha256
import json
s = json.loads(Path("docs/prytaneia/host-samples.json").read_text())
sources = {p.as_posix(): sha256(p.read_bytes()).hexdigest()
           for p in Path(".").rglob("*.py") if p.is_file()}
assert len(sources) == s["source_count"]
data = json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()
assert sha256(data).hexdigest() == s["python_sources_sha256"]
rows = s["local_workday"]["samples"]
p95 = lambda a: sorted(a)[(95 * len(a) - 1) // 100]
reads = [t for r in rows for t in r["ns"].values()]
assert len(reads) == 200 and p95(reads) == 9472776
assert len(rows) == 20 and p95([r["round_ns"] for r in rows]) == 10346078
c = s["coexistence"]
assert c["attempts"] == dict(revoked="obsolete", cancelled="closed",
                             queued="published", confirmation="published")
t = c["observer_clock_ns"]
assert t["headers_eof"] - t["revoke_start"] == 54086731
assert t["answer_seen"] - t["revoke_start"] == 76053325
assert s["tests"] == 631
checks = s["transport_checks"]
assert checks["revocation"]["post_revoke"] == {"peer_reads": 0, "published": 0}
stress = checks["synthetic_socket_stress"]
assert stress["source_python_sha256"] == s["python_sources_sha256"]
assert len(stress["batches"]) == 32 and stress["requests"] == 320
assert (stress["interrupted"], stress["complete"], stress["invalid"]) == (192, 96, 32)
assert stress["sibling_intact"] == 96 and stress["after"] == stress["before"]
transfers = s["dual_gpu"]["samples"]
assert len(transfers) == 12 and sum(1 + len(r["ns"]) for r in transfers) == 252
for r in transfers:
    print(r["src"], r["bytes"], r["path"], median(r["ns"]) / 1000, "us")
PY
```
