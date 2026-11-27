import {describe,it,expect} from 'vitest';
import {renderToStaticMarkup} from 'react-dom/server';
import DeliveryDownloads,{printNotice} from './DeliveryDownloads';

it('显示独立的带支撑文件按钮，并在证据缺失时禁用',()=>{
  const render=(available:boolean)=>renderToStaticMarkup(<DeliveryDownloads busy={false}
    stlAvailable supportAvailable={available} onGLB={()=>{}} onSTL={()=>{}} onSupportedSTL={()=>{}}/>);
  expect(render(true)).toContain('<button>下载带支撑STL</button>');
  expect(render(false)).toContain('<button disabled="">下载带支撑STL</button>');
});

describe('同版本文件交付和打印状态',()=>{
  it('GLB和STL分别提供按钮，渲染本身不下载',()=>{
    let calls=0;
    const html=renderToStaticMarkup(<DeliveryDownloads busy={false} stlAvailable={true} onGLB={()=>calls++} onSTL={()=>calls++}/>);
    expect(html).toContain('下载GLB');expect(html).toContain('下载模型STL');expect(calls).toBe(0);
    expect(html).not.toContain('disabled');
  });
  it('历史无单位原件或旧服务不能静默导出错误尺度',()=>{
    const html=renderToStaticMarkup(<DeliveryDownloads busy={false} stlAvailable={false} onGLB={()=>{}} onSTL={()=>{}}/>);
    expect(html).toMatch(/disabled[^>]*>下载模型STL/);
  });
  it('失败检查不阻止查看建模结果',()=>{
    expect(printNotice('failed',[])).toContain('可以预览和下载当前模型');
    expect(printNotice('not_run',[])).toContain('可以预览和下载当前模型');
  });
  it('failed和not_run突出显示，不能因任务succeeded写成可打印',()=>{
    expect(printNotice('failed',[{name:'boundary_edges',status:'fail'},{name:'wall_thickness',status:'not_run'}]))
      .toContain('打印检查未通过');
    expect(printNotice('failed',[{name:'boundary_edges',status:'fail'}])).toContain('边界边');
    expect(printNotice('not_run',[])).toContain('未完整执行');
    expect(printNotice('passed',[])).toContain('尚未实物打印');
  });
});
