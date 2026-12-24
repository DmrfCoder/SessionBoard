// Shared page state. The legacy files read and write these bindings directly.

const conversationScroller=createConversationScroller(conversation,messages),messageNodes=new Map(),sessionNodeCaches=new Map(),SESSION_NODE_CACHE_LIMIT=8;
let selectionGeneration=0;
const dateTime=new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit'}), idPattern=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
let tasks=[],selected=null,shownRevision=-1,renderedCount=0,lastWasProcess=false,lastSelectedRunning=null,listSignature='',followup=null,queuedMessages=[],queuedCollapsed=false,queuedEditingId=null,queuedBusyId=null,busy=false,busySlow=false,pendingRead=false,antigravityStatus=null,transportSwitching=false;
let serverMessages=[],currentTurnMetrics=null,quote=null,interruptBusy=false,interruptNotice='',confirmationBySession=new Map(),optimisticBySession=new Map(),pendingPhotos=[],readingIds=new Set();
const finalOnlyKey='codex-session-board-final-only:';
let finalOnly=false;
let draftStorage=null;
try{draftStorage=window.localStorage}catch(e){}
const promptDrafts=createDraftStore(draftStorage,'codex-session-board-draft:');
let photoDraftStorage=null;
try{if(typeof idbPhotoDraftStore==='function')photoDraftStorage=idbPhotoDraftStore()}catch(e){}
const photoDrafts=typeof createPhotoDraftStore==='function'?createPhotoDraftStore(photoDraftStorage):null;
let conversationStore=null;
try{conversationStore=idbConversationStore()}catch(e){}
const messageCache=createMessageCache(conversationStore,120);
const boardSnapshotCache=typeof createBoardSnapshotCache==='function'?createBoardSnapshotCache(draftStorage):null;
let initialTasksLoaded=false,tasksHydratedFromCache=false,hydratedSelectedId=null;

// Freshness of the open conversation: the list's content_stamp says what the board has, shownStamp what is on screen.
let shownStamp=null,messagesAbort=null,messagesBusy=null,messagesAgain=false,fullReload=false,syncFailed=false,staleSince=0,lastMessagesAt=0,messagesLoading=false,sessionInitialSyncPending=false;

let refreshBusy=null,refreshAgain=false,liveEvents=false,pollTimer=null,kickTimer=null,eventSource=null,prefetching=false;
let modelCatalog=[],chosenModel='',chosenEffort='',settingsSignature='';
let questionGroups=[],questionSignature="",questionConnected=false;
const questionDrafts=new Map(),questionSends=new Map();
const numberFormat=new Intl.NumberFormat('zh-CN');

// Absolute transcript window; older history is loaded on demand.
let serverWindowStart=0,serverTotalMessages=0,hasOlderMessages=false,loadingOlderMessages=false,olderMessagesError='';
function conversationTotalCount(){return (typeof serverWindowStart==='number'?serverWindowStart:0)+(Array.isArray(serverMessages)?serverMessages.length:0)}
