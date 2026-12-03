"""powerfleet —— 本地模拟机群的电源维护工具。

模块划分
--------
model       机型延迟剖面、主机 / 故障域 / 场景数据结构
simulator   离散时间机群世界：OS 关机回执通道与 BMC 带外状态通道，
            支持机型相关延迟、事件乱序、报告滞后、BMC 断线 / 抖动、关机悬挂
diagnose    执行下一步前的状态识别：
            PROC_EXITED_POWER_ON / REPORT_LAG / DISCONNECTED / CONFIRMED_OFF ...
policies    两种推进策略：按主机回执 (host_receipt) 与按故障域核对 (domain_reconcile)
engine      仿真运行循环 + 维护时长 / 误操作窗口等指标计算
experiment  场景矩阵与多随机种子对比
charts      零依赖手写 SVG 图表
report      Markdown 对比报告
cli         命令行入口：demo / diagnose / run / compare / scenarios
"""

__version__ = "1.0.0"
