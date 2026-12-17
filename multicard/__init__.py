"""MinerU 多卡控制器（70 多 GPU 节点）。

复用 71 的 MinerU 容器与 sleep/wake 控制面：
- 从中心拉取本服务器 OCR 域允许的物理 GPU 列表；
- 每个 GPU 预创建独立 MinerU 容器，控制器按需向中心申请单卡租约；
- 租约内调 /control/load 唤醒模型并转发请求，空闲后 /control/unload + 释放该卡租约。
"""

__version__ = "0.1.0"
