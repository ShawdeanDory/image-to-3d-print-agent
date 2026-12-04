# 花架Creality修复与K2切片

## AI先看缺陷

固定输入为第4轮150mm花架STL，源文件及修复输出摘要见[精简证据](evidence/rack-creality-fix-20261204/result.json)。先把同一版本的几何复检和已完成的PrusaSlicer切片摘要发给DeepSeek Flash。调用执行1次，477个输入token和116个输出token。AI指出，日志只有1条外壁方向错误，缺少具体坐标，Creality整件修复可能改变底面或格孔，返回停止建议。随后按用户明确指定的Creality试验执行隔离候选。AI请求只包含数值与文本摘要。

## Creality修复与几何复检

Windows本机Creality Print 7.3 build 6461右键执行“修复模型”，界面显示通过Windows服务进行整件修复，随后导出一个新STL。固定上游Windows实现调用Printing3DModel.RepairAsync。该入口未提供针对缺陷坐标、选区或壁厚目标的控制。保留原STL和Creality原始导出。导出坐标比原件平移约130、130、75.126mm，检查副本仅逆移坐标，保留三角顺序和面数，用41215个原顶点抽样核对，最近距离90分位为0.00250mm。[Creality Windows修复源码](https://github.com/CrealityOfficial/CrealityPrint/blob/eda82ef85191031f8ac3b6c420b660460ecd7d41/src/slic3r/Utils/FixModelByWin10.cpp)

| 指标 | 第4轮 | Creality修复后 |
| --- | ---: | ---: |
| 三角面 | 1,425,876 | 1,427,652 |
| 正视IoU，参照第4轮 | 100% | 99.974% |
| 侧视IoU，参照第4轮 | 100% | 99.985% |
| 32处格孔保护 | 32/32 | 32/32 |
| 贴床接触面IoU，要求至少99.5% | 100% | 99.389% |
| 接触面积 | 1339.83mm² | 1332.32mm² |
| 壳体／边界边／非流形边 | 1／0／0 | 1／0／0 |
| 非流形顶点 | 0 | 227 |
| 自交命中面 | 255 | 446 |
| 薄壁命中面积，阈值0.5mm | 35,239.34mm² | 35,260.08mm² |
| PrusaSlicer同配置外壁方向错误 | 1 | 1 |

对原始花架的正／侧视IoU分别为99.972%／99.985%，格孔保护同样通过。相对第4轮，距底0.1、0.4、1.0、2.0mm的四个截面发生变化，最大新增缺料连通斑块为0.18mm²。薄壁面积是命中检查的三角面面积，实际走线以切片证据核对。固定Blender4.5.14的CPU复检完成，修复入口与STL导出的各自影响未单独隔离。

## 学校K2切片

Creality Print使用与学校机型匹配的自带Creality K2 0.4mm喷嘴、CR-PLA、0.20mm Standard预设并开启自动支撑。两次命令均为本机离线切片。K2实机耗材与喷嘴待现场核对。

| 切片输出 | 第4轮 | Creality修复后 |
| --- | ---: | ---: |
| G-code导出 | 完成 | 完成 |
| 本体层数／具外壁走线层数 | 751／751 | 751／751 |
| 本体层间缺口超过0.201mm | 0 | 0 |
| K2日志记录的外壁方向错误 | 0 | 0 |
| K2日志中的ZFiller裁剪信息 | 2 | 0 |
| 自动支撑挤出指令数 | 594,372 | 596,528 |
| 切片预估时间 | 19h 0m 36s | 19h 5m 20s |
| 切片预估PLA | 205.37g | 205.66g |

K2完成带支撑G-code，两个版本在K2日志中均未出现该方向错误字样。用原来的PrusaSlicer2.9.6配置复核同一候选，方向错误为1→1，首层本体覆盖率为99.795%→99.813%。K2的层级统计说明连续层具备走线，各路径的局部强度仍由几何和打印验证判定。

## 处置与复现

贴床面低于既有门槛，新增227个非流形顶点，同一PrusaSlicer方向错误仍在。拒收Creality候选，保留第4轮诊断件。两版G-code用于对照，当前两版均不建议直接在学校K2上打印。实机打印未执行，人工复核待确认。

本机隔离目录为`runs/rack-creality-fix-20261204/`。主要复现步骤为Creality导入源STL→修复模型→导出STL，`align-export.py`只处理导出位置，`check_candidate.py`与`check_floor_sections.py`完成几何检查，`compare-round04.py`与`compare-floor-round04.py`做同版配对，`slice-k2.ps1 -InputStl <STL> -OutputFolder <输出目录>`用Creality Print CLI完成K2对照，`assess-k2.py`回读G-code。PrusaSlicer用既有`fixtures/p0/demo_fdm_pla.ini`和`--support-material --center 110,110 --export-gcode`运行。没有开启云端GPU、重新生成模型或修改网页工作流。
