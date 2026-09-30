/* Explicit design fixtures. This entrypoint never calls a production API. */
"use strict";
const $ = selector => document.querySelector(selector);
const $$ = selector => [...document.querySelectorAll(selector)];
const icon = name => '<svg class="icon" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
const notes = {training:[
  {author:"Minh", initials:"MN", origin:"Notion", text:"Giữ optimizer như baseline để đo riêng ảnh hưởng của block mới."},
  {author:"Hiếu", initials:"HZ", origin:"GUI", text:"Đang validate subset 10%. Chạy full evaluation trước khi so score chính."}
],processing:[{author:"Minh",initials:"MN",origin:"GUI",text:"Synthetic data được dedup theo schema v2. Kiểm manifest và output trước lượt train tiếp theo."}]};
const runs = {
  training:{id:"RUN-024",title:"Gated DeltaNet",description:"Thay attention block, giữ optimizer và seed của baseline.",type:"Training",kind:"training",author:"Hiếu",initials:"HZ",env:"Kaggle / T4 ×2",scope:"Subset 10%",eval:"v3 / seed 42",source:"6f83a91",eta:"1h 12m",progress:54.2,step:"2,600 / 4,800 steps",state:"Running",preflight:"20 steps / checkpoint restore",checkpoint:"Step 2,600",checkpointNote:"Hash verified. Bản sao gần nhất 2 phút trước.",scopeNote:"Validation subset 10%. So sánh với baseline trên cùng subset."},
  processing:{id:"RUN-025",title:"Dedup synthetic data",description:"Chuẩn hóa schema và loại mẫu trùng trước lượt train tiếp theo.",type:"ETC / Processing",kind:"etc",author:"Minh",initials:"MN",env:"Local / CPU",scope:"Synthetic data",eval:"Dataset schema v2",source:"ac792d8",eta:"8m",progress:72,step:"720k / 1M records",state:"Processing",preflight:"Small-input schema check",checkpoint:"Không áp dụng",checkpointNote:"Processing xuất dataset manifest. Không yêu cầu training checkpoint.",scopeNote:"Synthetic data. Output là dataset và validation report, không có training score."}
};
const history = [
  {key:"baseline",id:"RUN-023",title:"Baseline v3",type:"Training",scope:"Full validation",output:"0.8914",outputNote:"AUC / Evaluation v3",state:"Completed",author:"An",info:"Seed 42. Kết quả trên full validation. Không xếp hạng trực tiếp với run subset."},
  {key:"preflight",id:"RUN-022",title:"DeltaNet preflight",type:"Training",scope:"Smoke subset",output:"Save/load passed",outputNote:"Không phải score chính",state:"Passed",author:"Hiếu",info:"20 optimizer steps, một validation batch, checkpoint save/load. Không đại diện score của run chính."},
  {key:"eda",id:"RUN-021",title:"Distribution shift",type:"ETC / EDA",scope:"Train + validation",output:"report.html",outputNote:"4 plots / 2 tables",state:"Completed",author:"Minh",info:"EDA trả report, plots và tables. Không yêu cầu training metric hoặc optimizer checkpoint."}
];
let selected = "training", metric = "loss", noteIndex = 0, activeWorkspace = "sequence";
let lastFocus = null, toastTimer;
const deltaSequence = {training:2600,processing:720000};
const reduceMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const wait = ms => new Promise(resolve => setTimeout(resolve,ms));
function entrance(element, y=5) {
  if (!reduceMotion() && window.gsap) gsap.fromTo(element,{opacity:.6,y},{opacity:1,y:0,duration:.2,clearProps:"transform,opacity"});
}
function toast(message) {
  $("#toast").textContent = message;
  $("#toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("#toast").hidden=true,5000);
}
function showPage(name) {
  $$(".page").forEach(page => page.hidden = page.id !== name);
  $$(".nav [data-page]").forEach(button => {
    const active = button.dataset.page === name;
    button.classList.toggle("active",active);
    if (active) button.setAttribute("aria-current","page"); else button.removeAttribute("aria-current");
  });
  entrance($("#"+name));
  if (window.ScrollTrigger) ScrollTrigger.refresh();
}
function showView(name) {
  $$(".workspace-tabs [data-view]").forEach(b => {b.classList.toggle("active",b.dataset.view===name);b.setAttribute("aria-pressed",String(b.dataset.view===name))});
  $("#live-view").hidden = name !== "live";
  $("#history-view").hidden = name === "compare";
  $("#compare-view").hidden = name !== "compare";
  entrance(name === "compare" ? $("#compare-view") : name === "history" ? $("#history-view") : $("#live-view"));
}
function openDialog(id) {
  lastFocus = document.activeElement;
  $(id).hidden = false;
  $(".shell").inert = true;
  document.body.style.overflow = "hidden";
  $(id).querySelector("button,textarea,input").focus();
  if (!reduceMotion() && window.gsap) gsap.fromTo($(id).querySelector(".drawer"),{x:24,opacity:.6},{x:0,opacity:1,duration:.23,clearProps:"transform,opacity",ease:"power2.out"});
}
function closeDialog() {
  $$(".overlay").forEach(node => node.hidden=true);
  $(".shell").inert = false;
  document.body.style.overflow = "";
  if (lastFocus?.isConnected) lastFocus.focus();
}
function utility(title, body) {
  $("#utility-title").textContent = title;
  $("#utility-content").innerHTML = body; // Only fixed source-controlled fixtures enter here.
  openDialog("#utility-overlay");
}
function renderNotes() {
  const runNotes = notes[selected];
  const current = runNotes[noteIndex % runNotes.length];
  $("#discussion-card").replaceChildren();
  const author=document.createElement("div"); author.className="discussion-author";
  const avatar=document.createElement("span"); avatar.className="mini-avatar";avatar.textContent=current.initials;
  const name=document.createElement("span"); name.textContent=current.author;
  const origin=document.createElement("small"); origin.textContent=current.origin;
  author.append(avatar,name,origin);
  const body=document.createElement("p");body.textContent=current.text;
  $("#discussion-card").append(author,body);
  $("#detail-comments").replaceChildren();
  runNotes.forEach(note => {
    const row=document.createElement("div");row.className="comment";
    const heading=document.createElement("div");heading.className="comment-head";
    const a=document.createElement("span");a.className="mini-avatar";a.textContent=note.initials;
    const n=document.createElement("span");n.textContent=note.author;
    const s=document.createElement("span");s.textContent=note.origin+" / preview";
    heading.append(a,n,s);
    const p=document.createElement("p");p.textContent=note.text;
    row.append(heading,p);$("#detail-comments").append(row);
  });
}
function renderRows() {
  $("#live-board").innerHTML = Object.entries(runs).map(([key,run]) =>
    '<article class="run-row live-card '+(key===selected?'selected':'')+'" data-kind="'+run.kind+'" data-search="'+(run.title+" "+run.type+" "+run.author+" "+(key==="training"?"gated deltanet hieu":"dedup synthetic minh processing etc")).toLowerCase()+'"><button class="select-run" data-run="'+key+'"><span class="run-row-mark '+(key==="processing"?'neutral':'')+'">'+icon(key==="training"?"lightning":"database")+'</span><span class="run-row-title"><strong>'+run.title+'</strong><small>'+run.id+' / '+run.type+'</small></span><span class="row-metric mono">'+(key==="training"?'0.8862':'720k')+'<small>'+(key==="training"?'AUC / subset':'records / CPU')+'</small></span><span class="row-time mono">'+run.eta+'<small>ETA</small></span>'+icon("caret-right")+'</button></article>').join("");
  $$(".select-run").forEach(button => button.onclick=()=>selectRun(button.dataset.run));
  $("#history-rows").innerHTML=history.map(row=>'<tr><td><button class="history-detail" data-history="'+row.key+'">'+row.title+icon("arrow-up-right")+'</button><small>'+row.id+' / '+(row.key==="baseline"?'seed 42':row.key==="preflight"?'20 steps':'data v2')+'</small></td><td>'+row.type+'<small>'+row.scope+'</small></td><td class="mono">'+row.output+'<small>'+row.outputNote+'</small></td><td><span class="state">'+icon("check")+row.state+'</span></td><td>'+row.author+'</td></tr>').join("");
  $$(".history-detail").forEach(button=>button.onclick=()=>{
    const row=history.find(item=>item.key===button.dataset.history);
    utility(row.title,'<p class="subtle">'+row.id+' / '+row.author+'</p><div class="comparison-panel"><h3>'+row.type+'</h3><p class="scope-note">'+row.scope+'</p><strong class="mono" style="font-size:26px;display:block;margin:20px 0">'+row.output+'</strong><p class="subtle">'+row.info+'</p></div><div class="drawer-preview-note">Lịch sử mẫu. Artifact thật sẽ lấy qua API sau khi renderer/runner được triển khai.</div>');
  });
}
function selectRun(key) {
  selected=key; noteIndex=0; const run=runs[key], training=key==="training";
  $("#focus-id").textContent=run.id;$("#focus-title").textContent=run.title;$("#focus-description").textContent=run.description;
  $("#focus-state").innerHTML=(training?'<span class="status-dot"></span>':'')+run.state;
  $("#focus-context").innerHTML=[run.type,run.env,run.author].map(value=>'<span>'+value+'</span>').join("");
  $("#metric-band").innerHTML=training?'<div><span>Validation AUC</span><strong>0.8862 <small>+0.0031</small></strong></div><div><span>Train loss</span><strong>0.2148</strong></div><div><span>ETA</span><strong>1h 12m</strong></div>':'<div><span>Records xử lý</span><strong>720k</strong></div><div><span>Schema hợp lệ</span><strong>99.2%</strong></div><div><span>ETA</span><strong>8m</strong></div>';
  $("#plot").hidden=!training;$(".plot-heading").hidden=!training;$("#processing-view").hidden=training;
  $("#focus-scope").innerHTML=icon(training?"warning":"database")+'<span>'+run.scopeNote+'</span>';
  $("#focus-step").textContent=run.step;$("#focus-progress").style.width=run.progress+"%";
  $("#context-fields").innerHTML='<div><dt>Notebook type</dt><dd>'+run.type+'</dd></div><div><dt>Người khởi chạy</dt><dd><span class="mini-avatar">'+run.initials+'</span>'+run.author+'</dd></div><div><dt>Source</dt><dd class="mono">'+run.source+'</dd></div><div><dt>Evaluation</dt><dd>'+run.scope+'<small>'+run.eval+'</small></dd></div>';
  $("#context-preflight").innerHTML='Preflight passed<small>'+run.preflight+'</small>';
  $("#context-checkpoint").textContent=run.checkpoint;$("#checkpoint-note").textContent=run.checkpointNote;
  $(".checkpoint-detail>div").innerHTML=icon(training?"hard-drives":"database")+(training?"Durable checkpoint":"Output contract");
  $$(".run-row").forEach(row=>row.classList.toggle("selected",row.querySelector("[data-run]").dataset.run===key));
  entrance($("#metric-band"));
  renderNotes();
  if(training) drawChart();
}
function filterRuns() {
  const kind=$("#type-filter").value, query=$("#search").value.toLocaleLowerCase("vi");
  $$(".live-card").forEach(row=>row.hidden=(kind!=="all"&&row.dataset.kind!==kind)||!row.dataset.search.includes(query));
  $("#filter-empty").hidden=$$(".live-card:not([hidden])").length>0;
}
const values = {
  loss:[.642,.551,.566,.476,.484,.401,.419,.371,.364,.323,.348,.303,.307,.279,.287,.266,.267,.248,.263,.244,.247,.237,.235,.241,.224,.229,.226,.221,.225,.219,.2148],
  auc:[.732,.750,.765,.774,.782,.790,.801,.807,.813,.821,.824,.831,.835,.842,.840,.848,.851,.855,.858,.862,.865,.870,.872,.871,.875,.878,.880,.881,.884,.885,.8862]
};
function drawChart() {
  const data=values[metric], lo=metric==="loss"?.18:.71, hi=metric==="loss"?.68:.91;
  const width=Math.max(250,Math.round($("#plot").clientWidth)), height=width<420?180:150;
  const left=39,right=width-14,bottom=height-31;
  const y=v=>Math.round(10+(hi-v)/(hi-lo)*(bottom-12)), x=i=>Math.round(left+i/(data.length-1)*(right-left));
  const path=data.map((v,i)=>(i?"L":"M")+x(i)+" "+y(v)).join(" ");
  const baseline=data.map((v,i)=>metric==="loss"?v+.025*(1-i/(data.length-1))+.009:v-.0031*(.5+.5*i/(data.length-1)));
  const basePath=baseline.map((v,i)=>(i?"L":"M")+x(i)+" "+y(v)).join(" ");
  const ticks=metric==="loss"?[.6,.4,.2]:[.9,.82,.74];
  let svg=ticks.map(v=>'<line x1="'+left+'" x2="'+right+'" y1="'+y(v)+'" y2="'+y(v)+'" stroke="var(--line)" stroke-dasharray="3 5"/><text x="0" y="'+(y(v)+4)+'" fill="var(--muted)" font-size="11" font-family="Geist Mono">'+v.toFixed(2)+'</text>').join("");
  svg+='<path d="'+path+' L'+right+' '+bottom+' L'+left+' '+bottom+' Z" fill="var(--accent-soft)"/><path d="'+basePath+'" fill="none" stroke="var(--muted)" stroke-width="1.3" stroke-dasharray="4 5" opacity=".75"/><path d="'+path+'" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="'+right+'" cy="'+y(data.at(-1))+'" r="3" fill="var(--accent)"/>';
  const steps=width<420?[0,1300,2600]:[0,650,1300,1950,2600];
  steps.forEach((step,i)=>svg+='<text x="'+(left+step/2600*(right-left))+'" y="'+(height-8)+'" text-anchor="'+(i===0?'start':i===steps.length-1?'end':'middle')+'" fill="var(--muted)" font-size="11" font-family="Geist Mono">'+step.toLocaleString("en")+'</text>');
  $("#metric-chart").innerHTML=svg;
  $("#metric-chart").setAttribute("viewBox","0 0 "+width+" "+height);
  $("#metric-chart").setAttribute("aria-label",(metric==="loss"?"Training loss":"Validation AUC")+" minh họa theo step");
  entrance($("#metric-chart"),0);
}
function openRunDetail(logs=false) {
  const run=runs[selected], training=selected==="training";
  $("#detail-run-id").textContent=run.id+" / "+(training?"LR-018":"LR-019");
  $("#detail-title").textContent=run.title;$("#detail-description").textContent=run.type+" / "+run.author+" / "+run.env;
  $("#detail-facts").innerHTML=[run.scope,"Preflight passed","Source "+run.source].map(text=>'<span>'+text+'</span>').join("");
  const cells=[["CONFIG","Seed, data/eval, resume URI","Pinned"],["INSTALL","Requirements lock, runtime versions","Verified"],["RUN",training?"experiment.train / harness":"experiment.process / harness","Active"],["RESULT",training?"CompetitionResult v3 / manifest":"DatasetResult v2 / manifest","Pending"]];
  $("#template-cells").innerHTML=cells.map(row=>'<div><code>'+row[0]+'</code><span>'+row[1]+'</span><span class="accent">'+row[2]+'</span></div>').join("");
  $("#detail-checkpoint").innerHTML=icon(training?"hard-drives":"database")+'<span>'+(training?"Latest durable checkpoint":"Output contract")+'<strong>'+(training?"Step 2,600 / 2 phút trước":"Dataset manifest / schema v2")+'</strong></span><span class="accent">'+(training?"Verified":"Processing")+'</span>';
  $("#detail-scope").textContent=run.scopeNote;
  $("#log-content").textContent=training?"[step 2598] train/loss=0.2161\n[step 2599] train/loss=0.2157\n[checkpoint] durable copy verified / sha256 ...92e1\n[step 2600] train/loss=0.2148":"[read] data v2 / schema validated\n[process] 720,000 records / duplicate count=8,412\n[output] dataset manifest pending";
  $("#logs-disclosure").open=logs;
  renderNotes();openDialog("#detail-overlay");
  if(logs) $("#logs-disclosure").scrollIntoView({block:"nearest"});
}
function renderResources() {
  const accounts=[
    {id:"account-k01",owner:"Hiếu",quota:"12.5h",health:"Đang dùng",sessions:"1 / 2 sessions",fresh:"15 giây trước",issue:false},
    {id:"account-k02",owner:"An",quota:"12.0h",health:"Sẵn sàng",sessions:"0 / 2 sessions",fresh:"28 giây trước",issue:false},
    {id:"account-k03",owner:"Minh",quota:"Chưa rõ",health:"Cần đăng nhập",sessions:"Snapshot đã cũ",fresh:"Chưa refresh",issue:true}
  ];
  $("#accounts-list").innerHTML=accounts.map(account=>'<details class="account-record" data-account="'+account.id+'"><summary><span class="account-name">'+icon("cpu")+'<span><strong>'+account.id+'</strong><small>Kaggle / '+account.owner+'</small></span></span><span class="account-quota">'+account.quota+'<small>GPU quota còn lại</small></span><span class="account-health '+(account.issue?"warning":"")+'">'+account.health+'<small>'+account.sessions+'</small></span><span class="account-freshness">'+account.fresh+'</span><button class="btn refresh-account" data-account="'+account.id+'" aria-label="Refresh '+account.id+'">'+icon("arrow-clockwise")+'Refresh</button></summary><div class="account-body"><div><h3>'+account.id+'</h3><p>'+(account.issue?'Cookie hết hạn. Đăng nhập trên máy được cấp quyền rồi refresh.':'T4 ×2. Snapshot mẫu dùng để review bố cục quota và active sessions.')+'</p>'+(account.issue?'<code>AUTH_REQUIRED</code>':'')+'</div><div><h3>'+(account.issue?'Recovery':'Execution policy')+'</h3><p>Account của run đã submit không thay đổi. Đích resume chỉ được chọn khi đã cấp quyền và kiểm checkpoint.</p>'+(account.issue?'<button class="btn recovery">Hướng dẫn đăng nhập</button>':'')+'</div></div></details>').join("");
  $("#resource-mini-list").innerHTML=[["cpu","Kaggle k01","T4 ×2 / đang dùng","12.5h"],["cpu","Kaggle k02","Sẵn sàng / đích theo policy","12.0h"],["hard-drives","Coordinator PC","Local CPU / owner only","CPU"]].map((row,i)=>'<div class="resource-mini '+(i===2?"local":"")+'">'+icon(row[0])+'<div><strong>'+row[1]+'</strong><small>'+row[2]+'</small></div><span class="mono">'+row[3]+'</span></div>').join("");
  $$(".refresh-account").forEach(button=>button.onclick=async event=>{
    event.preventDefault();event.stopPropagation();
    const old=button.innerHTML;button.disabled=true;button.textContent="Đang refresh...";
    await wait(650);button.innerHTML=old;button.disabled=false;
    $("#account-message").hidden=false;
    $("#account-message").textContent=button.dataset.account==="account-k03"?"Preview: AUTH_REQUIRED. Cần đăng nhập lại; không có credential thật được dùng.":"Preview: phản hồi refresh hoàn tất. Snapshot vẫn là dữ liệu minh họa.";
  });
  $$(".recovery").forEach(button=>button.onclick=()=>utility("Đăng nhập lại account","<p class='subtle'>Owner đăng nhập account trên máy được cấp quyền, kiểm tra cookie/auth rồi refresh snapshot. Không thay account của run đang hoạt động.</p><pre>AUTH_REQUIRED</pre><p class='drawer-preview-note'>Prototype không mở browser login hoặc xử lý credential thật.</p>"));
}
renderRows();renderNotes();renderResources();selectRun(selected);
new ResizeObserver(()=>{if(selected==="training"&&!$("#plot").hidden)drawChart()}).observe($("#plot"));
$$("[data-page]").forEach(button=>button.onclick=()=>showPage(button.dataset.page));
$$("[data-view]").forEach(button=>button.onclick=()=>showView(button.dataset.view));
$$("[data-workspace]").forEach(button=>button.onclick=()=>{
  activeWorkspace=button.dataset.workspace;
  const name=activeWorkspace==="sequence"?"Sequence Challenge":"Vision Workshop";
  $("#workspace-title").replaceChildren(document.createTextNode(name));
  const dot=document.createElement("span");dot.className="title-dot";dot.textContent=".";$("#workspace-title").append(dot);
  $("#crumb-workspace").textContent=name;
  $("#ask-context").textContent=name+(activeWorkspace==="sequence"?" / baseline v3 / evaluation v3":" / cần chọn baseline, data và evaluation");
  $$(".workspace-tabs button span").forEach((span,i)=>span.textContent=activeWorkspace==="sequence"?(i===0?"2":"3"):"0");
  $$("[data-workspace]").forEach(b=>b.classList.toggle("selected",b===button));
  $("#experiment-content").hidden=activeWorkspace!=="sequence";$("#workspace-empty").hidden=activeWorkspace==="sequence";showPage("experiments");
});
$("#theme").onclick=()=>{
  const root=document.documentElement;root.dataset.colorMode=root.dataset.colorMode==="dark"?"light":"dark";
  $("#theme").innerHTML=icon(root.dataset.colorMode==="dark"?"sun":"moon");
};
$("#ask-open").onclick=()=>{ $("#ask-status").textContent="";openDialog("#ask-overlay") };
$$("[data-close]").forEach(button=>button.onclick=closeDialog);
$$(".overlay").forEach(overlay=>overlay.onclick=event=>{if(event.target===overlay) closeDialog()});
$$(".run-detail").forEach(button=>button.onclick=()=>openRunDetail());
$("#open-log").onclick=()=>openRunDetail(true);$("#open-notes").onclick=()=>{openRunDetail();$("#comment").focus()};
$("#note-next").onclick=()=>{noteIndex=(noteIndex+1)%notes[selected].length;renderNotes();entrance($("#discussion-card"))};
$("#note-prev").onclick=()=>{noteIndex=(noteIndex-1+notes[selected].length)%notes[selected].length;renderNotes();entrance($("#discussion-card"))};
$("#search").oninput=filterRuns;$("#type-filter").onchange=filterRuns;
$("#clear-filter").onclick=()=>{$("#search").value="";$("#type-filter").value="all";filterRuns()};
$$("[data-metric]").forEach(button=>button.onclick=()=>{metric=button.dataset.metric;$$("[data-metric]").forEach(b=>{b.classList.toggle("active",b===button);b.setAttribute("aria-pressed",String(b===button))});drawChart()});
$("#plot").onpointermove=event=>{
  const bounds=$("#plot").getBoundingClientRect(), position=Math.max(0,Math.min(1,(event.clientX-bounds.left-39)/(bounds.width-53)));
  const index=Math.round(position*(values[metric].length-1)), data=values[metric][index];
  const tip=$("#chart-tooltip");tip.hidden=false;tip.textContent="step "+Math.round(index*2600/(values[metric].length-1))+" / "+data.toFixed(4);
  tip.style.left=Math.max(0,Math.min(event.clientX-bounds.left-80,bounds.width-170))+"px";
};
$("#plot").onpointerleave=()=>$("#chart-tooltip").hidden=true;
$("#notebook-type").onchange=()=>{
  const etc=$("#notebook-type").value==="etc";$("#task-kind").hidden=!etc;$("#resume-row").hidden=etc;$("#env").selectedIndex=etc?1:0;
};
$("#ask-form").onsubmit=async event=>{
  event.preventDefault();const submit=event.submitter;submit.disabled=true;submit.textContent="Đang tạo...";
  $("#ask-status").textContent="Đang kiểm tra yêu cầu trong preview...";
  await wait(650);
  submit.disabled=false;submit.innerHTML="Tạo yêu cầu"+icon("arrow-right");
  $("#ask-status").textContent="Yêu cầu mẫu hợp lệ. Chưa gửi tới backend hoặc chạy notebook.";
};
$("#comment-form").onsubmit=event=>{
  event.preventDefault();const value=$("#comment").value.trim();if(!value)return;
  notes[selected].push({author:"Bạn",initials:"HZ",origin:"GUI",text:value});noteIndex=notes[selected].length-1;renderNotes();$("#comment").value="";
  toast("Comment đã thêm vào preview local. Chưa đồng bộ Notion.");
};
$("#log-delta").onclick=()=>{
  const cursor=++deltaSequence[selected];
  $("#log-content").textContent+="\n["+(selected==="training"?"step ":"process record ")+cursor+"] delta log minh họa";
};
$("#refresh-all").onclick=async()=>{
  const button=$("#refresh-all"),old=button.innerHTML;button.disabled=true;button.textContent="Đang refresh...";
  await wait(700);button.innerHTML=old;button.disabled=false;$("#account-message").hidden=false;
  $("#account-message").textContent="Preview: 2 account có snapshot mẫu, 1 account cần đăng nhập. Không gọi Kaggle thật.";
};
$("#cli-open").onclick=()=>utility("Project CLI","<p class='subtle'>Chỉ kích hoạt trong project. Command thông thường gọi API rồi thoát; watch/follow bật chủ động.</p><pre>. .\\scripts\\enter.ps1\nailab runs list --watch\nailab run logs RUN-024 --follow\n. .\\scripts\\exit.ps1</pre><p class='drawer-preview-note'>Đây là command đích trong proposal, chưa được triển khai.</p>");
$("#team-switch").onclick=()=>utility("Sequence team","<p class='subtle'>Team mẫu / 3 thành viên</p><div class='setting-row'><span>Hiếu</span><span>Owner</span></div><div class='setting-row'><span>Minh</span><span>Member</span></div><div class='setting-row'><span>An</span><span>Member</span></div><p class='drawer-preview-note'>Quyền được cấp theo workspace và account. Thiết lập team thật thuộc checkpoint Tailscale/identity.</p>");
$("#backup-preview").onclick=async()=>{
  const button=$("#backup-preview");button.disabled=true;button.textContent="Đang kiểm tra...";
  await wait(500);button.disabled=false;button.textContent="Backup workspace";
  $("#backup-status").textContent="Preview: backup sẽ quiesce jobs/writes và kiểm integrity/hash. Chưa tạo backup thật.";
};
document.addEventListener("keydown",event=>{
  const dialog=$$(".overlay").find(node=>!node.hidden);
  if(event.key==="Escape" && dialog){closeDialog();return}
  if(event.key==="Tab" && dialog){
    const focusable=[...dialog.querySelectorAll("button,input,textarea,select,summary,a")].filter(node=>!node.disabled&&node.getClientRects().length);
    const first=focusable[0],last=focusable.at(-1);
    if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus()}
    else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus()}
    return;
  }
  if(dialog || event.ctrlKey || event.altKey || event.metaKey || /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName))return;
  if(event.key.toLowerCase()==="n"){event.preventDefault();$("#ask-open").click()}
  if(event.key==="/"){event.preventDefault();showPage("experiments");showView("live");$("#search").focus()}
});
if(window.gsap && window.ScrollTrigger){
  gsap.registerPlugin(ScrollTrigger);
  const media=gsap.matchMedia();
  media.add("(prefers-reduced-motion: no-preference)",()=>{
    gsap.fromTo(".workspace-header",{y:8,opacity:.7},{y:0,opacity:1,duration:.28,clearProps:"transform,opacity"});
    gsap.fromTo("#plot",{scale:.985,opacity:.7},{scale:1,opacity:1,duration:.35,clearProps:"transform,opacity",scrollTrigger:{trigger:"#plot",start:"top bottom",once:true}});
    const bindings=[];
    $$(".btn,.icon-button").forEach(button=>{
      const enter=()=>gsap.to(button,{y:-1,duration:.14});
      const leave=()=>gsap.to(button,{y:0,scale:1,duration:.14,clearProps:"transform"});
      const down=()=>gsap.to(button,{scale:.98,duration:.08});
      ["pointerenter","pointerleave","pointerdown","pointerup"].forEach((type,i)=>{
        const listener=[enter,leave,down,leave][i];button.addEventListener(type,listener);bindings.push([button,type,listener]);
      });
    });
    return ()=>bindings.forEach(([node,type,listener])=>node.removeEventListener(type,listener));
  });
  addEventListener("pagehide",()=>media.revert(),{once:true});
}
