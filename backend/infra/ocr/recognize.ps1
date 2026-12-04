param([string]$ImagePath, [switch]$FromStdin, [switch]$Layout, [int]$ScalePercent = 100,
      [ValidateSet(0,90,180,270)][int]$Rotation = 0, [ValidateRange(0,8)][int]$Exif = 0,
      [switch]$Probe, [switch]$Thumbnail, [switch]$EncodePng, [switch]$CheckImage,
      [ValidateRange(-1,12)][int]$PdfPage = -1)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$method = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Length -eq 1 -and
    $_.GetParameters().Length -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Wait-Operation($Operation, [Type]$ResultType) {
    $task = $method.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $task.Wait()
    $task.Result
}
function Wait-Action($Operation) {
    $action = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and !$_.IsGenericMethod -and $_.GetParameters().Length -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
    } | Select-Object -First 1
    $action.Invoke($null,@($Operation)).Wait()
}
function Read-Pdf($inputStream) {
    $pdfType = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
    $pdf = Wait-Operation ($pdfType::LoadFromStreamAsync($inputStream)) $pdfType
    if (!$pdf.PageCount) { exit 3 }
    $count = [Math]::Min(12,[int]$pdf.PageCount)
    if ($PdfPage -gt $count) { exit 6 }
    $indices = if ($PdfPage) { $PdfPage - 1 } else { 0..($count-1) }
    $sizes = foreach ($i in $indices) {
        $page = $pdf.GetPage($i)
        try {
            $size = $page.Size
            if ($size.Width -le 0 -or $size.Height -le 0) { exit 3 }
            $ratio = 2400 / [Math]::Max($size.Width,$size.Height)
            $w = [Math]::Max(1,[int][Math]::Round($size.Width * $ratio))
            $h = [Math]::Max(1,[int][Math]::Round($size.Height * $ratio))
            if (!$PdfPage) { @{width=$w; height=$h}; continue }
            $options = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]::new()
            $options.BitmapEncoderId = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::PngEncoderId
            # WinRT takes DIPs and uses the display scale even in a headless host.
            # Measure a small rendering before allocating the full bitmap.
            $options.DestinationWidth = 96
            $options.DestinationHeight = 96
            $probeStream = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]::new()
            try {
                Wait-Action ($page.RenderToStreamAsync($probeStream,$options))
                $probeStream.Seek(0)
                $probeDecoder = Wait-Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($probeStream)) ([Windows.Graphics.Imaging.BitmapDecoder])
                $pixelsPerDip = [Math]::Max($probeDecoder.PixelWidth,$probeDecoder.PixelHeight) / 96.0
            } finally { $probeStream.Dispose() }
            $options.DestinationWidth = [Math]::Max(1,[Math]::Floor($w / $pixelsPerDip))
            $options.DestinationHeight = [Math]::Max(1,[Math]::Floor($h / $pixelsPerDip))
            $output = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]::new()
            try {
                Wait-Action ($page.RenderToStreamAsync($output,$options))
                if ($output.Size -gt 32MB) { exit 4 }
                $output.Seek(0)
                [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($output).CopyTo([Console]::OpenStandardOutput())
            } finally { $output.Dispose() }
        } finally { $page.Dispose() }
    }
    if (!$PdfPage) {
        [Console]::WriteLine((@{page_count=$pdf.PageCount; pages=@($sizes)} | ConvertTo-Json -Depth 3 -Compress))
    }
}
function New-Transform([int]$degrees) {
    $t = [Windows.Graphics.Imaging.BitmapTransform, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::new()
    $base = @(0,0,0,180,180,270,90,90,270)[$Exif]
    $t.Rotation = [Windows.Graphics.Imaging.BitmapRotation](([int](($base + $degrees) % 360)) / 90)
    if ($Exif -in 2,4,5,7) { $t.Flip = [Windows.Graphics.Imaging.BitmapFlip]::Horizontal }
    return $t
}
function Read-Bitmap($transform) {
    $mode = if ($Exif) { [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation }
            else { [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation }
    $op = $decoder.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
        [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied, $transform, $mode,
        [Windows.Graphics.Imaging.ColorManagementMode]::ColorManageToSRgb)
    Wait-Operation $op ([Windows.Graphics.Imaging.SoftwareBitmap])
}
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
        if ($PdfPage -ge 0) { Read-Pdf $stream; exit 0 }
        $decoder = Wait-Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    } catch { exit 3 }

    $rawWidth = [long]$decoder.PixelWidth
    $rawHeight = [long]$decoder.PixelHeight
    if ($rawWidth -le 0 -or $rawHeight -le 0 -or [Math]::Max($rawWidth,$rawHeight) -gt 32768 -or
        $rawWidth*$rawHeight -gt 32000000) { exit 4 }
    if ($decoder.FrameCount -ne 1) { exit 5 }
    if ($EncodePng -or $CheckImage) {
        $transform = New-Transform $Rotation
        if ($CheckImage) { $transform.ScaledWidth = 1; $transform.ScaledHeight = 1 }
        $bitmap = Read-Bitmap $transform
        try {
            if ($EncodePng) {
                $output = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]::new()
                try {
                    $encoderType = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
                    $encoder = Wait-Operation ($encoderType::CreateAsync($encoderType::PngEncoderId,$output)) $encoderType
                    $encoder.SetSoftwareBitmap($bitmap)
                    Wait-Action ($encoder.FlushAsync())
                    if ($output.Size -gt 64MB) { exit 4 }
                    $output.Seek(0)
                    [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($output).CopyTo([Console]::OpenStandardOutput())
                } finally { $output.Dispose() }
            }
        } finally { $bitmap.Dispose() }
        exit 0
    }
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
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

    $limit = [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension
    $step = $limit - 64
    $angles = if ($Probe) { 90,180,270 } else { $Rotation }
    foreach ($angle in $angles) {
        if ($Probe) { [Console]::WriteLine("ANGLE $angle") }
        $ratio = if ($Probe -or $Thumbnail) { [Math]::Min(1, [Math]::Min($limit,1600) / [Math]::Max($rawWidth,$rawHeight)) }
                 else { $ScalePercent / 100 }
        $sw = [Math]::Max(1,[int]($rawWidth*$ratio))
        $sh = [Math]::Max(1,[int]($rawHeight*$ratio))
        $transform = New-Transform $angle
        if ($Exif) {
            $swap = [int]$transform.Rotation % 2
        } else {
            $swap = ($decoder.OrientedPixelWidth -ne $rawWidth) -xor ($angle -in 90,270)
        }
        $width,$height = if ($swap) { $sh,$sw } else { $sw,$sh }
        if ($step -le 0 -or [Math]::Ceiling($width/$step)*[Math]::Ceiling($height/$step) -gt 32) { exit 4 }
        if ($ScalePercent -ne 100 -and ($ScalePercent -notin 55,75,125 -or
            [Math]::Max($rawWidth,$rawHeight) -gt $step -or [Math]::Max($sw,$sh) -gt $limit)) { exit 4 }
        if ($ratio -ne 1) { $transform.ScaledWidth = $sw; $transform.ScaledHeight = $sh }
        $wordCount = 0
        for ($y = 0; $y -lt $height; $y += $step) {
            for ($x = 0; $x -lt $width; $x += $step) {
                $bounds = [Windows.Graphics.Imaging.BitmapBounds, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::new()
                $bounds.X = $x; $bounds.Y = $y
                $bounds.Width = [Math]::Min($limit, $width-$x)
                $bounds.Height = [Math]::Min($limit, $height-$y)
                $transform.Bounds = $bounds
                try { $bitmap = Read-Bitmap $transform } catch { exit 3 }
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
                if ($x + $limit -ge $width) { break }
            }
            if ($y + $limit -ge $height) { break }
        }
    }
} finally {
    if ($null -ne $stream) { $stream.Dispose() }
}
