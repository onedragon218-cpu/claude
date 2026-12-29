# 인증키 설정: DART·한국은행 ECOS·네이버 뉴스 키를 넣거나 바꾸거나 지운다.
# - 입력은 *로만 보이고, 화면·기록 파일에 키 값을 내지 않는다(저장 여부와 글자 수만 표시).
# - 저장 위치: %APPDATA%\corp-analyzer\ (프로그램 폴더 밖, 이 PC 사용자 계정만 읽기 가능)
# - 확인 요청은 이 PC에서 각 기관(DART·ECOS)으로 직접 보낸다. 다른 곳으로는 보내지 않는다.
$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'common.ps1')
$Keys = [ordered]@{
    '1' = @{ name = 'DART 인증키(전자공시)';            file = 'dart_api_key.txt' }
    '2' = @{ name = '한국은행 ECOS 인증키(국고채 금리)'; file = 'ecos_api_key.txt' }
    '3' = @{ name = '네이버 뉴스 API(Client ID·Secret)'; file = 'naver_api_key.txt' }
    '4' = @{ name = '한국거래소 Open API 인증키(시장 온도)'; file = 'krx_api_key.txt' }
    '5' = @{ name = '공공데이터포털 인증키(시장 온도 일별)'; file = 'datagokr_key.txt' }
}
function Show-State {
    foreach ($k in $Keys.Keys) {
        $f = Join-Path $KeyDir $Keys[$k].file
        $st = if (Test-Path $f) { $n = "$(Get-Content $f -Raw -ErrorAction SilentlyContinue)".Trim().Length; "저장됨($($n)자)" } else { '없음' }
        Write-Host ("  {0}) {1} : {2}" -f $k, $Keys[$k].name, $st)
    }
}
function Test-Ecos([string]$v) {
    try {
        $r = Invoke-RestMethod -Uri "https://ecos.bok.or.kr/api/StatisticSearch/$v/json/kr/1/1/721Y001/A/2024/2024/5050000" -TimeoutSec 20
        if ($r.StatisticSearch.row) { return '확인 완료(ECOS 응답 정상)' }
        if ($r.RESULT) { return "ECOS 응답: $($r.RESULT.CODE) $($r.RESULT.MESSAGE)" }
        return 'ECOS 응답을 해석하지 못했습니다'
    } catch { return 'ECOS 접속 확인 실패(인터넷 연결 확인). 일단 저장합니다' }   # 오류 문구에 주소(키 포함)가 섞일 수 있어 내지 않음
}
function Test-Krx([string]$v) {
    # 코스피 지수 일별 자료를 하루치만 요청해 키와 이용 신청 상태를 보고, 받은 항목 이름(PER·PBR 있는지)을 보여 준다. 키 값은 내지 않는다.
    try {
        $d = (Get-Date).AddDays(-7); while ($d.DayOfWeek -in 'Saturday', 'Sunday') { $d = $d.AddDays(-1) }
        $u = 'https://data-dbg.krx.co.kr/svc/apis/idx/kospi_dd_trd'; $dd = $d.ToString('yyyyMMdd')
        try { $r = Invoke-RestMethod -Uri "$($u)?basDd=$dd" -Headers @{ AUTH_KEY = $v } -TimeoutSec 20 }
        catch {   # 주소 방식이 거절되면 명세서 예시대로 JSON 본문으로 한 번 더(앱과 같은 순서)
            $r = Invoke-RestMethod -Uri $u -Method Post -Headers @{ AUTH_KEY = $v } -ContentType 'application/json' -Body (@{ basDd = $dd } | ConvertTo-Json) -TimeoutSec 20
        }
        $rows = @($r.OutBlock_1)
        if ($rows.Count -gt 0) {
            $f = @($rows[0].PSObject.Properties.Name)
            $pbr = if ($f -match 'PBR') { 'PBR 항목 있음' } else { 'PBR 항목 없음' }
            return "확인 완료(코스피 지수 $($rows.Count)줄 · $pbr · 항목: $($f -join ', '))"
        }
        return '응답은 왔지만 자료가 비었습니다(휴장일이거나 이용 신청 승인 전일 수 있음)'
    } catch {
        $code = 0
        try { $code = [int]$_.Exception.Response.StatusCode } catch {}
        $why = ''
        try { $m = "$($_.ErrorDetails.Message)".Trim(); if ($m) { try { $j = $m | ConvertFrom-Json; if ($j.respMsg) { $m = "$($j.respMsg)" } } catch {}; $why = " · 거래소 응답: $($m.Substring(0, [Math]::Min(120, $m.Length)))" } } catch {}
        if ($code -eq 401 -or $code -eq 403) { return "인증 실패($code)$why — 키가 맞지 않거나 'KOSPI 시리즈 일별시세정보' 이용 신청이 아직 승인되지 않았습니다(openapi.krx.co.kr → 마이페이지에서 확인)" }
        if ($code -gt 0) { return "한국거래소 응답 오류($code)$why" }
        return '한국거래소 접속 확인 실패(인터넷 연결 확인). 일단 저장합니다'
    }
}
function Test-DataGoKr([string]$v) {
    # 금융위원회_지수시세정보에서 코스피 최근 10일을 요청해 키·활용신청 상태를 본다. 주소에 키가 들어가므로 오류 문구에 주소를 내지 않는다.
    $k = if ($v -match '%') { $v } else { [uri]::EscapeDataString($v) }     # Encoding 키(%포함)는 그대로, Decoding 키는 인코딩
    $b = (Get-Date).AddDays(-10).ToString('yyyyMMdd')
    $u = "https://apis.data.go.kr/1160100/GetMarketIndexInfoService_V3/getStockMarketIndex_V3?serviceKey=$k&resultType=json&numOfRows=20&pageNo=1&idxNm=$([uri]::EscapeDataString('코스피'))&beginBasDt=$b"
    try {
        $raw = Invoke-WebRequest -Uri $u -UseBasicParsing -TimeoutSec 20
        $t = "$($raw.Content)"
        if ($t.TrimStart().StartsWith('<')) {
            $m = [regex]::Match($t, '<(?:returnAuthMsg|resultMsg)>([^<]*)<'); return "공공데이터포털 응답: $($m.Groups[1].Value)"
        }
        $j = $t | ConvertFrom-Json
        $hd = $j.response.header
        if ($hd.resultCode -ne '00') { return "공공데이터포털 응답: $($hd.resultCode) $($hd.resultMsg)" }
        $it = @($j.response.body.items.item)
        if ($it.Count -gt 0) { $l = $it | Sort-Object basDt | Select-Object -Last 1; return "확인 완료(코스피 $($it.Count)일 · 최근 $($l.basDt) 종가 $($l.clpr))" }
        return '응답은 왔지만 자료가 비었습니다(활용신청 승인 직후면 1~2시간 뒤 다시)'
    } catch {
        $code = 0; try { $code = [int]$_.Exception.Response.StatusCode } catch {}
        if ($code -eq 401) { return '인증 실패(401 Unauthorized): 키가 맞지 않습니다(마이페이지 → 일반 인증키를 다시 복사)' }
        if ($code -eq 403) { return "거절(403 Forbidden): '금융위원회_지수시세정보' 활용신청이 확인되지 않습니다" }
        if ($code -eq 429) { return '일일 호출 허용량 초과 — 내일 다시' }
        if ($code -gt 0) { return "공공데이터포털 응답 오류($code)" }
        return '공공데이터포털 접속 확인 실패(인터넷 연결 확인). 일단 저장합니다'
    }
}
function Test-Dart([string]$v) {
    try {
        $r = Invoke-RestMethod -Uri "https://opendart.fss.or.kr/api/company.json?crtfc_key=$v&corp_code=01060744" -TimeoutSec 20
        if ($r.status -eq '000') { return '확인 완료(DART 응답 정상)' } else { return "DART 응답: $($r.status) $($r.message)" }
    } catch { return 'DART 접속 확인 실패(인터넷 연결 확인). 일단 저장합니다' }
}

function Test-Naver([string]$id, [string]$sec) {
    # 네이버 뉴스 검색을 1건만 요청해 키가 맞는지 본다(이 PC → 네이버로 직접). 오류 문구에 키 값은 내지 않는다.
    # 네이버 클라우드 API HUB 키를 먼저, 401이면 예전 개발자센터 키로 확인
    $q = '?query=%EC%82%BC%EC%84%B1%EC%A0%84%EC%9E%90&display=1'
    $apis = @(
        @{ name = 'API HUB'; url = "https://naverapihub.apigw.ntruss.com/search/v1/news$q"; h = @{ 'X-NCP-APIGW-API-KEY-ID' = $id; 'X-NCP-APIGW-API-KEY' = $sec } },
        @{ name = '개발자센터'; url = "https://openapi.naver.com/v1/search/news.json$q"; h = @{ 'X-Naver-Client-Id' = $id; 'X-Naver-Client-Secret' = $sec } }
    )
    foreach ($a in $apis) {
        try {
            $r = Invoke-RestMethod -Uri $a.url -Headers $a.h -TimeoutSec 20
            if ($null -ne $r.total) { return "확인 완료(네이버 $($a.name) 응답 정상)" }
            return "네이버 $($a.name) 응답을 해석하지 못했습니다"
        } catch {
            $code = 0
            try { $code = [int]$_.Exception.Response.StatusCode } catch {}
            if ($code -eq 401) { continue }
            if ($code -eq 403) { return "권한 없음(403): 네이버 $($a.name)의 애플리케이션 설정에서 '뉴스 검색'(검색)을 추가해 주세요" }
            if ($code -eq 429) { return '호출 한도 초과(429): 나중에 다시 됩니다' }
            return "네이버 $($a.name) 접속 확인 실패(응답 코드 $code, 0이면 인터넷 연결 확인)"
        }
    }
    return '인증 실패(401): API HUB와 개발자센터 모두 이 키를 받지 않습니다. Client ID·Secret을 다시 복사해 넣어 주세요(순서: ID 먼저, Secret 다음)'
}

Write-Host '=== 재무분석 인증키 설정 ===' -ForegroundColor Cyan
Write-Host "  저장 위치: $KeyDir (이 PC 사용자 계정만 읽기 가능)"
Repair-Secrets
Clear-OldInstallLog
while ($true) {
    Write-Host ''
    Show-State
    Write-Host '  고르기: 1~5 = 넣기·바꾸기, d1~d5 = 지우기, t3·t4·t5 = 저장된 네이버·한국거래소·공공데이터포털 키 확인만, Enter = 닫기'
    $c = "$(Read-Host '번호')".Trim()
    if (-not $c) { break }
    if ($c -eq 't4') {
        $kf = Join-Path $KeyDir 'krx_api_key.txt'
        if (-not (Test-Path $kf)) { Write-Host '  저장된 한국거래소 키가 없습니다.' -ForegroundColor Yellow; continue }
        Write-Host "  한국거래소 키 확인: $(Test-Krx "$(Get-Content $kf -Raw)".Trim())"; continue
    }
    if ($c -eq 't5') {
        $gf = Join-Path $KeyDir 'datagokr_key.txt'
        if (-not (Test-Path $gf)) { Write-Host '  저장된 공공데이터포털 키가 없습니다.' -ForegroundColor Yellow; continue }
        Write-Host "  공공데이터포털 키 확인: $(Test-DataGoKr "$(Get-Content $gf -Raw)".Trim())"; continue
    }
    if ($c -eq 't3') {
        $nf = Join-Path $KeyDir 'naver_api_key.txt'
        if (-not (Test-Path $nf)) { Write-Host '  저장된 네이버 키가 없습니다.' -ForegroundColor Yellow; continue }
        $ln = @((Get-Content $nf -ErrorAction SilentlyContinue) | ForEach-Object { "$_".Trim() } | Where-Object { $_ })
        if ($ln.Count -lt 2) { Write-Host '  저장된 네이버 키가 두 줄(ID·Secret)이 아닙니다. 3번으로 다시 넣어 주세요.' -ForegroundColor Yellow; continue }
        Write-Host "  네이버 키 확인: $(Test-Naver $ln[0] $ln[1])"; $ln = $null; continue
    }
    $del = $c.StartsWith('d'); $id = $c.TrimStart('d')
    if (-not $Keys.Contains($id)) { Write-Host '  잘못 고르셨습니다.' -ForegroundColor Yellow; continue }
    $f = Join-Path $KeyDir $Keys[$id].file
    if ($del) {
        if ((Read-Host "  $($Keys[$id].name)를 지울까요? (y/N)") -eq 'y') { Remove-Item $f -Force -ErrorAction SilentlyContinue; Write-Host '  지웠습니다.' -ForegroundColor Green }
        continue
    }
    if ($id -eq '3') {
        $a = Read-Secret '  Client ID (입력은 *로 보임)'; if (-not $a) { continue }
        $b = Read-Secret '  Client Secret (입력은 *로 보임)'; if (-not $b) { continue }
        if ($a -match '\s' -or $b -match '\s') { Write-Host '  값 중간에 빈칸이 있습니다. 다시 복사해 넣어 주세요.' -ForegroundColor Yellow; continue }
        $msg = Test-Naver $a $b
        Save-Secret $f "$a`r`n$b"; $a = $null; $b = $null
        Write-Host "  저장했습니다 · $msg" -ForegroundColor Green; continue
    }
    $v = Read-Secret "  $($Keys[$id].name)를 붙여 넣으세요(Ctrl+V 또는 마우스 오른쪽 클릭, 입력은 *로 보임)"
    if (-not $v) { Write-Host '  비어 있어 바꾸지 않았습니다.'; continue }
    if ($v -match '\s') { Write-Host '  키 중간에 빈칸이 있습니다. 다시 복사해 넣어 주세요.' -ForegroundColor Yellow; continue }
    $msg = if ($id -eq '1') { Test-Dart $v } elseif ($id -eq '4') { Test-Krx $v } elseif ($id -eq '5') { Test-DataGoKr $v } else { Test-Ecos $v }
    Save-Secret $f $v; $v = $null
    Write-Host "  저장했습니다 · $msg" -ForegroundColor Green
}
Write-Host '  바뀐 키는 다음 분석·갱신부터 쓰입니다(화면 서버를 다시 켤 필요 없음).'
