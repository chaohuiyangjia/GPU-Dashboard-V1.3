# Banner print script for XiaolianDao 1.3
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
$W = "${ESC}[97m"
$M = "${ESC}[95m"
$R = "${ESC}[0m"
$B = [string][char]0x2588  # border char U+2588
# Display width (CJK=2, █=1, ASCII=1)
function Get-DW {
    param([string]$T)
    $w = 0
    foreach ($c in [char[]]$T) {
        $code = [int][char]$c
        if ($code -gt 127) { $w += 2 } else { $w += 1 }
    }
    return $w
}
# Art lines: padding = CW - art_width(█=1), where CW = max art total
# Art widths (█=1): L1=63, L2=63, L3=63, L4=64, L5=60
# orig pad: 15, 41, 37, 42, 35
# totals: 78, 104, 100, 106, 95
# 从当前trim反算art_disp_width: visible=108/108/109/107/111, ArtPad=33/33/33/32/36
# art_disp_width = trim - ArtPad - 14
# L4=61, L5=61, L6=62, L7=61, L8=61
# 目标visible=110, ArtPad = 96 - art_disp_width
$Art1Pad = 28
$Art2Pad = 28
$Art3Pad = 28
$Art4Pad = 28
$Art5Pad = 28
# BLLH1788: 当前trim=100/104/103/100/100, ArtPad=24/29/27/24/24
# art_disp_width = trim - ArtPad - 14
# L12=62, L13=61, L14=62, L15=62, L16=62
# 目标visible=110, ArtPad = 96 - art_disp_width
$BLLH1Pad = 34
$BLLH2Pad = 34
$BLLH3Pad = 34
$BLLH4Pad = 34
$BLLH5Pad = 34
$CW = 106
function Get-Pad {
    param([string]$Content)
    $dw = Get-DW $Content
    $pad = $CW - $dw
    if ($pad -lt 0) { $pad = 0 }
    return " " * $pad
}
# Border: 2 indent + 1(left █) + CW(106) + 1(right █) = 110
# Border fill: 108 █
$BF = $B * 108
function PrintContentLine {
    param([string]$LeftColor, [string]$Content, [string]$InternalColor, [string]$RightColor, [int]$CustomPad)
    # LeftColor = 左边框颜色, InternalColor = 中间文字颜色, RightColor = 右边框颜色
    if ($CustomPad -gt 0) {
        $padStr = " " * $CustomPad
    } else {
        # 扣内部转义码显示宽度1（右边框的转义码已在原公式中通过CW隐含处理）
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
PrintContentLine $G '               ███████       ██    ██      ██        ██       ███████████     ' $M $G $Art1Pad
PrintContentLine $G '              █              ██    ██        ██    ██               ██        ' $M $G $Art2Pad
PrintContentLine $G '              █              ████████          ████                 ██        ' $M $G $Art3Pad
PrintContentLine $G '              █              ██    ██           ██              █   ██        ' $M $G $Art4Pad
PrintContentLine $G '               ███████       ██    ██           ██               ████         ' $M $G $Art5Pad
PrintEmptyLine $G $G
PrintEmptyLine $G $G
PrintEmptyLine $G $G
PrintContentLine $G '               █████  █      █      █   █    █    █████    ███    ███   ' $G $G $BLLH1Pad
PrintContentLine $G '               █   █  █      █      █   █   ██        █   █   █  █   █  ' $G $G $BLLH2Pad
PrintContentLine $G '               █████  █      █      █████    █       █     ███    ███   ' $G $G $BLLH3Pad
PrintContentLine $G '               █   █  █      █      █   █    █      █     █   █  █   █  ' $G $G $BLLH4Pad
PrintContentLine $G '               █████  █████  █████  █   █  █████    █      ███    ███   ' $G $G $BLLH5Pad
PrintEmptyLine $G $G
PrintContentLine $G '                           小镰刀1.3后台终端 http://127.0.0.1:17880' $G $G 39
PrintEmptyLine $G $G
Write-Host "${G}  ${BF}${R}"
Write-Host ""
Write-Host "${G}《小镰刀1.3》终端后台已启动: http://127.0.0.1:17880${R}"
Write-Host "${G}小镰刀1.3 启动中...${R}"
Write-Host "${G}终端后台已启动: http://127.0.0.1:17880 ${R}"
Write-Host ""
Write-Host "温馨提示：再需要终端后台时请不要关闭此窗口"
Write-Host "否则服务暂停，可以最小化窗口！"
Write-Host "不需要面板时，可以随时关闭~"
