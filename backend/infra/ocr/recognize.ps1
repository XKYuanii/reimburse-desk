param([string]$ImagePath, [switch]$FromStdin, [switch]$Layout, [int]$ScalePercent = 100,
      [ValidateSet(0,90,180,270)][int]$Rotation = 0, [ValidateRange(0,8)][int]$Exif = 0,
      [switch]$Probe, [switch]$Thumbnail, [switch]$EncodePng, [switch]$CheckImage,
      [ValidateRange(-1,12)][int]$PdfPage = -1, [switch]$Daemon)
$ErrorActionPreference = 'Stop'
$script:Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $script:Utf8NoBom
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]

function Stop-JobWithCode([int]$c) {
    throw [System.ApplicationException]::new("JOBEXIT:$c")
}

function Get-JobExitCode($err) {
    $ex = $err.Exception
    if ($ex -is [System.ApplicationException] -and $ex.Message.StartsWith('JOBEXIT:')) {
        return [int]$ex.Message.Substring(8)
    }
    return $null
}

$script:WaitOpMethod = $null
$script:WaitActionMethod = $null
foreach ($m in [System.WindowsRuntimeSystemExtensions].GetMethods()) {
    if ($m.Name -ne 'AsTask') { continue }
    $ps = $m.GetParameters()
    if ($ps.Length -ne 1) { continue }
    $pName = $ps[0].ParameterType.Name
    if ($null -eq $script:WaitOpMethod -and $m.IsGenericMethod -and $m.GetGenericArguments().Length -eq 1 -and $pName -eq 'IAsyncOperation`1') {
        $script:WaitOpMethod = $m
    } elseif ($null -eq $script:WaitActionMethod -and (-not $m.IsGenericMethod) -and $pName -eq 'IAsyncAction') {
        $script:WaitActionMethod = $m
    }
    if ($null -ne $script:WaitOpMethod -and $null -ne $script:WaitActionMethod) { break }
}

$script:GenericTaskCache = @{}
$script:OcrInit = $false
$script:PrimaryEngine = $null
$script:HasChinese = $false
$script:LatinEngine = $null
$script:OcrMaxDim = 0

function Wait-Operation($Operation, [Type]$ResultType) {
    $closed = $script:GenericTaskCache[$ResultType]
    if ($null -eq $closed) {
        $closed = $script:WaitOpMethod.MakeGenericMethod($ResultType)
        $script:GenericTaskCache[$ResultType] = $closed
    }
    $task = $closed.Invoke($null, @($Operation))
    $task.Wait()
    $task.Result
}

function Wait-Action($Operation) {
    $script:WaitActionMethod.Invoke($null, @($Operation)).Wait()
}

function Ensure-OcrEngines() {
    if ($script:OcrInit) { return ($null -ne $script:PrimaryEngine) }
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
    $languages = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    $chinese = $languages | Where-Object { $_.LanguageTag -like 'zh-*' } | Select-Object -First 1
    $engine = if ($chinese) { [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($chinese) } else { [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
    if (-not $engine) {
        $language = $chinese
        if (-not $language) { $language = $languages | Select-Object -First 1 }
        if ($language) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language) }
        if (-not $engine) { return $false }
    }
    $numericLanguage = $languages | Where-Object { $_.LanguageTag -like 'en-*' } | Select-Object -First 1
    $script:PrimaryEngine = $engine
    $script:HasChinese = [bool]$chinese
    $script:LatinEngine = if ($chinese -and $numericLanguage) { [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($numericLanguage) } else { $null }
    $script:OcrMaxDim = [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension
    $script:OcrInit = $true
    return $true
}

function Read-Pdf($inputStream, [int]$reqPdfPage, [IO.Stream]$outStream, [IO.StreamWriter]$writer) {
    $pdfType = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
    $pdf = Wait-Operation ($pdfType::LoadFromStreamAsync($inputStream)) $pdfType
    if (!$pdf.PageCount) { Stop-JobWithCode 3 }
    $count = [Math]::Min(12, [int]$pdf.PageCount)
    if ($reqPdfPage -gt $count) { Stop-JobWithCode 6 }
    $indices = if ($reqPdfPage) { $reqPdfPage - 1 } else { 0..($count - 1) }
    $sizes = foreach ($i in $indices) {
        $page = $pdf.GetPage($i)
        try {
            $size = $page.Size
            if ($size.Width -le 0 -or $size.Height -le 0) { Stop-JobWithCode 3 }
            $ratio = 2400 / [Math]::Max($size.Width, $size.Height)
            $w = [Math]::Max(1, [int][Math]::Round($size.Width * $ratio))
            $h = [Math]::Max(1, [int][Math]::Round($size.Height * $ratio))
            if (!$reqPdfPage) { @{width = $w; height = $h}; continue }
            $options = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]::new()
            $options.BitmapEncoderId = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::PngEncoderId
            # WinRT takes DIPs and uses the display scale even in a headless host.
            # Measure a small rendering before allocating the full bitmap.
            $options.DestinationWidth = 96
            $options.DestinationHeight = 96
            $probeStream = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]::new()
            try {
                Wait-Action ($page.RenderToStreamAsync($probeStream, $options))
                $probeStream.Seek(0)
                $probeDecoder = Wait-Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($probeStream)) ([Windows.Graphics.Imaging.BitmapDecoder])
                $pixelsPerDip = [Math]::Max($probeDecoder.PixelWidth, $probeDecoder.PixelHeight) / 96.0
            } finally { $probeStream.Dispose() }
            $options.DestinationWidth = [Math]::Max(1, [Math]::Floor($w / $pixelsPerDip))
            $options.DestinationHeight = [Math]::Max(1, [Math]::Floor($h / $pixelsPerDip))
            $output = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]::new()
            try {
                Wait-Action ($page.RenderToStreamAsync($output, $options))
                if ($output.Size -gt 32MB) { Stop-JobWithCode 4 }
                $output.Seek(0)
                [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($output).CopyTo($outStream)
            } finally { $output.Dispose() }
        } finally { $page.Dispose() }
    }
    if (!$reqPdfPage) {
        $writer.WriteLine((@{page_count = $pdf.PageCount; pages = @($sizes)} | ConvertTo-Json -Depth 3 -Compress))
    }
}

function New-Transform([int]$exifVal, [int]$degrees) {
    $t = [Windows.Graphics.Imaging.BitmapTransform, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::new()
    $base = @(0,0,0,180,180,270,90,90,270)[$exifVal]
    $t.Rotation = [Windows.Graphics.Imaging.BitmapRotation](([int](($base + $degrees) % 360)) / 90)
    if ($exifVal -in 2,4,5,7) { $t.Flip = [Windows.Graphics.Imaging.BitmapFlip]::Horizontal }
    return $t
}

function Read-Bitmap($decoder, [int]$exifVal, $transform) {
    $mode = if ($exifVal) { [Windows.Graphics.Imaging.ExifOrientationMode]::IgnoreExifOrientation }
            else { [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation }
    $op = $decoder.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
        [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied, $transform, $mode,
        [Windows.Graphics.Imaging.ColorManagementMode]::ColorManageToSRgb)
    Wait-Operation $op ([Windows.Graphics.Imaging.SoftwareBitmap])
}

function Invoke-Job([string]$reqPath, [bool]$reqStdin, [bool]$reqLayout, [int]$reqScale,
                    [int]$reqRotation, [int]$reqExif, [bool]$reqProbe, [bool]$reqThumb,
                    [bool]$reqEncodePng, [bool]$reqCheckImage, [int]$reqPdfPage,
                    [byte[]]$inputBytes, [IO.Stream]$outStream) {
    $stream = $null
    $buffer = $null
    $writer = [IO.StreamWriter]::new($outStream, $script:Utf8NoBom, 4096, $true)
    try {
        try {
            if ($reqStdin) {
                $buffer = if ($null -ne $inputBytes) { [IO.MemoryStream]::new($inputBytes, $false) } else { [IO.MemoryStream]::new() }
            } else {
                $fs = [IO.FileStream]::new($reqPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                try {
                    $fileLen = [long]$fs.Length
                    if ($fileLen -lt 0 -or $fileLen -gt 64MB) { Stop-JobWithCode 4 }
                    $len = [int]$fileLen
                    $pathBytes = [byte[]]::new($len)
                    $readOffset = 0
                    while ($readOffset -lt $len) {
                        $got = $fs.Read($pathBytes, $readOffset, $len - $readOffset)
                        if ($got -le 0) { break }
                        $readOffset += $got
                    }
                    if ($readOffset -ne $len) {
                        [Array]::Resize([ref]$pathBytes, $readOffset)
                    }
                } finally {
                    $fs.Dispose()
                }
                $buffer = [IO.MemoryStream]::new($pathBytes, $false)
            }
            $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($buffer)
            if ($reqPdfPage -ge 0) {
                Read-Pdf $stream $reqPdfPage $outStream $writer
                Stop-JobWithCode 0
            }
            $decoder = Wait-Operation ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        } catch {
            if ($null -ne (Get-JobExitCode $_)) { throw }
            Stop-JobWithCode 3
        }

        $rawWidth = [long]$decoder.PixelWidth
        $rawHeight = [long]$decoder.PixelHeight
        if ($rawWidth -le 0 -or $rawHeight -le 0 -or [Math]::Max($rawWidth, $rawHeight) -gt 32768 -or
            $rawWidth * $rawHeight -gt 32000000) { Stop-JobWithCode 4 }
        if ($decoder.FrameCount -ne 1) { Stop-JobWithCode 5 }
        if ($reqEncodePng -or $reqCheckImage) {
            $transform = New-Transform $reqExif $reqRotation
            if ($reqCheckImage) { $transform.ScaledWidth = 1; $transform.ScaledHeight = 1 }
            try { $bitmap = Read-Bitmap $decoder $reqExif $transform } catch {
                if ($null -ne (Get-JobExitCode $_)) { throw }
                Stop-JobWithCode 3
            }
            try {
                if ($reqEncodePng) {
                    $output = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]::new()
                    try {
                        $encoderType = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
                        $encoder = Wait-Operation ($encoderType::CreateAsync($encoderType::PngEncoderId, $output)) $encoderType
                        $encoder.SetSoftwareBitmap($bitmap)
                        Wait-Action ($encoder.FlushAsync())
                        if ($output.Size -gt 64MB) { Stop-JobWithCode 4 }
                        $output.Seek(0)
                        [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($output).CopyTo($outStream)
                    } finally { $output.Dispose() }
                }
            } finally { $bitmap.Dispose() }
            Stop-JobWithCode 0
        }

        if (-not (Ensure-OcrEngines)) { Stop-JobWithCode 2 }
        $engine = $script:PrimaryEngine
        $numericEngine = if ($reqLayout) { $script:LatinEngine } else { $null }
        $limit = $script:OcrMaxDim
        $step = $limit - 64
        $angles = if ($reqProbe) { 90,180,270 } else { $reqRotation }
        foreach ($angle in $angles) {
            if ($reqProbe) { $writer.WriteLine("ANGLE $angle") }
            $ratio = if ($reqProbe -or $reqThumb) { [Math]::Min(1, [Math]::Min($limit, 1600) / [Math]::Max($rawWidth, $rawHeight)) }
                     else { $reqScale / 100 }
            $sw = [Math]::Max(1, [int]($rawWidth * $ratio))
            $sh = [Math]::Max(1, [int]($rawHeight * $ratio))
            $transform = New-Transform $reqExif $angle
            if ($reqExif) {
                $swap = [int]$transform.Rotation % 2
            } else {
                $swap = ($decoder.OrientedPixelWidth -ne $rawWidth) -xor ($angle -in 90,270)
            }
            $width, $height = if ($swap) { $sh, $sw } else { $sw, $sh }
            if ($step -le 0 -or [Math]::Ceiling($width / $step) * [Math]::Ceiling($height / $step) -gt 32) { Stop-JobWithCode 4 }
            if ($reqScale -ne 100 -and ($reqScale -notin 55,75,125 -or
                [Math]::Max($rawWidth, $rawHeight) -gt $step -or [Math]::Max($sw, $sh) -gt $limit)) { Stop-JobWithCode 4 }
            if ($ratio -ne 1) { $transform.ScaledWidth = $sw; $transform.ScaledHeight = $sh }
            $wordCount = 0
            for ($y = 0; $y -lt $height; $y += $step) {
                for ($x = 0; $x -lt $width; $x += $step) {
                    $bounds = [Windows.Graphics.Imaging.BitmapBounds, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::new()
                    $bounds.X = $x; $bounds.Y = $y
                    $bounds.Width = [Math]::Min($limit, $width - $x)
                    $bounds.Height = [Math]::Min($limit, $height - $y)
                    $transform.Bounds = $bounds
                    try { $bitmap = Read-Bitmap $decoder $reqExif $transform } catch {
                        if ($null -ne (Get-JobExitCode $_)) { throw }
                        Stop-JobWithCode 3
                    }
                    try {
                        $result = Wait-Operation ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                        foreach ($line in $result.Lines) {
                            $wordCount += @($line.Words).Length
                            if ($wordCount -gt 16000) { Stop-JobWithCode 4 }
                            if (!$reqLayout) { $writer.WriteLine($line.Text); continue }
                            foreach ($word in $line.Words) {
                                $r = $word.BoundingRect
                                $writer.WriteLine(("{0}`t{1}`t{2}`t{3}`t{4}" -f ([int]$r.X + $x), ([int]$r.Y + $y), ([int]$r.Width), ([int]$r.Height), $word.Text))
                            }
                        }
                        if ($numericEngine) {
                            $numeric = Wait-Operation ($numericEngine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
                            foreach ($line in $numeric.Lines) {
                                $wordCount += @($line.Words).Length
                                if ($wordCount -gt 16000) { Stop-JobWithCode 4 }
                                foreach ($word in $line.Words) {
                                    if ($word.Text -notmatch '^(?:[^0-9A-Za-z]{0,2}[Yy]?[0-9]{1,9}\.[0-9]{1,2}|[Yy\u00a5\uffe5][0-9]{1,6}|20[0-9]{2}[-/.][0-9]{1,2}[-/.][0-9]{1,2})$') { continue }
                                    $r = $word.BoundingRect
                                    $writer.WriteLine(("@{0}`t{1}`t{2}`t{3}`t{4}" -f ([int]$r.X + $x), ([int]$r.Y + $y), ([int]$r.Width), ([int]$r.Height), $word.Text))
                                }
                            }
                        }
                    } finally { $bitmap.Dispose() }
                    if ($x + $limit -ge $width) { break }
                }
                if ($y + $limit -ge $height) { break }
            }
        }
        return 0
    } catch {
        $jc = Get-JobExitCode $_
        if ($null -ne $jc) { return $jc }
        return 1
    } finally {
        $writer.Flush()
        $writer.Dispose()
        if ($null -ne $stream) { $stream.Dispose() }
        if ($null -ne $buffer) { $buffer.Dispose() }
    }
}

function Read-Exact([IO.Stream]$s, [int]$count) {
    $buf = [byte[]]::new($count)
    $offset = 0
    while ($offset -lt $count) {
        $n = $s.Read($buf, $offset, $count - $offset)
        if ($n -le 0) {
            if ($offset -eq 0) { return $null }
            throw [IO.EndOfStreamException]::new()
        }
        $offset += $n
    }
    return ,$buf
}

if (-not $Daemon) {
    $inData = $null
    if ($FromStdin) {
        $ms = [IO.MemoryStream]::new()
        [Console]::OpenStandardInput().CopyTo($ms)
        $inData = $ms.ToArray()
        $ms.Dispose()
    }
    $stdOut = [Console]::OpenStandardOutput()
    $exitCode = Invoke-Job $ImagePath ([bool]$FromStdin) ([bool]$Layout) $ScalePercent $Rotation $Exif ([bool]$Probe) ([bool]$Thumbnail) ([bool]$EncodePng) ([bool]$CheckImage) $PdfPage $inData $stdOut
    $stdOut.Flush()
    exit $exitCode
}

$rawIn = [Console]::OpenStandardInput()
$rawOut = [Console]::OpenStandardOutput()
$readyMagic = [System.Text.Encoding]::ASCII.GetBytes('RDY1')
$respMagic = [System.Text.Encoding]::ASCII.GetBytes('RSP1')
$rawOut.Write($readyMagic, 0, 4)
$rawOut.Flush()

while ($true) {
    $lenBytes = Read-Exact $rawIn 4
    if ($null -eq $lenBytes) { exit 0 }
    $hdrLen = [BitConverter]::ToInt32($lenBytes, 0)
    if ($hdrLen -eq 0) { exit 0 }
    if ($hdrLen -lt 0 -or $hdrLen -gt 65536) { exit 1 }
    $hdrBytes = Read-Exact $rawIn $hdrLen
    if ($null -eq $hdrBytes) { exit 1 }
    $p = $script:Utf8NoBom.GetString($hdrBytes).Split("`t")
    if ($p.Length -ne 11) { exit 1 }

    $dataLenBytes = Read-Exact $rawIn 4
    if ($null -eq $dataLenBytes) { exit 1 }
    $dataLen = [BitConverter]::ToInt32($dataLenBytes, 0)
    if ($dataLen -lt 0 -or $dataLen -gt 67108864) { exit 1 }
    $payloadIn = if ($dataLen -gt 0) { Read-Exact $rawIn $dataLen } else { [byte[]]::new(0) }

    $outMem = [IO.MemoryStream]::new()
    try {
        $code = Invoke-Job $p[0] ($p[1] -eq '1') ($p[2] -eq '1') ([int]$p[3]) `
            ([int]$p[4]) ([int]$p[5]) ($p[6] -eq '1') ($p[7] -eq '1') `
            ($p[8] -eq '1') ($p[9] -eq '1') ([int]$p[10]) $payloadIn $outMem
        $outBytes = $outMem.ToArray()
    } finally {
        $outMem.Dispose()
        $outMem = $null
    }
    $hdrBytes = $null
    $payloadIn = $null
    $codeBytes = [BitConverter]::GetBytes([int]$code)
    $outLenBytes = [BitConverter]::GetBytes([int]$outBytes.Length)
    $rawOut.Write($respMagic, 0, 4)
    $rawOut.Write($codeBytes, 0, 4)
    $rawOut.Write($outLenBytes, 0, 4)
    if ($outBytes.Length -gt 0) {
        $rawOut.Write($outBytes, 0, $outBytes.Length)
    }
    $rawOut.Flush()
    $outBytes = $null
}
