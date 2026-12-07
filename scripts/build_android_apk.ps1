$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$AndroidDir = Join-Path $RepoRoot "android"
$DistDir = Join-Path $RepoRoot "dist"
$ToolsDir = Join-Path $env:USERPROFILE ".jarvis-android-tools"
$JdkDir = Join-Path $ToolsDir "temurin-17"
$GradleHome = Join-Path $ToolsDir "gradle-8.11.1"
$SdkDir = if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { Join-Path $env:LOCALAPPDATA "Android\Sdk" }

if (-not (Test-Path $SdkDir)) {
    throw "Android SDK no encontrado en $SdkDir"
}

New-Item -ItemType Directory -Force -Path $ToolsDir, $DistDir | Out-Null

function Find-Javac {
    $cmd = Get-Command javac.exe -ErrorAction SilentlyContinue
    if ($cmd) { return (Split-Path (Split-Path $cmd.Source)) }
    if (Test-Path (Join-Path $JdkDir "bin\javac.exe")) { return $JdkDir }
    $found = Get-ChildItem -Path $JdkDir -Filter "javac.exe" -Recurse -Depth 3 -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found) { return (Split-Path (Split-Path $found.FullName)) }
    return $null
}

$JavaHome = Find-Javac
if (-not $JavaHome) {
    Write-Host "[1/4] Descargando Eclipse Temurin JDK 17 portable..."
    $jdkZip = Join-Path $ToolsDir "temurin17.zip"
    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -Uri "https://api.adoptium.net/v3/binary/latest/17/ga/windows/x64/jdk/hotspot/normal/eclipse" -OutFile $jdkZip -UseBasicParsing
    $extractTmp = Join-Path $ToolsDir "jdk-extract"
    if (Test-Path $extractTmp) { Remove-Item $extractTmp -Recurse -Force }
    Expand-Archive -Path $jdkZip -DestinationPath $extractTmp -Force
    $inner = Get-ChildItem -Path $extractTmp -Directory | Select-Object -First 1
    if (Test-Path $JdkDir) { Remove-Item $JdkDir -Recurse -Force }
    Move-Item -Path $inner.FullName -Destination $JdkDir
    Remove-Item $extractTmp -Recurse -Force
    Remove-Item $jdkZip -Force
    $JavaHome = $JdkDir
}

$env:JAVA_HOME = $JavaHome
$env:ANDROID_HOME = $SdkDir
$env:PATH = "$JavaHome\bin;$SdkDir\platform-tools;$env:PATH"
Write-Host "[JDK] JAVA_HOME=$JavaHome"
& "$JavaHome\bin\javac.exe" -version

$escapedSdk = $SdkDir.Replace("\", "\\").Replace(":", "\:")
Set-Content -Path (Join-Path $AndroidDir "local.properties") -Value "sdk.dir=$escapedSdk" -Encoding ASCII

$gradlew = Join-Path $AndroidDir "gradlew.bat"
if (-not (Test-Path $gradlew)) {
    $gradleBat = Join-Path $GradleHome "bin\gradle.bat"
    if (-not (Test-Path $gradleBat)) {
        Write-Host "[2/4] Descargando Gradle 8.11.1 para generar gradlew..."
        $gZip = Join-Path $ToolsDir "gradle-8.11.1-bin.zip"
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri "https://services.gradle.org/distributions/gradle-8.11.1-bin.zip" -OutFile $gZip -UseBasicParsing
        $gTmp = Join-Path $ToolsDir "gradle-extract"
        if (Test-Path $gTmp) { Remove-Item $gTmp -Recurse -Force }
        Expand-Archive -Path $gZip -DestinationPath $gTmp -Force
        if (Test-Path $GradleHome) { Remove-Item $GradleHome -Recurse -Force }
        Move-Item -Path (Join-Path $gTmp "gradle-8.11.1") -Destination $GradleHome
        Remove-Item $gTmp -Recurse -Force
        Remove-Item $gZip -Force
    }
    Push-Location $AndroidDir
    try {
        & $gradleBat wrapper --gradle-version 8.11.1 --no-daemon
        if ($LASTEXITCODE -ne 0) { throw "Falló gradle wrapper ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}

Push-Location $AndroidDir
try {
    Write-Host "[3/4] Ejecutando pruebas unitarias Android (testDebugUnitTest)..."
    & $gradlew testDebugUnitTest --no-daemon
    if ($LASTEXITCODE -ne 0) { throw "Falló testDebugUnitTest ($LASTEXITCODE)" }

    Write-Host "[4/4] Compilando APK (assembleDebug)..."
    & $gradlew assembleDebug --no-daemon
    if ($LASTEXITCODE -ne 0) { throw "Falló assembleDebug ($LASTEXITCODE)" }
} finally {
    Pop-Location
}

$srcApk = Join-Path $AndroidDir "app\build\outputs\apk\debug\app-debug.apk"
if (-not (Test-Path $srcApk)) {
    throw "APK no generado en $srcApk"
}
$outApk = Join-Path $DistDir "JARVIS-Mobile-Hybrid-debug.apk"
Copy-Item -Path $srcApk -Destination $outApk -Force
$sizeMb = [math]::Round((Get-Item $outApk).Length / 1MB, 2)
Write-Host "[OK] APK generado: $outApk ($sizeMb MB)"

$apkanalyzer = Join-Path $SdkDir "cmdline-tools\latest\bin\apkanalyzer.bat"
if (Test-Path $apkanalyzer) {
    $appId = & $apkanalyzer manifest application-id $outApk
    $minSdk = & $apkanalyzer manifest min-sdk $outApk
    $targetSdk = & $apkanalyzer manifest target-sdk $outApk
    Write-Host "[APK] applicationId=$appId minSdk=$minSdk targetSdk=$targetSdk"
}
