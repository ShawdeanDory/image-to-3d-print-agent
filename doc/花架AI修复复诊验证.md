# 花架AI修复复诊验证

## 1.范围和输入

实验只使用150mm花架任务`f3686490`的同版终态文件，源版本为`m_948aadcf975c4cff826d0014`。这对文件由Agent对原图自动生成和修复，回放从它们的终态开始。对照固定源文件和配置，单独观察额外复诊对修复的影响。

初始依据来自[上轮花架实测](evidence/rack-local-patch-20261203/result.json)。复诊需要同版本的真实自交和切片方向错误。薄壁命中计数随同其他证据给模型参考，只有决定具体修复区域时才需要局部厚度与走线证据。本次允许的候选为局部松弛或局部切除补片，不进行整体加厚。

## 2.复现

使用同一AutoDL实例的Python3.11.17、MeshLib3.1.4.297以及既有Blender检查配置，演示切片使用Linux PrusaSlicer2.8.1及固定0.2mm支撑配置。源花架已在Windows PrusaSlicer2.9.6留下1条方向错误。Linux回放的前后比较另记。

在含`src`、`scripts/tools`、`locks`和`fixtures`的独立副本中，设置`PYTHONPATH=src`并使用既有本机库路径。配置的`llm`使用运营者已保存的DeepSeek凭据环境变量和`deepseek-flash`，设为40秒单请求。复诊只发送数值摘要。模型回复可选择一个登记工具或保留当前版本。

```bash
python scripts/tools/replay_repair_review.py \
  --config "$REPLAY_CONFIG" --profile config/printer-profile-wall05.json \
  --previous-evidence "$BASELINE_EVIDENCE" --stl "$SOURCE_STL" --glb "$SOURCE_GLB" \
  --output "$NEW_OUTPUT" --slicer "$PRUSA_SLICER" \
  --slice-settings fixtures/p0/demo_fdm_pla.ini --height 150
```

本机运行`python -m pytest tests -q`为367项通过、23项平台或原生工具条件跳过。聚焦命令`python -m pytest tests/workflow/test_llm.py tests/geometry/test_replay_print_patch.py tests/workflow/test_automatic_generation.py -q`为32项通过，包含HTTP测试替身、版本检查、已通过跳过AI和底面三角面删除检测。

## 3.真实花架结果

首次隔离部署缺检查锁文件，补齐后切片在180秒的G-code导出阶段超时。本轮最后将花架切片上限设为480秒，取得完整G-code。复检仍为1个壳体、313个自交命中面、556591个低于0.5mm的薄壁命中面。Linux切片有751层本体、5696段首层本体挤出，外壁方向错误仍为1条。机器报告中的`slicing.passed`表示G-code通过基本读回及层高检查，复诊接受候选还要求方向错误为0及整件几何检查通过。

DeepSeek`deepseek-flash`实际调用1次，317输入和75输出token，实付未核实。模型选择保留，依据是旧松弛没有减少自交，旧切除重补增加副壳并改变底面，以及三角面命中计数不足以定位可安全补料的部位。该建议未调用修补工具，原STL和GLB摘要一致。无新的可打印候选、不作生产发布，实际学校K2切片、实物和本轮人工复核待执行。[精简实测](evidence/rack-ai-review-20261203/result.json)

另用同一输入独立对照登记工具的扩大邻域松弛，固定2圈邻域与12次迭代。正视和侧视IoU均超过99.98%，32处格孔保留，但MeshLib自交碰撞对由553增至1677，底部2mm范围的三角面发生变化。按保护规则拒绝该候选，提前停止切片。此为工具对照，AI没有选择它。[工具实测](evidence/rack-ai-review-20261203/relaxation-control.json)
