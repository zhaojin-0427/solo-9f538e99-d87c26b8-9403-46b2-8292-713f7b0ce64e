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
  main.py            路由、配对逻辑、两档取回、作业计数器
  config.py          环境变量配置
scripts/make_sample.py  造样脚本（纯标准库）
tests/selftest.py    端到端自测（取回/拒收/预算/计数器/内存）
data/                分区镜像目录，compose 以 :ro 只读挂载
spill/               低读量档临时区（本地运行用；compose 用命名卷）
Dockerfile, docker-compose.yml, requirements.txt
```

## 快速开始（Docker Compose）

```bash
# 1. 造样盘（约 96.1 MiB 镜像，两路各 48 MiB PCM）
python3 -I scripts/make_sample.py --out data/recorder.img

# 2. 启动
docker compose up --build -d

# 3. 浏览器打开 Swagger UI 演示
#    http://localhost:8000/docs
#    在 POST /retrieve 上 Try it out，body 示例见 data/recorder.json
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
