# FAT16 双路 PCM 录音取回服务

录音机断电后，卡上两张 FAT16 分配表可能各坏一路。本服务以**只读**方式打开
分区镜像，从根目录 8.3 文件项出发，在两张 FAT 上交叉寻找与文件长度吻合的
完整簇链（两路允许跨表配对、但不得共用簇），两路 SHA-256 全部核准后才输出
16 位小端立体声 WAV。镜像头无效或找不到合格配对时返回 422 并说明原因。

## 目录结构

```
app/                 FastAPI 服务（纯标准库 + fastapi/uvicorn/pydantic）
  reader.py          只读 pread 封装，统计镜像实读字节
  fat16.py           FAT16 引导扇区校验、根目录枚举、簇链遍历
  audio.py           流式 SHA-256、立体声交织、WAV 头
  volumes.py         多暂存卷注册、在线切换、写中作业跨卷迁移与清理
  main.py            路由、配对逻辑、两档取回、作业计数器、换卷接口
  config.py          环境变量配置（含 SPILL_VOLUMES 多卷清单）
scripts/make_sample.py  造样脚本（纯标准库）
scripts/demo_retrieve.py
tests/selftest.py          端到端自测（取回/拒收/预算/计数器/内存，53 项）
tests/switch_selftest.py   双卷在线换卷场景自测（64 MiB 旧卷/半份换卷/双单校验，57 项）
data/                分区镜像目录，compose 以 :ro 只读挂载
spill/               低读量档临时区（本地单卷运行用；compose 用两个命名卷）
Dockerfile, docker-compose.yml, docker-compose.switch-scenario.yml, requirements.txt
```

## 快速开始（Docker Compose）

```bash
# 1. 造样盘（约 96.1 MiB 镜像，两路各 48 MiB PCM）
python3 -I scripts/make_sample.py --out data/recorder.img

# 2. 启动（compose 已挂载 old/new 两个暂存卷）
docker compose up --build -d

# 3. 浏览器打开 Swagger UI 演示
#    http://localhost:8000/docs
#    在 POST /retrieve 上 Try it out，body 示例见 data/recorder.json
#    换卷接口见 POST /spill/switch 与 GET /spill/volumes（见下文专节）
```

请求体（字段即任务要求：镜像文件名、左右 8.3 名、原始 SHA-256、采样率）：

```json
{
  "image": "recorder.img",
  "left_name": "LEFTCHNL.WAV",
  "right_name": "RGHTCHNL.WAV",
  "left_sha256": "<data/recorder.json 中 left.sha256>",
  "right_sha256": "<data/recorder.json 中 right.sha256>",
  "sample_rate": 48000,
  "mode": "low-io"
}
```

`mode`：
* `low-io`（低读量档）：镜像**单遍**顺序读，边核哈希边交织，先写 WAV 临时
  文件再回传，回传后立即删除。预算：镜像实读 ≤ 98 MiB、正文实写 ≤ 98 MiB。
* `zero-tmp`（零落盘档）：第一遍按链读核哈希，核准后第二遍读并**流式直发**，
  WAV 正文绝不写盘。预算：镜像实读 ≤ 194 MiB、正文写盘 = 0。

## 计数器与内存

* `GET /counters/{job_id}`：随时查询，含下载阶段实时值
  `image_bytes_read_live`、写盘 `body_bytes_written`、网络发送
  `body_bytes_served`、预算合规标志 `budgets_ok`。
* `GET /jobs`：最近 100 个作业。
* `GET /debug/memory`：进程峰值 RSS（`getrusage`）。

## 暂存卷在线切换（双卷，低读量档盘满救援）

低读量档要把整份约 96 MiB 的 WAV 暂存到暂存卷；旧卷剩余空间不足时，
写盘会在约 64 MiB 处 `ENOSPC` 中断取回，旧版本只能重启服务换卷。现在
服务启动时注册**两个（或多个）已挂载暂存卷**，值班员可不重启在线切换：

| 接口 | 说明 |
|---|---|
| `GET /spill/volumes`（别名 `GET /spill`、`GET /spill/status`、`GET /volumes`） | 当前活跃卷、每卷路径/容量/剩余/`staged_bytes` 暂存字节与文件数、可写探测、以及该卷上的在用作业（job_id、状态、写阶段、已逻辑写入字节） |
| `POST /spill/switch` | 切换活跃卷。请求体 `{"volume": "new"}`（也接受 `target`/`target_volume`/`volume_id`/`id`/`to` 字段，或查询参数 `?volume=new`，或路径 `POST /spill/switch/new`；别名 `POST /volumes/switch`）。返回完整卷状态外加 `changed`/`previous_volume_id`/`migrated_job_ids`/`migrations`/`extra_staging_bytes` |
| `POST /spill/cleanup` | 清理无在用作业引用的 `wav_*.wav.tmp` 残留；体可带 `{"volume":"old"}`，缺省清理所有卷。`POST /spill/volumes/{id}/cleanup` 等价 |

卷清单由环境变量配置（见 `app/config.py`）：

```bash
# 推荐：逗号分隔的 id:/挂载点 清单，第一个是启动当前卷；:ro 可声明只读
SPILL_VOLUMES="old:/spill-old,new:/spill-new" \
SPILL_ACTIVE_VOLUME=old
# 也兼容 SPILL_VOLUME_A=/a + SPILL_VOLUME_B=/b，或旧的 SPILL_DIR + SPILL_DIR_2
```

切换语义（与任务约束逐条对应）：

1. **查询可见**：`GET /spill/volumes` 给出当前用卷、各卷暂存字节数和
   在用作业；值班员看到退下卷 `in_use_jobs == 0` 且暂存文件清完后，
   即可卸/换旧卷。
2. **新作业只去当前卷**：`create_stage` 与 `switch` 由同一把控制锁串行化，
   切换确认后不会再有新 WAV 写到退下卷。
3. **写中作业自动迁移**：切换瞬间仍在 `writing` 的 low-io 作业，其
   `StagedWav` 会把已写前缀（约半份 WAV ≈ 48 MiB）复制到目标卷、校验
   字节数后把写句柄换到新文件追加；写入循环无感知，WAV 字节流不丢不重，
   作业最终仍按原 `POST /retrieve` 格式返回完整 WAV。迁移产生的额外
   暂存写入由 `extra_staging_bytes`/`migrations[].bytes_copied` 记账
   （任务允许换卷额外写暂存卷；镜像实读预算不受影响，每单仍 ≤ 98 MiB）。
   旧卷上的半成品前缀迁移后立即删除。
4. **已开始的下载收完**：已写完、正由 FileResponse 发送的文件不迁移，
   留在原卷继续被读取，发送完成后由后台任务删除。因此切换后旧卷
   （`state: "retired"`）只承担“在途下载读取 + 残留清理”。
5. **目标只读则拒绝**：切换前对目标卷做真实建/写/删探针（能发现
   权限不足与只读挂载，`os.access` 发现不了 `EROFS`）；不可写时返回
   `409 target_volume_not_writable`（未知卷 `404`、缺目标 `422`），
   活跃卷与所有在途作业原样不动。切换到当前卷是幂等 no-op。
6. **可切回**：再次 `POST /spill/switch {"volume":"old"}` 即切回；
   切换往返不影响任何已完成作业的记账与校验。

### 64 MiB 旧卷半份换卷演练

`docker-compose.yml` 默认挂载两个普通命名卷 `spill-old`/`spill-new`
（容器内 `/spill-old`、`/spill-new`，镜像已建好并 chown 给非 root
`appuser`）。叠加可选覆盖文件即可把旧卷做成 64 MiB tmpfs 并增加一个
只读卷：

```bash
python3 -I scripts/make_sample.py --out data/recorder.img   # 样盘已在仓库 data/ 时可跳过
docker compose -f docker-compose.yml -f docker-compose.switch-scenario.yml up --build -d
BASE=http://localhost:8000 RO_VOLUME=ro SWITCH_AT_MIB=48 \
  python3 -I tests/switch_selftest.py
```

`tests/switch_selftest.py` 复现任务场景并全部断言：第一单在旧卷写到
`48.0 MiB`（约半份 WAV）时切换；第一单客户端只收 1 MiB 即暂停，
第二单在新卷完整取回；恢复第一单后两单 WAV 左右 PCM 的 SHA--256
均等于 `data/recorder.json` 原始摘要、两单 WAV 字节一致；每单镜像
实读 `96.188 MiB ≤ 98 MiB`；迁移记录为 `old -> new`、复制约 48 MiB；
切回/幂等/未知卷/缺参/只读拒绝/清理无残留全部通过（本机 57 项断言）。

> 本地无 Docker 时可用两个普通目录演练（容量限制可用
> `ulimit`/配额或测试侧写限制模拟）：
> `SPILL_VOLUMES="old:$PWD/vol-old,new:$PWD/vol-new" .venv/bin/python -I -m uvicorn app.main:app --port 8000`
> 再运行 `tests/switch_selftest.py`（`OLD_VOLUME=old NEW_VOLUME=new`）。

## 本地无 Docker 运行（本仓库自测方式）

```bash
python3 -m venv --without-pip .venv        # 本机无 ensurepip 时
python3 -I get-pip.py  # 引导 pip 后
.venv/bin/pip install -r requirements.txt
IMAGE_ROOT=$PWD/data SPILL_DIR=$PWD/spill \
  .venv/bin/python -I -m uvicorn app.main:app --port 8000
python3 -I tests/selftest.py
```

## 样盘设计（scripts/make_sample.py）

* FAT16，512 字节扇区、8 扇区/簇（4 KiB 簇），共 24576 个数据簇；
* `LEFTCHNL.WAV`、`RGHTCHNL.WAV` 各 48 MiB（各 12288 簇，簇区互不相邻重叠）；
* 左路完整簇链**只写 FAT1**，FAT2 对应项清零；右路完整簇链**只写 FAT2**，
  FAT1 对应项清零——模拟两张表各坏一路；
* 生成 `recorder.json` sidecar，含两路原始 PCM 的 SHA-256、采样率与几何信息。

## 合格配对规则（app/fat16.py, app/main.py）

1. 引导扇区签名、BPB 字段、FAT16 簇数区间（4085..65524）、双 FAT 保留项
   一致性逐一校验，任何不符即 422；
2. 每路在两张 FAT 上各自独立走链：起点越界、空闲项、坏簇标记、簇环、
   链长与文件大小不符（按 `ceil(大小/簇大小)`）都判该路该表不合格；
3. 在 2×2 组合里找第一组**完整且簇集合不相交**的配对；
4. 两路 PCM 等长且为偶数字节；两路 SHA-256 都与请求一致才输出 WAV。

## 拒收返回

| 场景 | 状态码 |
|---|---|
| 镜像头/BPB 非法、非 FAT16、文件不存在、无合格链配对、长度不一致 | 422 |
| SHA-256 不匹配（返回体含两路实际摘要） | 422 |
| 镜像文件名越界/路径穿越 | 400 |
| 镜像不存在 | 404 |
| 请求体字段非法（mode、哈希格式等） | 422（pydantic） |

## 实测结果（本机 uvicorn 单 worker，样盘 96.1 MiB）

`tests/selftest.py` 共 53 项断言全过，关键数字：

| 指标 | low-io | zero-tmp | 预算 |
|---|---|---|---|
| 镜像实读 | 96.188 MiB | 192.188 MiB | ≤98 / ≤194 MiB |
| WAV 正文写盘 | 96.0 MiB | 0 MiB | ≤98 / =0 MiB |
| 网络发送 | 96.0 MiB | 96.0 MiB | — |
| 峰值 RSS（含解释器，多作业后） | 约 72~74 MiB | 同左 | ≤96 MiB |

两档输出 WAV 字节级完全一致，拆出的左右声道 SHA-256 与 sidecar 原始 PCM
摘要一致；下载中途查询计数器可见读/发字节持续增长；客户端中途断连时，
作业在一个数据块延迟内转为 `aborted`、停止读盘且正文写盘仍为 0。

> 说明：容器内 `mem_limit: 128m` 是给 Python 运行时的硬上限；应用自身
> `getrusage` 实测峰值 RSS 约 65 MiB，满足 96 MiB 应用预算。

## 双卷换卷场景实测（tests/switch_selftest.py，57 项全过）

本机单 worker uvicorn，`SPILL_VOLUMES="old:<64MiB 受限卷>,new:<普通卷>,ro:<只读目录>"`，
并在测试侧用写计数垫片把旧卷容量硬性限制为 64 MiB（等价 tmpfs `size=64m`）、
按写块节流以便稳定在半份处切换：

| 检查点 | 实测 |
|---|---|
| 换卷时机（旧卷 `staged_bytes`） | 48.03 MiB（WAV 全长 96.00 MiB） |
| 切换响应 | `changed=true`，当前卷 `old -> new`，迁移作业 1 个 |
| 写中作业迁移复制量 | 50,413,612 字节（48.08 MiB），旧半成品立即删除 |
| 第一单（先收 1 MiB 暂停，后恢复） | WAV 100,663,340 字节，左右声道 SHA-256 全部相符 |
| 第二单（第一单暂停期间在新卷取回） | WAV 同长同内容，左右 SHA-256 全部相符 |
| 每单镜像实读 | 均 96.188 MiB（预算 ≤ 98 MiB），`budgets_ok=true` |
| 切回 / 重复切当前卷 / 未知卷 / 缺目标 | 200 changed=true / 200 changed=false / 404 / 422 |
| 只读目标切换 | 409 `target_volume_not_writable`，当前卷与在途作业不变 |
| 收尾 | 所有卷 `staged_files=0`，清理接口与磁盘均无 `wav_*.wav.tmp` 残留 |

迁移在进程内另有字节级连续性校验：跨迁移边界拼接的 6 MiB 流与原始
字节逐字节一致（无丢失、无重复）。原有 `tests/selftest.py` 53 项断言
在重构后（单卷 `SPILL_DIR` 旧配置）仍全部通过。
