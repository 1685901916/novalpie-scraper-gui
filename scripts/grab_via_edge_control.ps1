# grab_via_edge_control.ps1 —— 用 edge-control 抓 novalpie.cc 正文（含图片 URL），产出与 novalpie-scraper-gui 相同结构的 progress.json
# 不依赖 Selenium：直接复用业主 Edge 的登录态。
# 产物：output\novalpie_<bookId>_scrape_progress.json（completed_ids + chapters_content）
param(
  [string]$BookId = '349951',
  [string]$StartChapter = '5337597',
  [int]$MaxPages = 400,
  [int]$WaitMs = 3500,
  [string]$Out = ''
)
$ErrorActionPreference = 'Stop'
if (-not $Out) { $Out = Join-Path (Split-Path $PSScriptRoot -Parent) 'output' }
New-Item -ItemType Directory -Force -Path $Out | Out-Null

$progressFile = Join-Path $Out "novalpie_${BookId}_scrape_progress.json"
$logf = Join-Path $Out "grab_${BookId}.log"
$enc = [System.Text.UTF8Encoding]::new($false)

$cfg = Get-Content 'C:\Users\Arthur\.local\share\edge-control\token.json' -Raw | ConvertFrom-Json
$base = "http://127.0.0.1:$($cfg.port)"; $H = @{ 'x-token' = $cfg.token }
function Edge($op, $obj) { Invoke-RestMethod -Uri "$base/$op" -Method Post -Headers $H -ContentType 'application/json' -Body ($obj | ConvertTo-Json -Compress -Depth 8) }
function Log($m) { $l = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $m; Write-Host $l; [System.IO.File]::AppendAllText($logf, $l + "`n", $enc) }

# 续跑
$completed = New-Object 'System.Collections.Generic.HashSet[string]'
$chapters = New-Object 'System.Collections.ArrayList'
if (Test-Path $progressFile) {
  try {
    $d = Get-Content $progressFile -Raw -Encoding utf8 | ConvertFrom-Json
    foreach ($id in $d.completed_ids) { [void]$completed.Add([string]$id) }
    foreach ($c in $d.chapters_content) { [void]$chapters.Add($c) }
    Log "续跑：已完成 $($completed.Count) 章"
  } catch { Log "旧进度读取失败，重新开始：$($_.Exception.Message)" }
}

$tabs = Edge tabs @{}
$hit = ($tabs.tabs | Where-Object { $_.url -match "novalpie\.cc/book/$BookId/" } | Select-Object -First 1)
$target = if ($hit) { $hit.target } else { (Edge open @{ url = "https://novalpie.cc/book/$BookId/$StartChapter" }).target }
Log "工作标签 target=$target"

$step = @'
(function(){
  var KEY=String.fromCharCode(19979,19968,31456);
  var a=document.querySelector("article");
  if(!a) return JSON.stringify({err:"no article",url:location.href});
  var items=Array.prototype.slice.call(a.querySelectorAll("div.chapter-item")).map(function(e){
    var imgs=Array.prototype.slice.call(e.querySelectorAll("img")).map(function(i){return i.currentSrc||i.src;}).filter(Boolean);
    return {id:(e.id||"").replace("chapter-",""),title:(e.getAttribute("data-chapter-title")||""),text:e.innerText,imgs:imgs};
  });
  var nx=Array.prototype.slice.call(document.querySelectorAll("button")).filter(function(b){return (b.textContent||"").trim().indexOf(KEY)>=0;})[0];
  var before=location.href, clicked=false;
  if(nx){nx.click();clicked=true;}
  return JSON.stringify({url:before,items:items,clicked:clicked});
})()
'@

$added = 0; $stall = 0
for ($page = 1; $page -le $MaxPages; $page++) {
  try { $raw = (Edge eval @{ target = $target; expr = $step.Trim() }).value }
  catch { Log "第 $page 页 eval 失败：$($_.Exception.Message)"; break }
  if (-not $raw) { Log "第 $page 页空响应，停止"; break }
  $obj = $raw | ConvertFrom-Json
  if ($obj.err) { Log "第 $page 页错误 $($obj.err) @ $($obj.url)"; break }

  $new = 0
  foreach ($it in $obj.items) {
    if (-not $it.id -or $completed.Contains([string]$it.id)) { continue }
    $text = [string]$it.text
    # 去掉首行标题与尾部导航残留
    $lines = $text -split "`n"
    $title = $it.title
    if (-not $title) { $title = ($lines | Where-Object { $_.Trim() } | Select-Object -First 1) }
    $body = ($lines | Where-Object { $_.Trim() -and $_ -notmatch '^章节讨论|^写评论|^展开评论|^暂无评论|^上一章|^下一章|^书本页|^收藏' }) -join "`n"
    $rec = [ordered]@{
      id      = [string]$it.id
      title   = ([string]$title).Trim()
      content = $body
      images  = @($it.imgs)
      order   = $chapters.Count
    }
    [void]$chapters.Add($rec)
    [void]$completed.Add([string]$it.id)
    $new++
  }
  $added += $new
  Log ("第 {0} 页 {1} | 本页 {2} 章 新增 {3} 累计 {4} 可继续={5}" -f $page, ($obj.url -replace '.*/',''), $obj.items.Count, $new, $completed.Count, $obj.clicked)

  if ($new -gt 0 -or $page % 10 -eq 0) {
    $payload = [ordered]@{ completed_ids = @($completed); chapters_content = @($chapters) }
    $payload | ConvertTo-Json -Depth 8 | Out-File -FilePath $progressFile -Encoding utf8
  }
  if (-not $obj.clicked) { Log '没有「下一章」了，结束'; break }
  if ($new -eq 0) { $stall++ } else { $stall = 0 }
  if ($stall -ge 6) { Log '连续 6 页没有新章，结束'; break }
  Start-Sleep -Milliseconds $WaitMs
}

$payload = [ordered]@{ completed_ids = @($completed); chapters_content = @($chapters) }
$payload | ConvertTo-Json -Depth 8 | Out-File -FilePath $progressFile -Encoding utf8
Log "完成：累计 $($completed.Count) 章，本次新增 $added"
"$($completed.Count)" | Out-File -FilePath (Join-Path $Out "done_${BookId}.txt") -Encoding utf8
