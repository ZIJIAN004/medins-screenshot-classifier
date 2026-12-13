# 医保识别 HTTP API v1

一人一批，异步提交。服务地址由部署方提供；下例仅供同机测试。除 `/health`、`/ready` 外，所有请求携带 `X-API-Key`，用同一个客户身份提交和取回。不要记录密钥、截图或完整响应。异机接入须通过受控加密通道。

## 1. 上传原图

`POST /api/v1/recognitions`，`multipart/form-data`。必须发送 Content-Length，不支持分块上传。调用方不用切图。

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| request_id | 是 | 客户端生成的批次号；同一客户在记录保留期间用它去重 |
| person_id | 是 | 内部人员编号，不要用姓名或证件号。不同人员必须分批，以免身份投票混合 |
| files | 是 | 1–50 张 JPEG/PNG，每张重复使用字段名 files，按上传顺序编号 |

两个 ID 均为 1–100 个英文字母、数字、点、下划线或短横线。单图 ≤20 MiB、3000 万像素、最长边 32768 像素；整批 ≤2.5 亿像素，请求体含表单开销 ≤128 MiB。

```sh
url=http://127.0.0.1:38471/api/v1/recognitions
curl -sS -H "X-API-Key: $OCR_KEY" -F request_id=demo-001 -F person_id=p001 -F files=@long.png "$url"
```

HTTP 202 示例（不是识别结果）：

```json
{"task_id":"38cf6f4307084733b9e9ec21fbb40e2b","status":"queued","total_images":1,"completed_images":0}
```

保存服务端返回的 `task_id` 和上传顺序。提交响应丢失时，用原请求号、原人员编号和相同字节、顺序的文件重试，返回原任务当前状态；更改输入会返回 409。过期清理或删除后请求号可复用。

## 2. 查询进度、取回结果

```sh
task=38cf6f4307084733b9e9ec21fbb40e2b
curl -sS -H "X-API-Key: $OCR_KEY" "$url/$task"
curl -sS -H "X-API-Key: $OCR_KEY" "$url/$task/result"
```

第一条 GET 返回 200，结构与提交响应相同，失败时可能多出 `error`。`queued` / `processing` 时建议间隔 3 秒再查，设置整体等待上限；超时保留任务号，稍后续查。`failed` 时停止轮询，检查 `error`，确需重做用新请求号。`completed` 时调用第二条 GET，一次取回全批 JSON；未完成或失败时结果接口返回 409，例如 `{"detail":"processing"}`。无需逐图或逐切片发请求。

## 3. 解析结果

[完整 HTTP 200 JSON 示例](../schema/http_result_example.json) 使用模拟 OCR 文本经过实际解析、人员汇总和结果接口生成。它与 [页面字段示例](../schema/output_example.json) 不同，包含 HTTP 外层。见 [页面类型、字段与状态](output_schema.md)。

| JSON 路径 | 含义 |
| --- | --- |
| `total_images` / `completed_images` | 整数，按原图计数，不是切片数或成功数 |
| `result.person.person_id` | 提交的人员编号；`result` 是单人对象，不是 `persons` 数组 |
| `result.identity` | 同一人员多图融合的 name、phone、id_last4，缺失可为空字符串 |
| `result.identity_votes` / `watermark_identity` | 身份投票统计 / 水印身份，用于核对 |
| `result.per_image[]` | 每张原图一个对象，`image_index` 从 1 开始；`image` 是服务生成的序号文件名 |
| `source.parts`（图内） | 分块数，不保证等于记录数；不返回独立切片 ID、坐标或每片 Markdown |
| `status`（图内） | `process` 表示识别处理，`page` 表示截图业务状态，另有 `flags`、`message`、`detail`，以及统一人工复核标记 `needs_review` 与异常列表 `anomalies` |
| `tables[]`（图内） | 标准化表。按 name 区分 personal_info / payment_info，将 headers 与每个 row 按位置配对；空字符串不是零 |
| `raw[]`（图内） | 页面原始标签和值，按业务记录组织，并非切片数组；失败页也可能有内容 |
| `result.summary` / `result.page_summary` | 原图状态计数 / 可读摘要，业务判断不解析摘要文字 |

例如一张长图的两张参保卡片可生成两行；PC 个人参保页三节可合并成一行；查询失败页可能没有数据行。`completed` 只代表任务处理结束。以下 Python 示例只接收正常页，其他页应保留状态供复核：

```python
def records(body):
    for image in body['result']['per_image']:
        state = image['status']
        if state['process'] != 'ok' or state['page'] != 'ok':
            continue
        for table in image['tables']:
            for row in table['rows']:
                yield image['image_index'], table['name'], dict(zip(table['headers'], row, strict=True))
```

## 4. 清理和异常

任务成功或失败后删除原图记录，结果和失败记录默认从结束起保留 4 小时，后台定期清理。业务侧确认保存后可 `DELETE /api/v1/recognitions/{task_id}`，成功 204 无响应体。排队中删除会取消任务，执行中删除返回 409。

| HTTP | 处理建议 |
| --- | --- |
| 400 / 411 / 413 / 422 | 检查表单及文件数量、Content-Length、大小和格式；修正后再提交 |
| 401 / 404 | 检查密钥；任务不存在、已清理或不属于该客户均可能返回 404 |
| 409 | 根据接口区分重复请求冲突、结果不可用或任务执行中 |
| 429 / 503 | 队列满或服务忙，退避重试，提交时保持原请求号 |
