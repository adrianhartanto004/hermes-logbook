# Read text from images with the OCR engine built into Windows 10/11 (offline, no network).
# Part of hermes-logbook. Called by logbook_ocr.py; reads only the images listed in -ListFile.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File ocr_windows.ps1 -ListFile <paths.txt> -OutFile <result.json>
# paths.txt: one image path per line (UTF-8). result.json: {"<path>": "<text>" | null}
param(
    [Parameter(Mandatory = $true)][string]$ListFile,
    [Parameter(Mandatory = $true)][string]$OutFile
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]

$asTaskGeneric = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1

function Await($op, [Type]$type) {
    $task = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
    $null = $task.Wait(-1)
    $task.Result
}

$result = @{}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    [Console]::Error.WriteLine("No Windows OCR language is installed; screenshots will have no searchable text.")
} else {
    $maxDim = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
    foreach ($path in (Get-Content -LiteralPath $ListFile -Encoding UTF8)) {
        if (-not $path.Trim()) { continue }
        $stream = $null
        try {
            $winPath = [System.IO.Path]::GetFullPath(($path -replace '/', '\'))  # StorageFile rejects '/'
            $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($winPath)) ([Windows.Storage.StorageFile])
            $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $w = $decoder.PixelWidth; $h = $decoder.PixelHeight
            if ($w -gt $maxDim -or $h -gt $maxDim) {
                # Too big for the OCR engine: scale down, keeping the aspect ratio
                $scale = [Math]::Min($maxDim / $w, $maxDim / $h)
                $t = New-Object Windows.Graphics.Imaging.BitmapTransform
                $t.ScaledWidth = [uint32][Math]::Floor($w * $scale)
                $t.ScaledHeight = [uint32][Math]::Floor($h * $scale)
                $bitmap = Await ($decoder.GetSoftwareBitmapAsync(
                        [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
                        [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied, $t,
                        [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation,
                        [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
            } else {
                $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            }
            $ocr = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            $result[$path] = (($ocr.Lines | ForEach-Object { $_.Text }) -join "`n")
        } catch {
            $result[$path] = $null
            $e = $_.Exception; while ($e.InnerException) { $e = $e.InnerException }
            [Console]::Error.WriteLine("OCR failed for one image: $($e.GetType().Name)")
        } finally {
            if ($stream) { $stream.Dispose() }
        }
    }
}

$json = $result | ConvertTo-Json -Compress -Depth 3
if (-not $json) { $json = '{}' }
[System.IO.File]::WriteAllText($OutFile, $json, (New-Object System.Text.UTF8Encoding($false)))
