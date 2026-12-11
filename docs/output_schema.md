# 输出 JSON 与字段映射

所有页面输出同一种 JSON，每张原图一个 `per_image` 条目。长截图切出的多张卡片、PC 信息页的多节，合并回原图的同一个条目。完整示例见 [`schema/output_example.json`](../schema/output_example.json)（数据虚构）。

## 每个条目的组成

| 部分 | 内容 |
|---|---|
| `source` | 手机 / PC、截图形态（short / long / card / pc）、页面类型、有无水印、切成几块 |
| `status` | 页面状态和处理状态，见下文 |
| `identity` | name / phone / id_last4，来自正文或水印；手机号只在水印里出现 |
| `tables` | 标准接口：固定列（personal_info 15 列 / payment_info 8 列），每种页面只填自己有的列，其余 `""`；值已规范化；失败页没有行 |
| `raw` | 按页面类型的原始层：页面原文标签 → OCR 原文，不取舍、不规范化；每条记录一个对象，和 `tables` 的行对应；失败页也保留页面内容 |

文件最外层另有 `page_summary` 和 `summary`（各状态的张数）。

## 字段映射

[`schema/page_types.json`](../schema/page_types.json) 按页面类型列出每个字段：页面原文标签（`label`）、写入位置（`to`，可多个；为空表示只进 raw）、规范化方式（`norm`）。现有页面类型：

| 页面类型 | 说明 | 出几行 |
|---|---|---|
| `app_record_detail` | 参保记录详情 | 一张图一行 |
| `app_record_list` | 参保记录查询（含长截图切出的卡片、单卡片裁图） | 一张卡片一行 |
| `app_insurance_query` | 参保查询 | 一张图一行 |
| `app_query_failed` | 参保查询 - 查询失败 | 不出行 |
| `app_home` | App 首页 | 一张图一行 |
| `app_medical_code` | 医保码 | 一张图一行 |
| `pc_home` | 网厅首页（获取信息失败） | 不出行 |
| `pc_insured_info` | 网厅个人参保信息（三节合并） | 一张图一行 |
| `pc_payment_info` | 网厅个人缴费信息（无样本，待补） | 一条缴费记录一行 |

截图形态不影响映射：长截图、单卡片裁图和列表页用同一套。

## 状态

| 层 | 取值 |
|---|---|
| `status.page`：页面本身 | `ok` 正常 / `fetch_failed` 网厅获取信息失败 / `query_failed` App 查询失败（原因原文填 `detail`）/ `no_record` 暂无数据 / `loading` 加载中或被遮罩 / `not_data_page` 无参保数据的页面 |
| `status.process`：我们的处理 | `ok` / `partial` 部分区域为空 / `ocr_failed` / `unclassified` 分不出类型 / `skipped` 小图丢弃 |
| `status.flags`：提醒 | `id_unmasked` 证件号完整显示 / `identity_conflict` 正文与水印身份不一致 / `from_watermark` 身份来自水印 / `section_cut` PC 表格被截断 / `value_masked` 余额被隐藏 |

页面状态和处理状态分开记，可以区分"网站本身失败"和"我们没识别出来"。

## 规范化（`medins/normalize.py`，只作用于 `tables`）

| 类型 | 页面上 | 输出 |
|---|---|---|
| 日期 | 20091201、2025.7.15、2025/7/15、2025年7月15日 | `2009-12-01`、`2025-07-15`；只有年月则 `2025-07` |
| 金额 | 1010.00000000 元、1,010.5、￥60 | `1010.00`、`1010.50`、`60.00`；—、-、--、**** 原样 |
| 医保账户余额 | ****、-、--、0、0.00 | 原样；页面没有这个字段才填 `""` |
| 身份证号 | 完整或各种打码形式 | `前3***后4`，如 `320***7515` |
| id_last4 | 同上 | 末 4 位，X 保留 |

## 待定

- 参保查询页、网厅信息页的「参保时间」是否等于「本次参保日期」，目前直接填入参保时间。
- 参保查询页地区只到区县，原样填，不补全。
- 网厅首页的姓名、参保地、证件号需要切出个人信息卡（`split_pc` 未做）。
- 个人缴费信息没有样本。
