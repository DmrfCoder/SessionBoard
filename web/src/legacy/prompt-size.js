// Growing the prompt box with its content.

let promptMeasureSignature='';
let promptMeasureMirror=null;

const PROMPT_MIRROR_STYLE_KEYS=[
  'paddingTop','paddingRight','paddingBottom','paddingLeft',
  'fontFamily','fontSize','fontWeight','fontStyle','fontVariant',
  'lineHeight','letterSpacing','wordSpacing','textIndent','textTransform',
  'tabSize','whiteSpace','wordBreak','overflowWrap','direction'
];

function getPromptMeasureMirror(input){
  const doc=input?.ownerDocument||(typeof document!=='undefined'?document:null);
  const body=doc?.body;
  if(!doc||typeof doc.createElement!=='function'||!body||typeof body.appendChild!=='function')return null;
  if(promptMeasureMirror&&promptMeasureMirror.ownerDocument===doc&&promptMeasureMirror.isConnected!==false){
    return promptMeasureMirror;
  }
  const mirror=doc.createElement('textarea');
  mirror.setAttribute?.('aria-hidden','true');
  mirror.tabIndex=-1;
  mirror.readOnly=true;
  mirror.rows=1;
  if(mirror.dataset)mirror.dataset.promptMeasureMirror='1';
  const s=mirror.style;
  s.position='fixed';
  s.top='-9999px';
  s.left='-9999px';
  s.visibility='hidden';
  s.pointerEvents='none';
  s.zIndex='-1';
  s.overflow='hidden';
  s.resize='none';
  s.minHeight='0';
  s.maxHeight='none';
  s.height='0px';
  s.border='0';
  s.margin='0';
  s.boxSizing='border-box';
  body.appendChild(mirror);
  promptMeasureMirror=mirror;
  return mirror;
}

function measurePromptScrollHeight(input,style,measureWidth){
  const mirror=getPromptMeasureMirror(input);
  if(!mirror)return null;
  const s=mirror.style;
  s.width=measureWidth+'px';
  if(style.font)s.font=style.font;
  for(const key of PROMPT_MIRROR_STYLE_KEYS){
    const val=style[key];
    if(val!==undefined)s[key]=val;
  }
  s.height='0px';
  mirror.value=input.value||'';
  return mirror.scrollHeight;
}

function resizePrompt(){
  const input=$('prompt');
  if(!input)return;
  const scrollTop=input.scrollTop,atBottom=input.scrollHeight-input.clientHeight-scrollTop<4;
  const style=getComputedStyle(input),minHeight=parseFloat(style.minHeight)||38,maxHeight=parseFloat(style.maxHeight)||320;
  const hBorders=(parseFloat(style.borderLeftWidth)||0)+(parseFloat(style.borderRightWidth)||0);
  const rawOffsetWidth=Number.isFinite(input.offsetWidth)&&input.offsetWidth>0?input.offsetWidth-hBorders:0;
  const measureWidth=Math.max(input.clientWidth||0,rawOffsetWidth);
  if(measureWidth<=0)return;
  const signature=JSON.stringify([
    input.value,measureWidth,minHeight,maxHeight,
    style.font,style.fontFamily,style.fontSize,style.lineHeight,
    style.paddingTop,style.paddingRight,style.paddingBottom,style.paddingLeft
  ]);
  if(signature===promptMeasureSignature)return;
  promptMeasureSignature=signature;
  const borders=(parseFloat(style.borderTopWidth)||0)+(parseFloat(style.borderBottomWidth)||0);
  const mirrorHeight=measurePromptScrollHeight(input,style,measureWidth);
  if(mirrorHeight!==null){
    const nextHeight=Math.min(maxHeight,Math.max(minHeight,mirrorHeight+borders))+'px';
    if(input.style.height!==nextHeight){
      input.style.height=nextHeight;
      input.scrollTop=atBottom?input.scrollHeight:scrollTop;
      if(typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.();
    }
    return;
  }
  input.style.height='auto';
  input.style.height=Math.min(maxHeight,Math.max(minHeight,input.scrollHeight+borders))+'px';
  input.scrollTop=atBottom?input.scrollHeight:scrollTop;
}
