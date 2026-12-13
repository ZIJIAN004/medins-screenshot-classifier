# 医保截图分类、水印检测与切分

后端接入见 [HTTP 服务部署与调用](docs/service.md)。命令行用法不变。

只看图片本身（宽高 + 像素），把医保 App / 网页截图分成几类，判断有没有水印，再把需要识别的区域切出来送 OCR（MinerU）。

## 处理流程

```
截图 ──classify_screens.py 按宽高分类──┬─ 手机端（short / long / card）
                                      │    ├─ has_watermark → 有水印：
                                      │    │     ① 提取水印图，单独识别（姓名 / 证件尾号 / 手机号，多份投票）
                                      │    │     ② 去水印后的图继续往下走（水印字会混进正文，甚至让整块丢值）
                                      │    ├─ short（整屏）      → ≥2 张完整卡片时逐卡送；仅 1 张时先整屏识别，确认是参保记录列表后按卡片重试
                                      │    ├─ card（单卡片裁图） → 整张送 MinerU
                                      │    └─ long（长截图）     → split_cards.py 切成卡片 → 每张卡片送 MinerU
                                      ├─ PC 端（不做水印检测：PC 无水印，浅灰图标会让得分误超阈值）
                                      │    └─ split_pc.py
                                      │         ├─ home（获取信息失败）→ 提示框、"点击重新获取"按钮
                                      │         ├─ info（信息页）      → 每一节（标题 + 表格）单独送 MinerU
                                      │         └─ unknown            → 人工查看
                                      └─ skip 丢弃 / other 人工查看
```

为什么要切：整页送 MinerU 时，版面检测会整块丢掉卡片正文、PC 页面会丢值或认错证件号；单独送一张卡片或一节表格就能识别对。但也不要切得过碎：只裁 PC 信息表里证件号那一行时，MinerU 输出为空（原因未查明；提示框、按钮这类单行小图实测能识别）。

各步验证情况（截至 2026-12-11）：

| 步骤 | 规则（切分 / 分类） | MinerU 实际识别 |
|---|---|---|
| 手机 / PC 分类 | 测试集 55 + 评测集 218 张全部分对 | — |
| 手机水印检测 | 有 / 无水印得分之间空档明显（评测集 212 张手机图：无水印最高 0.0063，有水印最低 0.0121）；下拉框蒙灰的页面先把底色还原成白再检测 | — |
| 水印提取 → 识别 → 投票 | 只取水印笔画 13 px 内的淡灰像素，粗笔画交叉处不再被挖白 | 评测集 7 人 36 张有水印图：姓名、手机号、证件尾号 7/7 全对（修之前 P2 手机号错 1 位，"6" 断笔被认成 "3"） |
| 去水印 | — | 4 张长截图，效果明显 |
| short 直接送 | — | 1 张，字段全对 |
| long 切卡片 | 5 张长截图、46 张卡片全部切对 | 1 张卡片，正确 |
| PC info 按节送 | 1 张，3 节全对 | 1 节表格，基本正确 |
| PC home 提示框 / 按钮 | 7 张全对 | 3 张 × 2 块，原样裁图即可全部识别（不用加白边）；输出会带 `##`、刷新图标被认成「Q」、感叹号图标输出 `<!-- image -->`，后处理去掉 |

## 目录结构

```
medins/
  classify_screens.py   按宽高分类（short / long / card / pc / skip / other）+ 水印检测
  split_cards.py        长截图按灰色分隔带切成卡片
  split_pc.py           PC 截图判断首页 / 信息页并切出区域
  normalize.py          页面字段 → 标准 JSON 的映射与规范化（日期、金额、证件号）
  preprocess.py         一张截图 → 待识别小图（切分、去水印）+ 单独渲染的水印图
  mineru.py             MinerU Agent 接口客户端（免 token，重试）
  extract.py            MinerU Markdown → 页面类型、状态、raw、标准表、身份；水印身份投票
  _md_rules.py          Markdown 标签/值解析规则（处理 MinerU 表格错位等）
  identity.py           按人投票确定身份（只看截图：水印 ×1、页面未打码值 ×1；文件夹名不参与），写回每张图
  pipeline.py           整批调度：多进程预处理，处理完立刻交给 32 并发线程池调 MinerU，再解析、按人投票、按人输出
  score.py              对照人工标注打分：页面类型、状态、失败原因、逐字段准确率、身份
tests/
  test_extract.py       解析回归测试（虚构数据）
  test_split_cards.py   卡片截断检测（合成图）
  test_pipeline.py      按人投票身份（虚构数据）
schema/
  page_types.json       每种页面的字段映射表
  output_example.json   输出 JSON 示例（虚构数据）
docs/
  split_rules.md        分类、水印、切分规则的阈值依据与验证
  output_schema.md      输出 JSON 结构、状态码、规范化规则
```

## 用法

在仓库根目录运行：

```bash
pip install -r requirements.txt
python -m medins.classify_screens <图片文件夹>          # 各类张数和有水印张数
python -m medins.classify_screens <图片文件夹> --list   # 逐张：类型、wm/--、得分、尺寸、路径
python -m medins.split_cards <输出目录> 长图1.jpg 长图2.jpg   # 每张卡片存为 <文件名前8位>_card<k>.png
python -m medins.split_pc <输出目录> pc1.png pc2.jpg         # 打印 home/info/unknown，区域存为 <文件名前8位>_<区域名>.png
python -m medins.normalize                               # 规范化自测
python -m pytest tests                                   # 回归测试

# 整批识别（调 MinerU 免 token 接口，图片会上传到 MinerU）
python -m medins.pipeline <文件夹或.zip> -o result.json            # 每个顶层文件夹 / zip 是一个人
python -m medins.pipeline <图片目录> -o result.json --manifest m.json   # 平铺图片 + [{"image", "person", "person_folder"}]
    # 可选：--prep-workers 6  --api-workers 32  --keep-markdown（输出里带 MinerU 原文）

# 对照标注打分（标注目录里每人一个 <person>.json，格式同输出）
python -m medins.score <标注目录> result.json -o errors.json        # errors.json：每个错的字段、页面类型、失败原因
```

在代码里调用：

```python
import numpy as np
from PIL import Image
from medins.classify_screens import classify, has_watermark
from medins.split_cards import find_cards
from medins.split_pc import plan
from medins.normalize import load_mapping, map_label, apply_norm

im = Image.open(path)
kind = classify(*im.size)          # short / long / card / pc / skip / other
wm = has_watermark(im)             # True / False

rgb = np.asarray(im.convert("RGB")).astype(np.int16)
cards, bands = find_cards(rgb)     # 长截图：[(top, bottom), ...]
page, regions = plan(rgb)          # PC：home / info / unknown，[(名字, (top, bottom, left, right)), ...]

targets, norm = map_label(load_mapping(), "pc_insured_info", "缴费总数（单位：元）")
value = apply_norm(norm, "480.00000000 元")   # (['personal_info.缴费总数'], 'amount') → '480.00'
```
