// Growing the prompt box with its content.

let promptMeasureSignature='';

function resizePrompt(){
  const input=$('prompt'),scrollTop=input.scrollTop,atBottom=input.scrollHeight-input.clientHeight-scrollTop<4;
  const style=getComputedStyle(input),minHeight=parseFloat(style.minHeight)||72,maxHeight=parseFloat(style.maxHeight)||320;
  const signature=JSON.stringify([input.value,input.clientWidth,minHeight,maxHeight,style.font,style.lineHeight]);
  if(signature===promptMeasureSignature)return;
  promptMeasureSignature=signature;
  input.style.height='auto';
  const borders=(parseFloat(style.borderTopWidth)||0)+(parseFloat(style.borderBottomWidth)||0);
  input.style.height=Math.min(maxHeight,Math.max(minHeight,input.scrollHeight+borders))+'px';
  input.scrollTop=atBottom?input.scrollHeight:scrollTop;
}
