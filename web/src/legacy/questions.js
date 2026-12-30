// Question cards for structured questions asked by the model.

var dismissedQuestionBySession;
const answeredDesktopQuestionKeys=new Set();
// A list or questions response already in flight may still contain a resolved question.
const answeredQuestionAtByKey=new Map(),ANSWERED_QUESTION_TTL_MS=30000;

function questionKey(sessionId,groupId){
  const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
  return scope+sessionId+':'+groupId
}

function isDesktopQuestionAnswered(sessionId,groupId){
  if(!sessionId||!groupId)return false;
  return answeredDesktopQuestionKeys.has(questionKey(sessionId,groupId))
}

function isQuestionAnsweredLocally(sessionId,groupId,{confirmedOnly=false}={}){
  if(!sessionId||!groupId)return false;
  if(isDesktopQuestionAnswered(sessionId,groupId))return true;
  const key=questionKey(sessionId,groupId),answeredAt=answeredQuestionAtByKey.get(key);
  if(!confirmedOnly&&typeof questionSends!=='undefined'){
    const submission=questionSends.get(key);
    if(submission?.state==='sending'||submission?.state==='sent'&&submission.until>Date.now())return true
  }
  if(answeredAt===undefined)return false;
  if(Date.now()-answeredAt<ANSWERED_QUESTION_TTL_MS)return true;
  answeredQuestionAtByKey.delete(key);
  return false
}

function rememberAnsweredQuestion(sessionId,groupId){
  const key=questionKey(sessionId,groupId);
  if(String(groupId).startsWith('desktop-')){
    answeredDesktopQuestionKeys.add(key);
    return
  }
  const now=Date.now();
  for(const [oldKey,answeredAt] of answeredQuestionAtByKey){
    if(now-answeredAt>=ANSWERED_QUESTION_TTL_MS)answeredQuestionAtByKey.delete(oldKey)
  }
  answeredQuestionAtByKey.set(key,now)
}

function pruneAnsweredQuestionsFromTask(task){
  if(!task)return false;
  const id=task.session_id,pending=task.pending_questions;
  let changed=false;
  if(Array.isArray(pending)){
    const remaining=pending.filter(g=>!isQuestionAnsweredLocally(id,g?.id,{confirmedOnly:true}));
    if(remaining.length!==pending.length){
      changed=true;
      if(remaining.length)task.pending_questions=remaining;
      else{
        delete task.pending_questions;
        delete task.questions_connected
      }
    }
  }
  if(!task.pending_questions?.length&&task.awaiting==='question'&&isQuestionAnsweredLocally(id,task.awaiting_ticket,{confirmedOnly:true})){
    delete task.awaiting;
    delete task.awaiting_ticket;
    delete task.awaiting_deadline;
    delete task.needs_input;
    return true
  }
  return changed
}

function hydratePendingQuestionsFromTask(id,task,{fromListRefresh=false}={}){
  if(!id||selected!==id||(typeof isShareGuest==='function'&&isShareGuest())||
    (typeof tasksHydratedFromCache==='boolean'&&tasksHydratedFromCache))return false;
  if(!Array.isArray(task?.pending_questions))return false;
  const pending=task.pending_questions.filter(g=>g&&!isQuestionAnsweredLocally(id,g.id));
  if(!pending.length)return false;
  const connected=task.questions_connected!==false;
  if(!fromListRefresh||questionConnected!==connected){
    $('question-notice').textContent=connected?'':'问题连接暂不可用，已保留填写内容；连接恢复后可提交'
  }
  questionConnected=connected;
  questionGroups=pending;
  renderQuestions();
  return true
}

function questionGroupKey(groups){
  return Array.isArray(groups)&&groups.length?groups.map(g=>String(g?.id||'')).join('|'):''
}

function isQuestionDismissed(){
  const key=questionGroupKey(questionGroups);
  return !!(selected&&key&&(dismissedQuestionBySession||=new Map()).get(questionKey(selected,''))===key)
}

function dismissQuestionPanel(){
  const key=questionGroupKey(questionGroups);
  if(!selected||!key)return;
  (dismissedQuestionBySession||=new Map()).set(questionKey(selected,''),key);
  renderQuestions()
}

function reopenQuestionPanel(){
  if(selected)(dismissedQuestionBySession||=new Map()).delete(questionKey(selected,''));
  renderQuestions()
}

function renderQuestions({preserveDismissal=false}={}){
  const hasQuestions=questionGroups.length>0;
  if(!hasQuestions&&selected&&!preserveDismissal)(dismissedQuestionBySession||=new Map()).delete(questionKey(selected,''));
  const isDismissed=hasQuestions&&isQuestionDismissed();
  const panel=$('question-panel');
  if(panel)panel.hidden=!hasQuestions||isDismissed;
  if(typeof syncQuestionReopenButton==='function'){
    const currentTask=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(t=>t.session_id===selected):null;
    syncQuestionReopenButton(currentTask)
  }else{
    const reopenBtn=$('reopen-question-btn');
    if(reopenBtn){
      reopenBtn.hidden=!isDismissed;
      if(isDismissed){
        reopenBtn.dataset.mode='reopen';
        const totalQ=questionGroups.reduce((sum,g)=>sum+(Array.isArray(g?.questions)?g.questions.length:0),0);
        reopenBtn.textContent='展开待回答问题'+(totalQ>1?' ('+totalQ+')':'')
      }else delete reopenBtn.dataset.mode
    }
  }
  const hasReadOnlyDesktop=questionGroups.some(g=>g?.desktop_only===true&&g?.can_continue_from_board!==true);
  const signatureFor=()=>JSON.stringify([selected,questionGroups,questionConnected,hasReadOnlyDesktop&&!$('open-app')?.hidden,isDismissed,questionGroups.map(g=>questionSends.get(questionKey(selected,g.id))?.state)]);
  const signature=signatureFor();
  if(signature===questionSignature)return;
  questionSignature=signature;
  const forms=$('question-forms');
  forms.replaceChildren();
  renderComposer(tasks.find(task=>task.session_id===selected));
  if(hasReadOnlyDesktop)questionSignature=signatureFor();
  const allDesktopOnly=questionGroups.length>0&&questionGroups.every(g=>g?.desktop_only===true&&g?.can_continue_from_board!==true);
  const titleEl=$('question-title');
  if(titleEl&&questionGroups.length){
    const firstKind=questionGroups[0]?.kind;
    const titleHost=firstKind==='antigravity'?'Antigravity':firstKind==='claude'?'Claude App':'App';
    if(allDesktopOnly)titleEl.textContent=titleHost+' 正在桌面端等待你的回答';
    else if(questionGroups.some(g=>g?.desktop_only===true&&g?.can_continue_from_board===true))titleEl.textContent='可直接在看板回答';
    else if(typeof providerName==='function')titleEl.textContent=providerName(tasks.find(task=>task.session_id===selected)?.provider)+' 正在等待你的回答'
  }
  for(const group of questionGroups){
    const id=selected;
    const hostLabel=group.kind==='antigravity'?'Antigravity':group.kind==='claude'?'Claude App':'App';
    const readOnlyDesktop=group.desktop_only===true&&group.can_continue_from_board!==true;
    const continueFromDesktop=group.desktop_only===true&&group.can_continue_from_board===true;
    const form=document.createElement('form'),sendKey=questionKey(id,group.id),sending=questionSends.get(sendKey);
    const retry=sending?.state==='uncertain';
    form.dataset.questionId=group.id;
    if(readOnlyDesktop)form.dataset.desktopOnly='true';
    for(const question of group.questions){
      const multi=!!question.multi;
      const field=document.createElement('fieldset'),legend=document.createElement('legend');
      legend.textContent=question.question;
      field.append(legend);
      const draftKey=sendKey+':'+question.id,draft=questionDrafts.get(draftKey)||{option:'',options:[],custom:''};
      if(!Array.isArray(draft.options))draft.options=[];
      if(!readOnlyDesktop)questionDrafts.set(draftKey,draft);
      const isOtherOption=opt=>typeof opt==='object'&&!!opt&&(opt.isOther===true||opt.is_other===true);
      const otherOpt=question.options.find(isOtherOption);
      const otherValue=otherOpt?(typeof otherOpt==='string'?otherOpt:otherOpt.label):'';
      let otherInput=null,custom=null,syncOtherHighlight=()=>{};
      if(!readOnlyDesktop){
        custom=document.createElement(question.secret?'input':'textarea');
        if(question.secret)custom.type='password';else custom.rows=2;
        custom.placeholder=multi?'补充其他回答（可选，与上方已勾选项一并提交）':(otherValue||question.isOther||question.is_other?'请输入自定义回答（选「其他」时必填）':'自定义回答');
        custom.setAttribute('aria-label','自定义回答：'+question.question);
        custom.maxLength=4000;
        custom.value=draft.custom;
        custom.disabled=!!sending||!questionConnected;
        syncOtherHighlight=()=>{
          const active=multi?Boolean(otherValue&&draft.options.includes(otherValue)):Boolean((otherValue&&draft.option===otherValue)||draft.custom);
          custom.classList?.toggle?.('question-custom-active',active)
        };
      }
      for(const [index,option] of question.options.entries()){
        const value=typeof option==='string'?option:option.label,label=document.createElement('label');
        const isOther=!readOnlyDesktop&&isOtherOption(option);
        label.className='question-option'+(isOther?' question-option-other':'');
        const input=document.createElement('input');
        input.type=multi?'checkbox':'radio';
        input.name=question.id;
        input.value=value;
        if(isOther){
          input.dataset.isOther='true';
          otherInput=input
        }
        input.checked=!readOnlyDesktop&&(multi?draft.options.includes(value):(isOther?(draft.option===value||(!!draft.custom&&!draft.option)):(draft.option===value&&!draft.custom)));
        input.disabled=readOnlyDesktop||!!sending||!questionConnected;
        const text=document.createElement('span');
        text.textContent=value;
        if(typeof option==='object'&&option.description){
          const small=document.createElement('small');
          small.textContent=option.description;
          text.append(small)
        }
        if(!readOnlyDesktop){
          input.addEventListener('change',()=>{
            if(multi){
              const at=draft.options.indexOf(value);
              if(input.checked&&at<0)draft.options.push(value);else if(!input.checked&&at>=0)draft.options.splice(at,1);
              if(isOther&&input.checked)custom?.focus?.()
            }else if(isOther){
              draft.option=value;
              custom?.focus?.()
            }else{
              draft.option=value;
              draft.custom='';
              if(custom)custom.value=''
            }
            syncOtherHighlight()
          })
        }
        label.append(input,text);
        field.append(label)
      }
      if(!readOnlyDesktop&&custom){
        custom.addEventListener('input',()=>{
          draft.custom=custom.value;
          if(!multi&&custom.value){
            if(otherInput){
              draft.option=otherValue;
              for(const radio of field.querySelectorAll('input[type=radio]'))radio.checked=(radio===otherInput)
            }else{
              for(const radio of field.querySelectorAll('input[type=radio]'))radio.checked=false
            }
          }
          syncOtherHighlight()
        });
        syncOtherHighlight();
        field.append(custom)
      }
      form.append(field)
    }
    const deadlineMs=Number(group.autoResolutionMs||group.auto_resolution_ms||0);
    const expiresAt=Number(group.expires_at||group.deadline_at||0);
    if(deadlineMs>0||expiresAt>0){
      const dl=document.createElement('div');
      dl.className='question-deadline';
      if(deadlineMs>0){
        const secs=Math.max(1,Math.round(deadlineMs/1000));
        dl.textContent='提示：该问题设有自动超时处理（约 '+(secs>=60?Math.round(secs/60)+' 分钟':secs+' 秒')+'），请及时提交回答。'
      }else{
        const leftSecs=Math.max(0,Math.round(expiresAt-Date.now()/1000));
        dl.textContent=leftSecs>0?'提示：请在约 '+(leftSecs>=60?Math.ceil(leftSecs/60)+' 分钟':leftSecs+' 秒')+' 内提交回答。':'提示：该问题可能已接近超时，请尽快提交或查看宿主窗口。'
      }
      form.append(dl)
    }
    if(readOnlyDesktop){
      const notice=document.createElement('div');
      notice.className='question-notice';
      notice.textContent='该提问已进入 '+hostLabel+' 桌面端原窗口等待点击确认；在桌面端选择后看板会自动同步继续。';
      form.append(notice);
      const locationLines=[];
      if(group.app_title)locationLines.push('App 内标题：'+group.app_title);
      if(group.native_session_id)locationLines.push('底层会话 ID：'+group.native_session_id);
      if(group.app_archived===true)locationLines.push('该子会话此前已自动归档；若侧边栏未显示请先查看已归档列表，App 恢复在线后将自动取消隐藏。');
      if(locationLines.length){
        const locationInfo=document.createElement('div');
        locationInfo.className='question-notice question-app-location';
        for(const line of locationLines){
          const detail=document.createElement('div');
          detail.textContent=line;
          locationInfo.append(detail)
        }
        form.append(locationInfo)
      }
      if(!$('open-app')?.hidden){
        const openBtn=document.createElement('button');
        openBtn.type='button';
        openBtn.className='question-submit';
        openBtn.textContent='在 '+hostLabel+' 中打开并作答';
        openBtn.addEventListener('click',()=>$('open-app')?.click?.());
        form.append(openBtn)
      }
    }else{
      const submit=document.createElement('button');
      submit.type='submit';
      submit.className='question-submit';
      submit.disabled=!!sending&&!retry||!questionConnected;
      submit.textContent=retry?'重试提交答案':sending?.state==='sending'?'提交中…':sending?('已提交 · 等待 '+hostLabel+' 同步'):'提交答案并继续';
      const notice=document.createElement('div');
      notice.className='question-notice';
      const continueViaApp=group.desktop_continue_mode==='app_direct'||group.desktop_continue_mode==='app_sidecar';
      if(sending?.notice)notice.textContent=sending.notice;
      else if(continueFromDesktop)notice.textContent=continueViaApp?'提交后看板会自动取消原桌面弹窗并在当前会话继续执行':'提交后看板会自动继承上下文在当前会话继续执行';
      form.append(submit,notice);
      form.addEventListener('submit',async event=>{
        event.preventDefault();
        if(selected!==id||questionKey(id,group.id)!==sendKey||isQuestionAnsweredLocally(id,group.id))return;
        const prior=questionSends.get(sendKey);
        if(prior&&prior.state!=='uncertain')return;
        const sameComputer=()=>questionKey(id,group.id)===sendKey;
        const stillSelected=()=>selected===id&&sameComputer();
        const answers={};
        if(!prior)for(const q of group.questions){
          const d=questionDrafts.get(sendKey+':'+q.id);
          const otherOpt=Array.isArray(q.options)?q.options.find(opt=>typeof opt==='object'&&!!opt&&(opt.isOther===true||opt.is_other===true)):null;
          const otherVal=otherOpt?(typeof otherOpt==='string'?otherOpt:otherOpt.label):'';
          const customTrim=String(d?.custom||'').trim();
          let answer='';
          if(q.multi){
            const chosen=Array.isArray(d?.options)?d.options:[];
            if(otherVal&&chosen.includes(otherVal)&&!customTrim){
              notice.textContent='选择「'+otherVal+'」时请填写自定义回答';
              return
            }
            const filtered=otherVal&&customTrim?chosen.filter(x=>x!==otherVal):chosen;
            answer=[...filtered,...(customTrim?[customTrim]:[])].join('、')
          }else{
            if(otherVal&&d?.option===otherVal&&!customTrim){
              notice.textContent='选择「'+otherVal+'」时请填写自定义回答';
              return
            }
            answer=(customTrim||(d?.option===otherVal?'':d?.option)||'').trim()
          }
          if(!answer){notice.textContent='请回答每个问题，也可以填写自定义回答';return}
          answers[q.id]=answer
        }
        const payload=prior?.payload||{question_id:group.id,turn_id:group.turn_id,answers,client_request_id:newRequestId()};
        const attempt={state:'sending',payload};
        questionSends.set(sendKey,attempt);
        const groupIndex=questionGroups.findIndex(g=>g?.id===group.id);
        questionGroups=questionGroups.filter(g=>g?.id!==group.id);
        renderQuestions();
        let uncertain=true;
        try{
          const response=await fetch('/api/sessions/'+id+'/questions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
          uncertain=response.ok||!response.status||response.status>=500;
          const data=await readJson(response);
          if(!response.ok){
            uncertain=!!data.uncertain||response.status>=500;
            const error=Error(data.error||'答案提交失败');
            error.status=response.status;
            error.stale=data?.stale===true;
            throw error
          }
          const resolved=data.resolved===true;
          if(resolved){
            if(sameComputer())rememberAnsweredQuestion(id,group.id);
            else answeredQuestionAtByKey.set(sendKey,Date.now());
            questionSends.delete(sendKey);
            for(const q of group.questions)questionDrafts.delete(sendKey+':'+q.id);
            if(sameComputer()&&pruneAnsweredQuestionsFromTask(tasks.find(t=>t.session_id===id))&&typeof renderList==='function')renderList()
          }else{
            attempt.state='sent';
            attempt.until=Date.now()+ANSWERED_QUESTION_TTL_MS;
            if(typeof setTimeout==='function')setTimeout(()=>{
              if(questionSends.get(sendKey)!==attempt)return;
              attempt.state='uncertain';
              attempt.notice='提交结果待核对，可用原提交重试';
              if(stillSelected())void refreshQuestions({force:true})
            },ANSWERED_QUESTION_TTL_MS)?.unref?.()
          }
          if(stillSelected()){
            $('question-notice').textContent=data.notice||'';
            if(typeof showTask==='function')showTask();
            void refreshQuestions({force:resolved});
            void refreshMessages();
            if(typeof refreshFollowup==='function')void refreshFollowup({force:true})
          }
        }catch(error){
          const errorMessage=error.message||'答案提交失败';
          const clearStaleQuestion=(message,refresh=true)=>{
            if(sameComputer())rememberAnsweredQuestion(id,group.id);
            else answeredQuestionAtByKey.set(sendKey,Date.now());
            questionSends.delete(sendKey);
            for(const q of group.questions)questionDrafts.delete(sendKey+':'+q.id);
            if(sameComputer()&&pruneAnsweredQuestionsFromTask(tasks.find(t=>t.session_id===id))&&typeof renderList==='function')renderList();
            if(stillSelected()){
              questionGroups=questionGroups.filter(g=>g?.id!==group.id);
              if(refresh&&typeof refreshQuestions==='function')void refreshQuestions({force:true,bypassBroker:true});
              void refreshMessages();
              if(typeof showTask==='function')showTask();
              questionSignature='';
              renderQuestions()
            }
            if(globalThis.Tatai?.toast?.show)globalThis.Tatai.toast.show(message);
            else if(stillSelected())$('question-notice').textContent=message;
            else if(typeof showListNotice==='function')showListNotice(message)
          };
          if(!uncertain&&error?.stale===true){
            clearStaleQuestion(errorMessage||'该问题已回答或已过期，已为你同步最新状态');
            return
          }
          if(!uncertain&&error?.status===409&&stillSelected()&&typeof refreshQuestions==='function'){
            let live=null;
            try{live=await refreshQuestions({force:true,bypassBroker:true})}catch{}
            if(stillSelected()&&live?.connected===true&&Array.isArray(live.pending)&&!live.pending.some(g=>g?.id===group.id)){
              clearStaleQuestion('该问题已回答或已过期，已为你同步最新状态',false);
              return
            }
          }
          if(uncertain){
            attempt.state='uncertain';
            attempt.notice='提交结果待核对，可用原答案重试。'+errorMessage
          }else questionSends.delete(sendKey);
          if(stillSelected()){
            if(!questionGroups.some(g=>g?.id===group.id)){
              questionGroups.splice(Math.max(0,groupIndex),0,group)
            }
            questionSignature='';
            renderQuestions();
            $('question-notice').textContent=errorMessage
          }
          if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(errorMessage,'error');
          else if(!stillSelected()&&typeof showListNotice==='function')showListNotice(errorMessage)
        }
      })
    }
    forms.append(form)
  }
  if(selected&&typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.()
}
