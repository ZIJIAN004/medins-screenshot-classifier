# Diligram 医保识别 HTTP 服务

业务后端接入请看 [HTTP API v1](api.md) 和 [完整结果响应](../schema/http_result_example.json)。

WSL 或 Linux 单机，仅后端调用。API 和单个 worker 共享本地 SQLite。named volume 必须位于宿主机本地盘，WAL 不适用于 NFS/SMB。使用 `synchronous=NORMAL` 和 2 秒锁等待，断电可能损失最近提交。不需要 GPU。切图、水印提取和结果合并在本机；原流程可能将整屏、卡片、水印和身份信息发往 MinerU。正式使用前确认数据外发授权及服务商留存规则。

默认 `TASK_WORKERS=1`，每批一个独立 Runner、`PREP_WORKERS=2` 个预处理进程、`AGENT_WORKERS=8` 和 `STD_WORKERS=4` 个远端线程。Agent 预算大于 1 时预留一个给整页和标题兜底，否则共用唯一线程。批数会成倍放大内存和远端并发。

## Diligram WSL 启动（与 Docker 二选一）

在 Ubuntu 的 Linux 文件系统仓库根目录执行。不要在 `/mnt/c` 存放数据库。使用 Python 3.12 或 3.13、venv、tmux 和可用的 Windows 互操作。首次运行 `init` 自动生成内部密钥，并从环境变量 MINERU_TOKEN、`~/.mineru_token` 或隐藏输入读取 MinerU 凭据，写入权限 600 的 `.env`。已有配置时跳过 init，不会覆盖原文件。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-server.txt
.venv/bin/python -m server.keygen init
tmux new-session -d -s medins 'bash scripts/run_wsl.sh'
curl -fsS http://127.0.0.1:38471/health
```

外层脚本复用 WSL 互操作套接字选择及 WMI 保活逻辑，Windows 侧 wsl.exe 持有会话直到脚本退出。任一子服务退出会关闭另一个。保活不负责开机自启。断开 SSH 后重连验证 `/ready`；维护前排空队列，停止用 `tmux send-keys -t medins C-c`。

## 给外部后端发密钥

API 首次启动建表后，在同一仓库根目录的安全终端执行。自定义数据库时必须导出和服务相同的 `MEDINS_DB`。Docker 部署改用 `docker compose exec api python -m server.keygen issue partner01` 等命令。

```sh
.venv/bin/python -m server.keygen issue partner01
```

该命令直接登记摘要，仅在终端显示一次 `X-API-Key`，请安全交付，不要写入日志。重复签发同名客户会拒绝。后续按需将 `issue partner01` 替换为 `list`（仅列客户名）、`rotate partner01`（旧钥失效，保留原任务访问权）或 `revoke partner01`（撤销后同名重建也不能访问原任务）。下一次请求生效，无需重启，不中断已受理任务。旧版 `MEDINS_CLIENT_HASHES` 仍独立生效，需从环境移除并重启才能撤销旧静态密钥。不要下发内部 `MEDINS_API_KEY` 或 `MINERU_TOKEN`。所有调用方共享队列，公网接入前在网关做逐客户限流和访问控制。

静态配置可用 `python -m server.keygen --client-id partner01`，将输出的 `client_id:sha256` 条目用逗号拼入 `MEDINS_CLIENT_HASHES`。轮换时保持 ID，替换摘要并重启 API；相同 ID 的密钥共享任务权限，切勿跨客户复用。旧版裸摘要仍可用，首次轮换使用旧摘要作为 ID，即 `旧摘要:新摘要`，后续一直保留该 ID。动态签发的客户与静态客户隔离。

## 主机部署

在目标主机仓库根目录执行，使用带 Compose 插件的 Docker：

```sh
umask 077
cp -n .env.example .env
chmod 600 .env
openssl rand -hex 32
```

将随机值填入 `.env` 的 `MEDINS_API_KEY`，另填 `MINERU_TOKEN`，不要提交或打印配置。然后执行：

```sh
docker compose config --quiet
docker compose up -d --build
docker compose ps
set -a; . ./.env; set +a
api=http://127.0.0.1:38471
curl -fsS "$api/health"
curl -fsS "$api/ready"
```

示例假设 `.env` 为可信、兼容 shell 的赋值文件。`/health` 和 `/ready` 免鉴权，后者只返回 `ready` 布尔值，数据库不可读或 60 秒内没有 worker 心跳时返回 503，不检查 MinerU 配额或连通性。仅监听宿主回环地址；异机接入用受控 HTTPS 反代，例如 Nginx 设置 `client_max_body_size 128m;`，限制并发并禁用敏感请求体日志，将代理缓存和临时目录置于受限内存盘。调用方若也在 Docker 中，应通过私有共享网络访问 `api:8000`。

依赖按已安装版本锁定，API 构建一次，worker 复用同一镜像。基础镜像默认 `python:3.13.13-slim`，版本标签仍可能重建。发布前用 `docker buildx imagetools inspect python:3.13.13-slim` 核验官方摘要，设置 `BASE_IMAGE=python@sha256:实际摘要` 后重建并记录构建产物摘要。

## 一人一批，按上传顺序返回

```sh
url=$api/api/v1/recognitions
curl -fsS -H "X-API-Key: $MEDINS_API_KEY" -F request_id=req-001 -F person_id=p-001 \
  -F files=@a.png -F files=@b.jpg "$url"
```

返回 202，含 `task_id`、`status`、`total_images`、`completed_images`。两个业务 ID 均用 1–100 位 ASCII 字母、数字、点、下划线或短横线，不要使用身份证号。保留期内相同请求号和相同人员、文件内容及顺序返回原任务；冲突返回 409。必须有 Content-Length，最多 50 张 JPEG/PNG，单张 20 MiB、3000 万像素，合计 2.5 亿像素、请求体 128 MiB。排队及执行中合计最多 50 批，429 时退避重试。

```sh
task=替换为返回的task_id
curl -fsS -H "X-API-Key: $MEDINS_API_KEY" "$url/$task"
curl -fsS -H "X-API-Key: $MEDINS_API_KEY" "$url/$task/result"
curl -fsS -X DELETE -H "X-API-Key: $MEDINS_API_KEY" "$url/$task"
```

第 51 个文件触发表单解析错误（400），整批不入队，不会截断。超过字节或像素限制返回 413。队列已满时新任务返回 429，原任务不受影响，相同请求仍可查回原任务。HTTP 层并发饱和可能先返回 503。429/503 使用相同请求号退避重试。

建议每 3 秒查询。状态 queued → processing → completed 或 failed。仅 completed 可取结果，否则 409。`result` 为 CLI 的 `persons[0]`，见 [输出说明](output_schema.md)。原文件名替换为序号；完成不等于全部识别成功，必须检查每张图的 `status.process`。失败任务重提使用新请求号。处理中的任务不能删除（409）。

## 运维与验收

上传前端只接受长边不超过 32768 像素的图片，尺寸超限返回 413，解码失败返回 422。Compose 的 API 默认并发 `API_CONCURRENCY=4`，`/tmp` 为 512 MiB tmpfs；裸 WSL 部署另设 `TMPDIR` 指向受限内存盘。宿主机应加密数据盘及交换区，限制 Docker 和备份权限，按最小必要范围取得授权、审计访问并约定远端删除机制。删除记录不等于擦除 WAL、磁盘或远程副本。`docker compose down` 保留卷。

`IMAGE_RETENTION_SECONDS=3600` 限制排队时长，过期不再领取；执行中的图片保留到任务结束，成功或失败立即删除原图记录。`RESULT_RETENTION_SECONDS=14400` 从任务结束算起，默认保留结果和失败记录 4 小时。worker 约每 15 秒清理一次，停机期间暂停。取回结果后建议立即 `DELETE`，同时清除任务、结果及原图，幂等请求号随之释放。

每次领取计一次尝试；异常重启会重跑未完成任务，可能重复调用 MinerU，达到 `JOB_MAX_ATTEMPTS=2` 后恢复为失败。不要横向扩容 worker。`JOB_TIMEOUT_SECONDS=900` 限制单次执行总时长，超时终止本地任务进程组并标为失败，不能撤销已提交的远程请求。SIGTERM/SIGINT 停止领取，等待至多 `WORKER_GRACE_SECONDS=60` 秒，超时任务失败。`WORKER_STOP_GRACE=90s` 应比内部时限多留至少 15 秒用于清理和数据库重试。启动缺少可用 MinerU 凭据时 worker 返回 2。

Compose 默认 API 3 GiB / 1.5 CPU、worker 4 GiB / 2 CPU，覆盖项见 `.env.example`。3000 万像素按每像素 4 字节约 114 MiB，仅一份解码图；另计上传字节、tmpfs、多个裁切数组、跨进程副本和整批缓存。限制不是最大批次可运行的保证。WSL 留足系统内存，先用脱敏的最大长图和多批并发压测，观察 `docker stats` 峰值、OOM、延迟和 429，再逐项提高并发；内存紧张先降预处理进程及批量大小。

先用脱敏样本对照 CLI 的字段和状态，再用代表性批次测吞吐。一天 1000 张若分布在 8 小时内，需至少 125 张/小时，另留高峰余量。观察队列、内存、磁盘和远端限流，按配额调整 `compose.yaml` 线程数；这不是已测容量。离线测试：安装 `requirements-server.txt`、pytest、httpx 后运行 `python -m pytest -q`。
