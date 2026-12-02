param([string]$ImagePath, [switch]$FromStdin, [switch]$Layout, [int]$ScalePercent = 100)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$method = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Length -eq 1 -and
    $_.GetParameters().Length -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Wait-Operation($Operation, [Type]$ResultType) {
    $task = $method.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $task.Wait()
    $task.Result
}
$chinese = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | Where-Object { $_.LanguageTag -like 'zh-*' } | Select-Object -First 1
$engine = if ($chinese) { [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($chinese) } else { [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (-not $engine) {
    $languages = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    $language = $languages | Where-Object { $_.LanguageTag -like 'zh-*' } | Select-Object -First 1
    if (-not $language) { $language = $languages | Select-Object -First 1 }
    if ($language) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language) }
    if (-not $engine) { exit 2 }
}

# A Latin recognizer preserves small decimal points and ISO dates that a
# Chinese language pack often segments into separate glyphs.
$numericLanguage = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | Where-Object { $_.LanguageTag -like 'en-*' } | Select-Object -First 1
$numericEngine = if ($Layout -and $chinese -and $numericLanguage) { [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($numericLanguage) }
$stream = $null
try {
    try {
        if ($FromStdin) {
            $buffer = [IO.MemoryStream]::new()
            [Console]::OpenStandardInput().CopyTo($buffer)
            $buffer.Position = 0
            $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($buffer)
        } else {
            $file = Wait-Operation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
            $stream = Wait-Operation ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        }
        $decoder = Wait-Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    } catch { exit 3 }

    # Recognize long screenshots at their original resolution. Overlap adjacent
    # strips so that text crossing their boundary is present in a complete strip.
    $limit = [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension
    $step = $limit - 64
    $width = [long]$decoder.OrientedPixelWidth
    $height = [long]$decoder.OrientedPixelHeight
    if ($width -le 0 -or $height -le 0 -or $width -gt 32768 -or $height -gt 32768 -or
        $width*$height -gt 32000000 -or $step -le 0 -or
        [Math]::Ceiling($width/$step)*[Math]::Ceiling($height/$step) -gt 32) { exit 4 }
    $wordCount = 0
    for ($y = 0; $y -lt $decoder.OrientedPixelHeight; $y += $step) {
        for ($x = 0; $x -lt $decoder.OrientedPixelWidth; $x += $step) {
            $bounds = [Windows.Graphics.Imaging.BitmapBounds, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::new()
            $bounds.X = $x
            $bounds.Y = $y
            $bounds.Width = [Math]::Min($limit, [int]$decoder.OrientedPixelWidth - $x)
            $bounds.Height = [Math]::Min($limit, [int]$decoder.OrientedPixelHeight - $y)
            $transform = [Windows.Graphics.Imaging.BitmapTransform, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::new()
            if ($ScalePercent -eq 100) {
                $transform.Bounds = $bounds
            } else {
                # Secondary reads use one whole image, so every OCR box is in the same coordinate system.
                $scaledWidth = [int]($width * $ScalePercent / 100)
                $scaledHeight = [int]($height * $ScalePercent / 100)
                if ($ScalePercent -notin 55,75,125 -or $width -gt $step -or $height -gt $step -or
                    $scaledWidth -lt 1 -or $scaledHeight -lt 1 -or [Math]::Max($scaledWidth,$scaledHeight) -gt $limit) { exit 4 }
                $transform.ScaledWidth = $scaledWidth
                $transform.ScaledHeight = $scaledHeight
            }
            try {
                $operation = $decoder.GetSoftwareBitmapAsync(
                    [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied,
                    $transform, [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation,
                    [Windows.Graphics.Imaging.ColorManagementMode]::ColorManageToSRgb)
                $bitmap = Wait-Operation $operation ([Windows.Graphics.Imaging.SoftwareBitmap])
            } catch { exit 3 }
            try {
                $result = Wait-Operation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                foreach ($line in $result.Lines) {
                    $wordCount += @($line.Words).Length
                    if ($wordCount -gt 16000) { exit 4 }
                    if (!$Layout) { [Console]::WriteLine($line.Text); continue }
                    foreach ($word in $line.Words) {
                        $r = $word.BoundingRect
                        [Console]::WriteLine(("{0}`t{1}`t{2}`t{3}`t{4}" -f ([int]$r.X+$x), ([int]$r.Y+$y), ([int]$r.Width), ([int]$r.Height), $word.Text))
                    }
                }
                if ($numericEngine) {
                    $numeric = Wait-Operation ($numericEngine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                    foreach ($line in $numeric.Lines) {
                        $wordCount += @($line.Words).Length
                        if ($wordCount -gt 16000) { exit 4 }
                        foreach ($word in $line.Words) {
                            if ($word.Text -notmatch '^(?:[^0-9A-Za-z]{0,2}[Yy]?[0-9]{1,9}\.[0-9]{1,2}|[Yy\u00a5\uffe5][0-9]{1,6}|20[0-9]{2}[-/.][0-9]{1,2}[-/.][0-9]{1,2})$') { continue }
                            $r = $word.BoundingRect
                            [Console]::WriteLine(("@{0}`t{1}`t{2}`t{3}`t{4}" -f ([int]$r.X+$x), ([int]$r.Y+$y), ([int]$r.Width), ([int]$r.Height), $word.Text))
                        }
                    }
                }
            } finally { $bitmap.Dispose() }
            if ($x + $limit -ge $decoder.OrientedPixelWidth) { break }
        }
        if ($y + $limit -ge $decoder.OrientedPixelHeight) { break }
    }
} finally {
    if ($null -ne $stream) { $stream.Dispose() }
}
