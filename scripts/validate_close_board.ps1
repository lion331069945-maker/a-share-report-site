param(
  [string]$Date = "2026-06-30"
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$reports = Get-Content -Raw -Encoding UTF8 (Join-Path $root "data/reports.json") | ConvertFrom-Json
$charts = Get-Content -Raw -Encoding UTF8 (Join-Path $root "data/market_charts.json") | ConvertFrom-Json
$dailyWatch = Get-Content -Raw -Encoding UTF8 (Join-Path $root "data/daily_watch.json") | ConvertFrom-Json

$latest = $reports.reports[0]
$latestPayload = Get-Content -Raw -Encoding UTF8 (Join-Path $root "data/latest_report.json") | ConvertFrom-Json
if (($latest | ConvertTo-Json -Depth 100 -Compress) -ne ($latestPayload.report | ConvertTo-Json -Depth 100 -Compress)) { throw "Latest payload disagrees with reports.json" }
if ($latestPayload.updatedAt -ne $reports.updatedAt -or $charts.updatedAt -ne $reports.updatedAt) { throw "Top-level update timestamps disagree" }
if ($latest.date -ne $Date) { throw "Latest report date is $($latest.date), expected $Date" }
if ($latest.summary -is [string] -or @($latest.summary).Count -lt 2) { throw "summary must be an array of conclusions" }
if (-not ($latest.PSObject.Properties.Name -contains "newHighStocks")) { throw "newHighStocks missing" }
if (-not ($latest.PSObject.Properties.Name -contains "newHighScope")) { throw "newHighScope missing" }
if (-not ($latest.PSObject.Properties.Name -contains "maConvergenceStocks")) { throw "maConvergenceStocks missing" }
if (-not ($latest.PSObject.Properties.Name -contains "maConvergenceScope")) { throw "maConvergenceScope missing" }

if (@($charts.series).Count -ne 7) { throw "Expected seven chart series" }
$requiredIds = @('shanghai','chinext','securities','avg_price','semiconductor','optical_module','fiber_optic')
if (@(Compare-Object $requiredIds @($charts.series | ForEach-Object { $_.id })).Count) { throw "Chart IDs do not match the required seven" }
foreach ($series in $charts.series) {
  $last = $series.points[-1]
  if ($last.date -ne $Date) { throw "Series $($series.id) ends on $($last.date), expected $Date" }
  if ($series.latestDate -ne $Date -or $series.latestClose -ne $last.close -or $series.latestPct -ne $last.pct) { throw "Chart metadata disagrees with last point" }
  if (@($series.points).Count -lt 35) { throw "Insufficient historical chart data for technical indicators" }
}

if ($dailyWatch.date -ne $Date) { throw "Daily watch is not dated $Date" }
foreach ($stock in @($dailyWatch.stocks)) {
  if ($null -eq $stock.sealFund -or $stock.sealFund -is [string] -or $stock.sealFund -is [bool] -or $stock.sealFund -isnot [ValueType]) { throw "sealFund is not a JSON number for $($stock.code)" }
  if ($null -eq $stock.sealVolume -or $stock.sealVolume -is [string] -or $stock.sealVolume -is [bool] -or $stock.sealVolume -isnot [ValueType]) { throw "sealVolume is not a JSON number for $($stock.code)" }
}

if ($null -eq $latest.newHighStocks) { throw "newHighStocks is null" }
if ($null -eq $latest.maConvergenceStocks) { throw "maConvergenceStocks is null" }
$audit = Get-Content -Raw -Encoding UTF8 (Join-Path $root 'data/screener_audit.json') | ConvertFrom-Json
if ($audit.date -ne $Date -or $audit.checked -lt 1 -or $audit.checked -ne @($audit.evidence).Count) { throw "Screeners have not been calculated for this date" }
foreach ($stock in @($latest.newHighStocks)) {
  $evidence = @($audit.evidence | Where-Object code -eq $stock.code)[0]
  if (-not $evidence -or $evidence.date -ne $Date) { throw "Missing new-high calculation evidence for $($stock.code)" }
  $previous20 = $evidence.previousHighs.'20'
  if ($null -eq $previous20 -or [Math]::Max($evidence.close, $evidence.high) -le $previous20) { throw "New-high threshold failed for $($stock.code)" }
}
foreach ($stock in @($latest.maConvergenceStocks)) {
  $evidence = @($audit.evidence | Where-Object code -eq $stock.code)[0]
  if (-not $evidence) { throw "Missing MA evidence for $($stock.code)" }
  $mas = @(5,10,15,20 | ForEach-Object { [double]$evidence.movingAverages."ma$_" })
  $range = ($mas | Measure-Object -Maximum).Maximum - ($mas | Measure-Object -Minimum).Minimum
  if ($range -gt 5.000001 -or $stock.pct -gt 10) { throw "MA convergence conditions failed for $($stock.code)" }
}
foreach ($news in @($latest.marketNews)) {
  foreach ($field in @('heat','whyHot','impact','relatedThemes','watch','source','url')) {
    if (-not $news.$field) { throw "News is missing $field" }
  }
}

[pscustomobject]@{
  date = $Date
  reportDate = $latest.date
  chartSeries = $charts.series.Count
  dailyWatchStocks = @($dailyWatch.stocks).Count
  newHighStocks = @($latest.newHighStocks).Count
  maConvergenceStocks = @($latest.maConvergenceStocks).Count
} | ConvertTo-Json -Compress | Write-Output
