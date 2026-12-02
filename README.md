# 轮作田机具换装的作业覆盖与地块交接

`fixtures/site.json` 登记场地和设备约定，`fixtures/shift.ndjson` 保存本地合成班次，
`config/edge.json` 登记入口几何、升降区、车辆台账与调度政策，
`fixtures/season_2027.json` 是新一季接续台账（保留畦、入地许可、设备状态、交验请求、
历史签区间）。所有设备、实物和数值用于演练；服务仅依赖 Python 3.11+ 标准库。

## 原始协议入口（feed.py，保持不变）

`python3 -m unittest -v` 检查输入和 HTTP 读口。`python3 feed.py inspect` 查看记录，
`python3 feed.py serve` 监听本机 9065 端口，可用 `--port`、`--trace` 和 `--outbox`
修改参数。

每行都有 cursor、event 和原始位置项 values。cursor 是从 1 起的回放顺序，设备的实际
读点在 values 中。`GET /observations` 的 `after` 为最后读到的游标，`limit` 为本次读取
上限，返回 items 与供下次继续的 after。`POST /outbox` 接受包含 device 和 command 的
JSON，用 HTTP 202 确认信封已经记录。本地发件记录不代表现场设备已完成动作。

## 边缘作业服务（edgework/）

在消息读口之上实现完整的覆盖核算、避让调度与交验对账：

```bash
# 对合成班次跑完整分析，打印中文报告并写出 JSON
python3 -m edgework analyze --json-out out/analysis.json

# 直接从 feed.py 回放读口续读消息后分析（先 python3 feed.py serve）
python3 -m edgework analyze --from-http http://127.0.0.1:9065

# 持续按 cursor 轮询读口，有新消息就重算并刷新 out/watch-analysis.json
python3 -m edgework watch --from-http http://127.0.0.1:9065 --interval 2

# 启动 HTTP 分析读口（默认 9066）
python3 -m edgework serve --port 9066

# 新季台账查看 / 结转
python3 -m edgework season show
python3 -m edgework season carryover \
  --from fixtures/season_2027.json --to state/season_2028.json --season-id 2028-spring

# 一键自检 + 演练
./demo.sh
```

HTTP 分析读口端点：`/health`、`/observations`（与 feed.py 同契约）、`/outbox`（202）、
`/analysis`（完整报告）、`/coverage`（覆盖分级）、`/dispatch`（持有区与调度决策）、
`/handovers`（交验对账与签条追溯链）、`/season`（新季台账）。

### 领域规则与实现位置

| 要求 | 实现 |
| --- | --- |
| 每次作业关联车、机具、挂接代次、实际下放状态、轮迹 | `edgework/reconstruct.py` 的 `GenerationRun`；trace 即中线轮迹段，lower/readback 决定下放状态 |
| 误差界下只有确定位于幅宽记录段内才算覆盖，边缘单列 | `edgework/coverage.py`：收缩核 `[a+e,b-e]` 为确定覆盖，两端边带为 `edge_possible` |
| 晚到的旧代次下放回执不得给换挂后的机具追加覆盖 | 消息自带代次号，只归入 `(车,代次)` 链；`scoping_audit` 与 warnings 显式记录 cursor=8 隔离 |
| 换挂后实际幅宽/边缘不同 | 幅宽、最小转向尺度按代次对应机具从 `site.json`/`config/edge.json` 取（rice 4m/3m，veg 2m/2m） |
| 窄畦补作前核对入口转向能否避开留种带 | `edgework/geometry.py::check_maneuver`：作业漂移包络 + 入口转向包络（`turn + width/2 + e + margin`）逐段核对 protected |
| 已收讫但起止未查清的旧计划形成持有区 | `edgework/dispatch.py::build_holds`：`issued` 的 S1 无显式关联证据即 `received_unresolved`，作业/转向包络重叠即阻断；几何相似 trace 只列 `possible_evidence` |
| 独立入口完成的部分不必等整片查清 | V3 经 south 的 [13,16] 证据链（request 11 / trace 14 / lower 15 / checked 16）判 `verified_close` |
| 交接面积按实际进地证据查明 | `edgework/handover.py`：请求—轨迹—下放—交验拼证据链，面积按关联机具幅宽核算，结论 verified/partial/unsupported |
| 返工前已签区间可追溯 | `HandoverLedger` 追加式签条 + `revision_of/superseded_by` 链；季节种子含返工前签条 `SIGN-2026-PRE-01 [6,8]` |
| 接续新一季保留畦、入地许可、设备状态、交验请求 | `edgework/season.py` + `fixtures/season_2027.json`，`season carryover` 结转并把 unknown 读回设备置为待核查 |

### 本次合成班次的结论摘要

- V1 晨班 rice 代次1（cursor 1-3，lower cursor 2/8）：确定覆盖 `[2.4,7.6]`，
  边缘 `[2,2.4]`、`[7.6,8]`；cursor=8 的 lower 属旧代次1，已隔离，不确认下午 veg 代次2。
- V1 下午 veg 代次2（attach cursor 5，trace cursor 9 `[6,9]` e=0.7，A2 读回 unknown）：
  无本代次下放回执，整段列为 `provisional_unconfirmed`；其名义端 x=9 与留种带 `[9,11]` 相接。
- 旧计划 S1 `[2,6]`（cursor 4 issued）收讫但无显式起止关联 → 持有区。
- V2/north 请求窄畦 `[7,9]`（cursor 10）：保守机动包络（e=0.5、余量 0.2、veg 转向 2/幅宽 2）
  与留种带安全膨胀区在 `[8.8,9.6]` 相交，且入口转向包络触及 S1 膨胀区 → 原区间 `blocked`；
  引擎给出当前误差下可保证不侵带的约束段 `[7,8.3]`。
- V3/south `[13,16]`（cursor 11/14/15/16）：证据闭合，交验 `SIGN-0016` 判 verified，
  证据面积 12 ㎡（确定保证 11.2 ㎡），独立闭环。

完整数值见 `out/analysis.json`（运行命令后生成）与 `EDGE_REPORT.md`。

## 测试

```bash
python3 -m unittest -v          # 34 个测试：区间/覆盖/代次隔离/几何/调度/交验/季节/HTTP/CLI/watch
```

测试全部使用标准库 `unittest`，HTTP 用例在回环端口 0 上启动真实服务，不依赖外部网络。
