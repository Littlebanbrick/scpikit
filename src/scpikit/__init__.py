"""scpikit —— 仪器驱动与数据链路

分层:

    transport/    一次 SCPI 会话:LAN raw socket / USB USBTMC / IEEE 488.2 块
    instruments/  仪器驱动;一类设备一个子目录,一个型号一个适配器文件
                    scope/  RIGOL MHO954 驱动、假示波器、探针、指令笔记
    waveform.py   与型号无关的波形数据结构
    features.py   测量特征提取(增益/带宽/噪声/失真/削顶)
    store.py      数据落盘(CSV.gz + manifest.jsonl)

设计约束(细节见 README 与 instruments/scope/scpi_notes.md):
    * 采样率与存储深度是显式参数,不随屏幕状态走,禁用 AUToscale
    * 时间轴一律回读 XINCrement/XORigin,禁止硬编码
    * 12 bit 波形按 WORD(16 bit)读取
    * 设置完必须回读校验,发现被覆盖立刻报错
    * 触发状态必须轮询,削顶/激励过弱必须判为无效
"""

__version__ = "0.1.0"
