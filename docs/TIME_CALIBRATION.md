# 签到表校时复核（时间单位归一与唯一接续）

午后轮转存在两张结构不同的签到表：竹编摊新表把**时刻、延误、时长**按**分钟**记录（如 13:30 记为 `810` 分钟、延误 `20`），织篮摊旧表仍按**秒**记录（13:30 记为 `48600` 秒、延误 `1200`）。同一物理时刻在两张表中必须换算到同一时间基准（服务内部统一为**秒**），等值数据无论用哪种单位都要得到同一条接续。

`calibrate-signin-sheets` 接收一批（最多 **40** 个摊位）签到表，完成：

1. 按每张表声明的单位（或板结构 `schema`：`1`=秒旧表、`2`=分钟新表）把时刻、延误、时长归一为秒；字段名自带单位（`delay_minutes` / `duration_seconds` 等）或时钟文本（`13:30`、`13点半`、`十三点半`）时按显式语义解析。
2. 用跨表同场次（如 `13:30`）做**校时锚点**复核：换算后的同一时刻必须相等，并在响应 `anchors` 中给出两种单位的原始值与归一值。
3. 按接驳发车时刻（`connection_at` / `shuttle_at` / `deadline`，秒或 `HH:MM`）与团队预算计算每场的 `begin/end` 与是否赶上接驳。
4. 混表时**只产出一条去向**：在全部可履约候选中按 `end → begin → sheet → stall → row` 确定性排序取唯一胜者，顶层 `selected`/`destination` 给出去向，`adopted_sheet`（及 `adoption`）写明采用哪张表、哪一行。不可履约的表保留在 `candidates` 中并给出原因（例如织篮旧表 1200 秒延误使结束时间超过 13:40 接驳恰好 1200 秒，即多等 20 分钟）。

## 动作与编号

| 动作 | 作用 |
| --- | --- |
| `calibrate-signin-sheets` | 提交一批签到表执行校时复核并持久化一条复核记录（写） |
| `time-calibration-review` 等 50 余个别名 | 同一处理器的词汇别名（`review-time-calibration`、`calibrate-time-units`、`review-signin-sheets`、`clock-calibration-review` 等） |
| `read-time-calibration` | 按复核原编号回读完整复核结果（别名 `read-calibration-review`、`get-time-calibration` 等） |
| `list-time-calibrations` | 列出最近复核摘要（别名 `list-calibration-reviews` 等） |

复核编号取请求中的 `review_id`（也接受 `id`/`review`/`calibration_id`/`number`/`复核编号`）；未提供时由归一化内容的 blake2s 指纹生成 `tc-<16hex>`。

**重试不新增第二套复核**：同一编号、同一语义输入重复提交（含多线程并发与不同动作别名）只插入一行 `time_calibration_review`，后续响应 `reused: true`。同编号不同输入返回 `409 calibration_review_conflict`。需要传输层幂等时可带 `Idempotency-Key`（CLI 为 `--request-id`），写动作已声明为可重放。

**旧接续按原编号可查**：既有 `suggest-next-craft-stop` 回执与 `read-decision-receipt` 完全不变；校时复核可通过 `linked_receipt` 关联一条旧接续并在 `linked_continuation` 中回显其去向，但不会改写或重编号旧回执。新复核自身的结果始终可用 `read-time-calibration` 按原编号回读，重启服务后同样可见。

## 请求示例

```sh
python3 -m service --db state/demo.sqlite3 calibrate-signin-sheets --input fixtures/time-calibration.json
```

最小请求（故事中的十三点半双表）：

```json
{
  "review_id": "tc-afternoon-1330",
  "scope": "market-street",
  "at": 1300,
  "connection_at": "13:40",
  "party_size": 4,
  "sheets": [
    {
      "sheet": "bamboo-new", "stall": "bamboo-weave", "unit": "minute", "schema": 2,
      "rows": [{"session": "13:30", "time": 810, "delay": 0, "duration": 10}]
    },
    {
      "sheet": "basket-old", "stall": "basket-weaving", "unit": "second", "schema": 1,
      "rows": [{"session": "13:30", "time": 48600, "delay": 1200, "duration": 600}]
    }
  ]
}
```

关键响应字段：

```json
{
  "review_id": "tc-afternoon-1330",
  "status": "calibrated",
  "calibrated": true,
  "anchor_count": 1,
  "sheet_count": 2,
  "mixed_sheets": true,
  "selected": "bamboo-weave",
  "destination": "bamboo-weave",
  "adopted_sheet": "bamboo-new",
  "destination_count": 1,
  "reused": false,
  "anchors": [{"session": "13:30", "equal": true, "delta_seconds": 0,
               "representations": [
                 {"sheet": "bamboo-new", "unit": "minute", "raw_moment": 810, "moment_seconds": 48600},
                 {"sheet": "basket-old", "unit": "second", "raw_moment": 48600, "moment_seconds": 48600}]}],
  "candidates": [
    {"sheet": "bamboo-new", "end_seconds": 49200, "gap_seconds": 0, "feasible": true, "catches_connection": true},
    {"sheet": "basket-old", "end_seconds": 50400, "miss_by_seconds": 1200, "miss_by_minutes": 20,
     "feasible": false, "reasons": ["misses_shuttle_connection"]}
  ]
}
```

单位等价性：把竹编表写成秒形式 `time=48600, delay=0, duration=600`（`unit:"second"`），或把织篮表写成分钟形式 `time=810, delay=20, duration=10`（`unit:"minute"`），归一化后的 `moment/delay/duration/begin/end` 与排序结果完全一致。

## 约束与性能

- `sheets` 为 1–40 个对象（对应 40 个摊位上限），每表 1–500 行、总量 ≤ 4000 行；JSON 体仍受 256 KiB 上限约束。
- 单位只接受 `second(s)/sec(s)/s/秒` 与 `minute(s)/min(s)/m/分钟/分`（大小写与空格不敏感）；未知单位、越界时刻/时长返回 `422 invalid_action_input`。
- 锚点不一致但声明单位无法解释时，结果 `status` 为 `calibration_conflict` 并在 `unit_warnings` 给出疑似单位错配；不静默篡改申报单位。
- 无可行候选时返回 `409 no_viable_continuation`（调用方应核对接驳时刻与延误）。
- 热路径为纯内存归一化加一次主键插入；40 个摊位的校时复核在本机测量约数毫秒，回归测试断言整体派发耗时 **< 1 秒**。

端到端脚本见 [`fixtures/time-calibration.json`](../fixtures/time-calibration.json)（`python3 -m service demo --scenario fixtures/time-calibration.json`），HTTP 样例见 [`examples/time-calibration.http`](../examples/time-calibration.http)，回归测试见 [`tests/test_time_calibration.py`](../tests/test_time_calibration.py)。
