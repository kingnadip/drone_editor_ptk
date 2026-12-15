# Run under the same Windows user that runs Drone Video Platform.
# Telegram credentials are protected with DPAPI CurrentUser; never paste the token into chat.
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'resolve_storage.ps1')
Set-DvpStorageEnvironment
$root=$env:DVP_SECRETS_DIR
New-Item -ItemType Directory -Path $root -Force | Out-Null
$path=Join-Path $root 'telegram.dpapi.json'
$secure=Read-Host 'Telegram Bot Token dari BotFather (karakter disembunyikan)' -AsSecureString
$bstr=[Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $token=[Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
if ($token -notmatch '^\d+:[A-Za-z0-9_-]+$') { Write-Host '[ERROR] Format token tidak valid.'; $secure.Dispose(); exit 2 }

function Call-Telegram($method,$body) {
    try { return Invoke-RestMethod -Uri ('https://api.telegram.org/bot'+$token+'/'+$method) -Method Post -Body $body -TimeoutSec 20 -ErrorAction Stop }
    catch { Write-Host ('[WARN] Telegram '+$method+' gagal; token tidak dicetak.'); return $null }
}
$me=Call-Telegram 'getMe' @{}
if ($me -and $me.ok) { Write-Host ('[OK] Bot @'+$me.result.username+' terverifikasi.') }
else { Write-Host '[INFO] Token belum terverifikasi; periksa koneksi sebelum melanjutkan.' }

Write-Host ''
Write-Host 'Tujuan utama dapat berupa chat pribadi atau grup. Tujuan grup kedua dapat ditambahkan terpisah.'
Write-Host 'Untuk supergroup biasanya berbentuk -100xxxxxxxxxx (angka negatif).'
$chat=Read-Host 'Masukkan Chat ID utama/pribadi (opsional; Enter untuk grup saja)'
if (-not $chat) {
    $webhook=Call-Telegram 'getWebhookInfo' @{}
    if ($webhook -and $webhook.ok -and $webhook.result.url) {
        Write-Host '[WARN] Bot memakai webhook. getUpdates tidak dapat dipakai bersamaan; masukkan Chat ID grup secara manual.'
    } else {
        Write-Host 'Tambahkan bot ke grup, pastikan bot menjadi anggota/admin, lalu kirim /start@username_bot di grup.'
        $null=Read-Host 'Tekan Enter setelah pesan dikirim'
        $updates=Call-Telegram 'getUpdates' @{timeout=0;limit=100;allowed_updates='["message","channel_post","my_chat_member"]'}
        if ($updates -and $updates.ok) {
            $ids=@{}
            foreach($u in $updates.result) {
                $m=$u.message
                if(-not $m){$m=$u.channel_post}
                if($m -and $m.chat) {
                    $title=[string]$m.chat.title
                    if(-not $title){$title=[string]$m.chat.first_name}
                    $ids[[string]$m.chat.id]=('type='+[string]$m.chat.type+' title='+$title)
                }
                $member=$u.my_chat_member
                if($member -and $member.chat) {
                    $ids[[string]$member.chat.id]=('type='+[string]$member.chat.type+' title='+[string]$member.chat.title)
                }
            }
            if($ids.Count -eq 0){Write-Host '[INFO] Belum ada update grup. Kirim /start@username_bot lalu ulangi atau masukkan ID grup manual.'}
            foreach($id in $ids.Keys){Write-Host ($id+'  '+$ids[$id])}
        }
    }
    $chat=Read-Host 'Masukkan Chat ID utama/grup yang memang Anda izinkan (opsional)'
}
if ($chat -and $chat -notmatch '^-?\d+$') { Write-Host '[ERROR] Chat ID utama tidak valid.'; $secure.Dispose(); exit 2 }
$group=Read-Host 'Masukkan Chat ID grup operasional tambahan (opsional; mis. -100...)'
if ($group -and $group -notmatch '^-?\d+$') { Write-Host '[ERROR] Chat ID grup tidak valid.'; $secure.Dispose(); exit 2 }
$topic=Read-Host 'Topic ID / message_thread_id (opsional; hanya untuk grup Topics)'
if ($topic -and (-not $group -or $topic -notmatch '^\d+$')) { Write-Host '[ERROR] Topic ID harus angka dan memerlukan Chat ID grup tambahan.'; $secure.Dispose(); exit 2 }
if (-not $chat -and -not $group) { Write-Host '[ERROR] Isi minimal satu tujuan Telegram.'; $secure.Dispose(); exit 2 }

$targets=@()
if ($chat) { $targets += @{label='Utama';chat=$chat;topic=''} }
if ($group) { $targets += @{label='Grup';chat=$group;topic=$topic} }
foreach($entry in $targets) {
    $target=Call-Telegram 'getChat' @{chat_id=$entry.chat}
    if ($target -and $target.ok) {
        $type=[string]$target.result.type
        $title=[string]$target.result.title
        Write-Host ('[OK] Tujuan '+$entry.label+': '+$type+' '+$title)
        if ($entry.topic -and $type -notin @('group','supergroup')) {
            Write-Host '[ERROR] Topic ID hanya berlaku untuk grup/supergroup.'
            $secure.Dispose(); exit 2
        }
        if ($me -and $me.ok -and $type -in @('group','supergroup','channel')) {
            $member=Call-Telegram 'getChatMember' @{chat_id=$entry.chat;user_id=$me.result.id}
            if ($member -and $member.ok -and $member.result.status -in @('left','kicked')) {
                Write-Host ('[ERROR] Bot belum menjadi anggota tujuan '+$entry.label+'.')
                $secure.Dispose(); exit 2
            }
        }
    } else {
        Write-Host ('[WARN] Tujuan '+$entry.label+' belum dapat diverifikasi melalui getChat.')
        if ((Read-Host 'Tetap simpan tanpa verifikasi jaringan? (Y/N)') -notmatch '^[Yy]$') {
            $secure.Dispose(); exit 2
        }
    }
}

$secret=@{token=($secure | ConvertFrom-SecureString);chat=$chat;group_chat=$group;topic_id=$topic;enabled=$true}
$tmp=$path+'.tmp'
$secret | ConvertTo-Json | Set-Content -LiteralPath $tmp -Encoding UTF8
Move-Item -LiteralPath $tmp -Destination $path -Force
Write-Host '[OK] Konfigurasi DPAPI CurrentUser tersimpan lokal.'
if ((Read-Host 'Kirim satu pesan uji ke tujuan ini sekarang? (Y/N)') -match '^[Yy]$') {
    foreach($entry in $targets) {
        $body=@{chat_id=$entry.chat;text=('UAIP — pesan uji tujuan '+$entry.label+' berhasil.')}
        if ($entry.topic) { $body.message_thread_id=$entry.topic }
        $r=Call-Telegram 'sendMessage' $body
        if ($r -and $r.ok) { Write-Host ('[OK] Pesan uji diterima tujuan '+$entry.label+'.') }
        else { Write-Host ('[WARN] Pesan uji gagal untuk tujuan '+$entry.label+'. Periksa Chat ID, izin bot, dan Topic ID.') }
    }
}
$token=$null
$secure.Dispose()
