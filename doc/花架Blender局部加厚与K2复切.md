# 花架Blender局部加厚与K2复切

## 输入与做法

本机Windows使用Blender4.5.14和Creality Print7.3.3。沿用第4轮150mm花架STL及同版双向射线证据。固定K2 0.4mm喷嘴、0.20mm Standard、CR-PLA及自动支撑。仅在两个目标邻域使用Blender的Manifold布尔并入渐缩补料，半轴取(0.52,2.65,1.15)mm和(0.57,2.95,1.20)mm。范围外使用原件三角面。原始STL保留。未启动云端GPU、重新生成或向打印机发送文件。Creality Print启动读取了本机显示设备的OpenGL信息，Blender几何运算与切片使用本机CPU。[Blender布尔修改器](https://docs.blender.org/manual/en/4.5/modeling/modifiers/generate/booleans.html)

## 两处走线证据

原先只按包围盒中心平移，错把四层都判为缺料。现在用10层外壁挤出与STL截面配准。原件与候选独立估计约178.7°的XY旋转及平移，拟合残差指标为0.027mm和0.026mm。表中宽度是在测点横向取得的**连续本体挤出宽度**，按0.04mm采样，计算时不加容差，也不计支撑挤出。接近挤出边缘时需结合配准精度判断。

| 目标位置XYZ（mm） | K2层高坐标 | 原件横向覆盖 | Blender横向覆盖 |
| --- | --- | --- | --- |
| (-59.036,13.141,13.448) | 13.4／13.6mm | 0／0.20mm | 1.04／1.00mm |
| (6.844,4.153,116.019) | 116.0／116.2mm | 0／0mm | 1.64／1.64mm |

候选四个测点都落在实际本体挤出内，距最近挤出边缘向内约0.12～0.18mm。两处的原截面连续几何宽度分别由0.27～0.31mm及0.025～0.068mm扩大到约1.03mm及2.62～2.64mm。后者在这一方向融合了邻接材料，宽度不同于设计的补料半轴。

## 保形与整件复检

第一版布尔使局部之外9个三角面换了连接关系，顶点位置一致。严格限域版复用了范围外的1,424,125条源STL三角面记录。严格版保持32个格孔，正侧视IoU为99.973%及100%，原底部2mm的顶点和三角面按0.0001mm精度对应。网格保持水密、法线一致及单壳。独立Blender复检仍有255个自交命中面，整件薄壁命中面积由35239.34mm²到35298.21mm²。K2输出751个本体层，外壁方向报错0条，仍有2条`ZFiller`提示。局部走线达标，整件未获打印复检通过或实物验证。

## 接入与复现

仓库的打印优先局部加厚改用`blender_manifold_wall_patch_v1`。同版双向射线确定中心与方向，每轮至多处理两处，保留原有格孔、外形、版本、独立复检与候选选择。没有可靠测点、候选接缝异常或超时则回退。仅在本机验证，线上未部署。本轮人工复核待完成。

本机隔离目录`runs/rack-blender-local-20261204/`保留完整输入、日志及候选。`blender_patch.py`以Blender后台执行样件参数，`retain_outside.py`保留原三角面，`check.py strict geometry|inspect|slice`调用项目检查与K2 CLI，`fit.py`分别对齐原件和候选，`aligned.py`回读真实走线。使用`integrated.py`核对接入的Blender入口，`equivalence.py`核对带方向三角面。接入入口产物的1,427,968个带方向三角面与完成K2切片的候选逐面一致。[结构化证据](evidence/rack-blender-local-20261204/result.json)

2026-12-05从独立暂存快照验证，默认加厚路径兼容仓库已有的Blender调用签名。执行`python -m pytest -q`，默认单元与契约测试68项通过。另执行`python -m pytest -q tests/geometry/test_blender_wall.py tests/geometry/test_local_thickening.py tests/geometry/test_print_structure.py tests/workflow/test_print_copy_delivery.py tests/geometry/test_print_native.py`，35项通过、12项因缺少原生工具或Linux检查配置跳过。同步核对了源STL、严格限域STL和配对G-code的SHA-256，以及报告内的证据链接。
