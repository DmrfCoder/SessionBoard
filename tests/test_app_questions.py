import copy
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from app_questions import QuestionService, QuestionError, pending_questions

QID=json.dumps(['request_user_input_async','call_1',0],separators=(',',':'))
def fixture():
    return {'cwd':'/tmp', 'requests':[], 'turnHistory':{'kind':'canonical','history':{'entitiesByKey':{
        'turn:t1':{'turnId':'t1','status':'inProgress','items':[{'type':'agentMessage','id':'call_1',
            'questions':[{'title':'选择方案','options':['A','B']}]}]}}}}}

def payload(answer='B'):
    return {'question_id':'call_1','turn_id':'t1','answers':{QID:answer},'client_request_id':'question-test-id'}

class Client:
    def __init__(self,state):self.state=state;self.calls=[];self.fail=False
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def snapshot(self,sid):return copy.deepcopy(self.state)
    def request(self,method,params):
        self.calls.append((method,params))
        if self.fail:raise QuestionError('连接中断')
        t=self.state['turnHistory']['history']['entitiesByKey']['turn:t1']
        if method=='thread-follower-steer-turn':
            t['items'].append({'type':'steeringUserMessage','status':'accepted','input':params['input']})
        else:self.state['requests']=[]
        return {'resultType':'success'}

class QuestionsTests(unittest.TestCase):
    def test_completed_questions_never_reappear(self):
        state=fixture();state['turnHistory']['history']['entitiesByKey']['turn:t1']['status']='completed'
        self.assertEqual(pending_questions(state),[])
    def test_pending_steer_does_not_count_as_accepted(self):
        state=fixture();t=state['turnHistory']['history']['entitiesByKey']['turn:t1']
        t['items'].append({'type':'steeringUserMessage','status':'pending','input':[{'type':'text','text':
            '<send_user_message_question_reply>'+json.dumps([{'questionItemId':QID}])+'</send_user_message_question_reply>'}]})
        self.assertEqual(len(pending_questions(state)),1)
        t['items'][-1]['status']='accepted';self.assertEqual(pending_questions(state),[])
    def test_native_answer_uses_user_steer_and_restore_context(self):
        c=Client(fixture());svc=QuestionService(lambda:c);r=svc.answer('s1',payload('自定义文字'))
        self.assertTrue(r['resolved']);method,params=c.calls[0]
        self.assertEqual(method,'thread-follower-steer-turn')
        self.assertNotIn('toolOutput',params)
        text=params['input'][0]['text'];self.assertIn('自定义文字',text)
        self.assertEqual(params['restoreMessage']['context']['prompt'],text)
        self.assertTrue(params['restoreMessage']['requiresExistingOwner'])
    def test_duplicate_submit_is_not_sent_again(self):
        c=Client(fixture());svc=QuestionService(lambda:c)
        self.assertEqual(svc.answer('s1',payload()),svc.answer('s1',payload()))
        self.assertEqual(len(c.calls),1)
        with self.assertRaises(ValueError):svc.answer('s1',payload('A'))
    def test_app_answer_wins_over_stale_browser(self):
        c=Client(fixture());svc=QuestionService(lambda:c);svc.get('s1')
        c.state['turnHistory']['history']['entitiesByKey']['turn:t1']['status']='completed'
        with self.assertRaises(QuestionError):svc.answer('s1',payload())
        self.assertEqual(c.calls,[])
    def test_stale_turn_and_extra_question_rejected(self):
        c=Client(fixture());svc=QuestionService(lambda:c);p=payload();p['turn_id']='old'
        with self.assertRaises(QuestionError):svc.answer('s1',p)
        p=payload();p['answers']['other']='x'
        with self.assertRaises(ValueError):svc.answer('s1',p)
    def test_uncertain_delivery_never_retries(self):
        c=Client(fixture());c.fail=True;svc=QuestionService(lambda:c)
        self.assertTrue(svc.answer('s1',payload())['uncertain']);svc.answer('s1',payload())
        self.assertEqual(len(c.calls),1)
    def test_blocking_input_returns_original_request(self):
        state=fixture();state['turnHistory']['history']['entitiesByKey']['turn:t1']['items']=[]
        state['requests']=[{'id':123,'method':'item/tool/requestUserInput','params':{'turnId':'t1','questions':[
            {'id':'q1','question':'选哪一个','options':[{'label':'B','description':'测试'}]}]}}]
        c=Client(state);svc=QuestionService(lambda:c)
        r=svc.answer('s1',{'question_id':'123','turn_id':'t1','answers':{'q1':'B'},'client_request_id':'blocking-test'})
        self.assertTrue(r['resolved']);self.assertEqual(c.calls[0],('thread-follower-submit-user-input',{
            'conversationId':'s1','requestId':123,'response':{'answers':{'q1':{'answers':['B']}}}}))
    def test_empty_answers_are_rejected(self):
        c=Client(fixture());svc=QuestionService(lambda:c)
        with self.assertRaises(ValueError):svc.answer('s1',payload(' '))

if __name__=='__main__':unittest.main()
