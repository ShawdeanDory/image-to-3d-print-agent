export default function MaterialInfo({original=false,printCopy=false,monochrome=false}:{original?:boolean;printCopy?:boolean;monochrome?:boolean}){
  if(!original&&monochrome)return <section className="sheet"><h3>打印修复版外观</h3><p>当前交付GLB使用单色，原始贴图未转移到修复表面。STL仅保存打印几何。</p></section>;
  if(!original&&printCopy)return <section className="sheet"><h3>最终修复模型外观</h3><p>最终GLB与STL使用同一份已检查的修复几何。GLB将原贴图/PBR映射到修复表面，补洞和加厚位置的颜色为近似。STL仅保存打印几何。</p></section>;
  return <section className="sheet"><h3>模型外观</h3><p>{original?'当前显示重建生成的原始GLB，检查和定标记录属于后续处理副本。':'交付经过清理、毫米定标和复检的版本，保留已有UV、PBR材质及贴图，不重烘焙。新增补片没有原始纹理依据，报告会单独注明。'}补洞不保证修正所有结构或眼部外观；原始文件始终保留。</p></section>;
}
