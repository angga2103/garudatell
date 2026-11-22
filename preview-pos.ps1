Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  IPAY POS LIVE PREVIEW (VIBE CODING)  " -ForegroundColor Yellow
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "Membuka Google Chrome dengan simulasi device & Hot Reload..." -ForegroundColor Green
Write-Host "Ketik 'r' di terminal ini untuk Hot Reload setiap kali kode diubah!" -ForegroundColor Magenta
Write-Host "========================================" -ForegroundColor Cyan

Set-Location -Path "$PSScriptRoot\mobile-flutter"
flutter run -t lib/main_preview.dart -d chrome
