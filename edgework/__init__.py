"""轮作田机具换装的边缘作业服务。

模块入口：

* :mod:`edgework.service` —— 一键分析（班次 ndjson + 场地配置 + 季节台账）；
* :mod:`edgework.cli` —— 命令行 ``python3 -m edgework``；
* :mod:`edgework.httpapi` —— 本机 HTTP 分析读口；
* :mod:`edgework.feed_client` —— 从既有 ``feed.py`` 回放读口续读消息。
"""

__version__ = "1.0.0"
