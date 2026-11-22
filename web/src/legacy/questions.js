// Question cards for structured questions asked by the model.

function renderQuestions(){
  $('question-panel').hidden=!questionGroups.length;
  const signature=JSON.stringify([selected,questionGroups,questionConnected,questionGroups.map(g=>questionSends.get(selected+':'+g.id)?.state)]);
  if(signature===questionSignature)return;
  questionSignature=signature;
  const forms=$('question-forms');
  forms.replaceChildren();
  renderComposer(tasks.find(task=>task.session_id===selected));
  for(const group of questionGroups){
    const hostLabel=group.kind==='antigravity'?'Antigravity':group.kind==='claude'?'Claude App':'App';
    const form=document.createElement('form'),sendKey=selected+':'+group.id,sending=questionSends.get(sendKey);
    form.dataset.questionId=group.id;
    for(const question of group.questions){
      const multi=!!question.multi;
      const field=document.createElement('fieldset'),legend=document.createElement('legend');
      legend.textContent=question.question;
      field.append(legend);
      const draftKey=sendKey+':'+question.id,draft=questionDrafts.get(draftKey)||{option:'',options:[],custom:''};
      if(!Array.isArray(draft.options))draft.options=[];
      questionDrafts.set(draftKey,draft);
      for(const [index,option] of question.options.entries()){
        const value=typeof option==='string'?option:option.label,label=document.createElement('label');
        label.className='question-option';
        const input=document.createElement('input');
        input.type=multi?'checkbox':'radio';
        input.name=question.id;
        input.value=value;
        input.checked=multi?draft.options.includes(value):(draft.option===value&&!draft.custom);
        input.disabled=!!sending||!questionConnected;
        const text=document.createElement('span');
        text.textContent=value;
        if(typeof option==='object'&&option.description){
          const small=document.createElement('small');
          small.textContent=option.description;
          text.append(small)
        }
        input.addEventListener('change',()=>{
          if(multi){
            const at=draft.options.indexOf(value);
            if(input.checked&&at<0)draft.options.push(value);else if(!input.checked&&at>=0)draft.options.splice(at,1)
          }else{draft.option=value;draft.custom='';custom.value=''}
        });
        label.append(input,text);
        field.append(label);
      }
      const custom=document.createElement(question.secret?'input':'textarea');
      if(question.secret)custom.type='password';else custom.rows=2;
      custom.placeholder=multi?'补充其他回答（可选，与上方已勾选项一并提交）':'自定义回答';
      custom.setAttribute('aria-label','自定义回答：'+question.question);
      custom.maxLength=4000;
      custom.value=draft.custom;
      custom.disabled=!!sending||!questionConnected;
      custom.addEventListener('input',()=>{
        draft.custom=custom.value;
        if(!multi&&custom.value)for(const radio of field.querySelectorAll('input[type=radio]'))radio.checked=false
      });
      field.append(custom);
      form.append(field);
    }
    const submit=document.createElement('button');
    submit.type='submit';
    submit.className='question-submit';
    submit.disabled=!!sending||!questionConnected;
    submit.textContent=sending?.state==='sending'?'提交中…':sending?('已提交 · 等待 '+hostLabel+' 同步'):'提交答案并继续';
    const notice=document.createElement('div');
    notice.className='question-notice';
    notice.textContent=sending?.notice||'';
    form.append(submit,notice);
    form.addEventListener('submit',async event=>{
      event.preventDefault();
      const id=selected;
      if(questionSends.has(sendKey))return;
      const answers={};
      for(const q of group.questions){
        const d=questionDrafts.get(sendKey+':'+q.id);
        const answer=q.multi?[...(d?.options||[]),...(d?.custom?.trim()?[d.custom.trim()]:[])].join('、'):(d?.custom||d?.option||'').trim();
        if(!answer){notice.textContent='请回答每个问题，也可以填写自定义回答';return}
        answers[q.id]=answer
      }
      const payload={question_id:group.id,turn_id:group.turn_id,answers,client_request_id:newRequestId()};
      questionSends.set(sendKey,{state:'sending'});
      questionSignature='';
      renderQuestions();
      try{
        const response=await fetch('/api/sessions/'+id+'/questions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        const data=await readJson(response);
        if(!response.ok){
          if(!data.uncertain)questionSends.delete(sendKey);else questionSends.set(sendKey,{state:'uncertain',notice:data.error});
          throw Error(data.error||'答案提交失败')
        }
        questionSends.set(sendKey,{state:'sent',notice:data.notice});
        if(selected===id){
          $('question-notice').textContent=data.notice;
          await refreshQuestions();
          await refreshMessages()
        }
      }
      catch(error){
        if(questionSends.get(sendKey)?.state==='sending')questionSends.set(sendKey,{state:'uncertain',notice:'提交结果待核对，请先在 '+hostLabel+' 查看，避免重复提交'});
        if(selected===id){
          questionSignature='';
          renderQuestions();
          $('question-notice').textContent=error.message
        }
      }
    });
    forms.append(form);
  }
}
