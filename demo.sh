#!/usr/bin/env bash
# 边缘作业服务一键自检与演练：跑全部测试 + 对合成班次生成分析报告。
# 仅依赖 Python 3.11 标准库。
set -euo pipefail
cd "$(dirname "$0")"

echo "== 1/3 单元测试（含 feed.py HTTP 读口契约） =="
python3 -m unittest -v

echo
echo "== 2/3 生成分析报告 out/analysis.json =="
python3 -m edgework analyze --json-out out/analysis.json | sed -n '1,200p'

echo
echo "== 3/3 新季结转演练（2027 -> 2028，写入 state/） =="
python3 -m edgework season carryover \
  --from fixtures/season_2027.json \
  --to state/season_2028.json \
  --season-id 2028-spring >/dev/null
echo "已生成 state/season_2028.json"
echo
echo "可选：启动 HTTP 分析读口：python3 -m edgework serve --port 9066"
echo "可选：回放读口：python3 feed.py serve --port 9065"
