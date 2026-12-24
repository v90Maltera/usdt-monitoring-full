$ErrorActionPreference = 'Stop'

if (!(Get-Command cloudflared -ErrorAction SilentlyContinue)) {
    Write-Host 'cloudflared is not installed.' -ForegroundColor Yellow
    Write-Host 'Install it with: winget install --id Cloudflare.cloudflared'
    throw 'Install cloudflared, open a new PowerShell window, then run this script again.'
}

Write-Host 'Expose only the local Mini App API through a temporary HTTPS tunnel.' -ForegroundColor Cyan
Write-Host 'Keep START-LOCAL.ps1 running in another terminal.'
Write-Host 'Use the https://*.trycloudflare.com URL shown below as WEBAPP_URL and in BotFather.'
Write-Host 'For public tunnel testing, set LOCAL_DEV_AUTH=false and use real Telegram initData.'
& cloudflared tunnel --url http://127.0.0.1:8000
