# Banner print script for GPU Panel
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class CF {
    [DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int n);
    [DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr h, out uint m);
    [DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr h, uint m);
    [DllImport("kernel32.dll")] public static extern bool SetConsoleOutputCP(uint cp);
}
public class Program {
    public static void Main() {
        const int STD_OUT = -11;
        const uint VT = 4u;
        var h = CF.GetStdHandle(STD_OUT); uint om;
        CF.GetConsoleMode(h, out om);
        CF.SetConsoleMode(h, om | VT);
        CF.SetConsoleOutputCP(65001);
    }
}
"@ -PassThru | Out-Null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ESC = [char]0x1b
$G = "${ESC}[92m"
$Y = "${ESC}[93m"
$M = "${ESC}[95m"
$R = "${ESC}[0m"
$B = [char]0x2588   # full block (hex escape avoids UTF-8 encoding issues in PS5)
$BSTR = $B.ToString()

$ArtLine1 = '               BBBBBB        BB    BB      BB        BB       BBBBBBBBBBB     '
$ArtLine2 = '              B              BB    BB        BB    BB               BB        '
$ArtLine3 = '              B              BBBBBBBB          BBBB                 BB        '
$ArtLine4 = '              B              BB    BB           BB              B   BB        '
$ArtLine5 = '               BBBBBB        BB    BB           BB               BBBBB        '


$ArtLine6  = '               BBBB   B      B      B   B     B    BBBBB      BBB     BBB   '
$ArtLine7  = '               B   B  B      B      B   B    BB        B     B   B   B   B  '
$ArtLine8  = '               BBBB   B      B      BBBBB     B       B       BBB     BBB   '
$ArtLine9  = '               B   B  B      B      B   B     B      B       B   B   B   B  '
$ArtLine10 = '               BBBB   BBBBB  BBBBB  B   B   BBBBB    B        BBB     BBB   '


# Display width (CJK=2, FULL_BLOCK=1, ASCII=1)
function Get-DW {
    param([string]$T)
    $w = 0
    foreach ($c in [char[]]$T) {
        $code = [int][char]$c
        if ($code -gt 127) { $w += 2 } else { $w += 1 }
    }
    return $w
}
# Art lines: padding = CW - art_width(FULL_BLOCK=1), where CW = max art total
$Art1Pad = 28
$Art2Pad = 28
$Art3Pad = 28
$Art4Pad = 28
$Art5Pad = 28

$BLLH1Pad = 30
$BLLH2Pad = 30
$BLLH3Pad = 30
$BLLH4Pad = 30
$BLLH5Pad = 30
$CW = 106
function Get-Pad {
    param([string]$Content)
    $dw = Get-DW $Content
    $pad = $CW - $dw
    if ($pad -lt 0) { $pad = 0 }
    return " " * $pad
}
# Border: 2 indent + 1(left FULL_BLOCK) + CW(106) + 1(right FULL_BLOCK) = 110
# Border fill: 108 full blocks
$BF = ($BSTR * 108)
function PrintContentLine {
    param([string]$LeftColor, [string]$Content, [string]$InternalColor, [string]$RightColor, [int]$CustomPad)
    # LeftColor = left border color, InternalColor = middle text color, RightColor = right border color
    if ($CustomPad -gt 0) {
        $pad = $CustomPad
        # Compensate for █ being double-width in some terminals: reduce padding by 1
        if ($Content.StartsWith($B)) { $pad-- }
        $padStr = " " * $pad
    } else {
        # padding for right border (right border char already accounted in CW)
        $pad = $CW - (Get-DW $Content) - 1
        if ($pad -lt 0) { $pad = 0 }
        $padStr = " " * $pad
    }
    Write-Host "${LeftColor}  ${B}${R}${InternalColor}${Content}${padStr}${RightColor}${B}${R}"
}
function PrintEmptyLine {
    param([string]$LeftColor, [string]$RightColor)
    $padStr = Get-Pad ''
    Write-Host "${LeftColor}  ${B}${R}${padStr}${RightColor}${B}${R}"
}
Write-Host ""
Write-Host "${G}  ${BF}${R}"
PrintEmptyLine $G $G
PrintEmptyLine $G $G
# CHYJ art
PrintContentLine $G ($ArtLine1 -replace 'B',$BSTR) $M $G $Art1Pad
PrintContentLine $G ($ArtLine2 -replace 'B',$BSTR) $M $G $Art2Pad
PrintContentLine $G ($ArtLine3 -replace 'B',$BSTR) $M $G $Art3Pad
PrintContentLine $G ($ArtLine4 -replace 'B',$BSTR) $M $G $Art4Pad
PrintContentLine $G ($ArtLine5 -replace 'B',$BSTR) $M $G $Art5Pad
# Middle gap (empty)
PrintEmptyLine $G $G
PrintEmptyLine $G $G
# BLLH1788 art
PrintContentLine $G ($ArtLine6 -replace 'B',$BSTR) $G $G $BLLH1Pad
PrintContentLine $G ($ArtLine7 -replace 'B',$BSTR) $G $G $BLLH2Pad
PrintContentLine $G ($ArtLine8 -replace 'B',$BSTR) $G $G $BLLH3Pad
PrintContentLine $G ($ArtLine9 -replace 'B',$BSTR) $G $G $BLLH4Pad
PrintContentLine $G ($ArtLine10 -replace 'B',$BSTR) $G $G $BLLH5Pad
# Two blank lines after BLLH1788
PrintEmptyLine $G $G
PrintEmptyLine $G $G
# Yellow text at bottom, right-aligned
$RightText = '                                       LOCAL AI WORKBENCH 1.3 - GPU - Panel@BLLH1788'
$RightPadL = 20   # left padding to push text right
$RightPadR = $CW - $RightPadL - (Get-DW $RightText)
if ($RightPadR -lt 0) { $RightPadR = 0 }
$LeftSpaces = " " * $RightPadL
$RightSpaces = " " * $RightPadR
Write-Host "${G}  ${B}${R}${Y}${LeftSpaces}${RightText}${R}${RightSpaces}${G}${B}${R}"
PrintEmptyLine $G $G
Write-Host "${G}  ${BF}${R}"
Write-Host ""
