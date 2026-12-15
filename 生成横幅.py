# -*- coding: utf-8 -*-
import os

base = r'd:\桌面\伯灵开发助手\本地AI——llama server工作台\GPU显卡运行情况\GPU显卡仪表盘V1.2'
art_lines = [
    '               ███████       ██    ██      ██        ██       ███████████    ',
    '              █              ██    ██        ██    ██               ██       ',
    '              █              ████████          ████                 ██       ',
    '              █              ██    ██           ██              █   ██       ',
    '               ███████       ██    ██           ██               ████        ',
    '',
    '',
    '',
    '               █████  █      █      █   █    █    █████    ███    ███        ',
    '               █   █  █      █      █   █   ██        █   █   █  █   █       ',
    '               █████  █      █      █████    █       █     ███    ███        ',
    '               █   █  █      █      █   █    █      █     █   █  █   █       ',
    '               █████  █████  █████  █   █  █████    █      ███    ███        ',
    '',
]

border_len = 79
w_char = '\u2588'

# Read original file
with open(os.path.join(base, '————启动我的显卡仪表盘.bat'), encoding='utf-8') as f:
    orig_lines = f.readlines()

# Find banner section
banner_start_idx = None
banner_end_idx = None
for i, line in enumerate(orig_lines):
    if 'for /f %%a' in line:
        banner_start_idx = i
    if banner_start_idx is not None and i > banner_start_idx:
        if line.strip().startswith('rem ----') or (line.strip().startswith('set "') and 'PY=' in line):
            banner_end_idx = i
            break

# Build new banner
new_lines = []
new_lines.append('echo.\n')
new_lines.append("for /f %%a in ('echo prompt $E ^| cmd') do set \"ESC=%%a\"\n")
new_lines.append('set "W=' + w_char + '"\n')
new_lines.append('setlocal enabledelayedexpansion\n')

# Top border
top_border_var = '!W!' * border_len
new_lines.append('set "TOP_BORDER=' + top_border_var + '"\n')

# Art lines
for idx, art in enumerate(art_lines):
    # Replace each W char with !W! variable reference
    replaced = ''
    for ch in art:
        if ch == w_char:
            replaced += '!W!'
        else:
            replaced += ch
    var_name = 'ART' + str(idx + 1)
    new_lines.append('set "' + var_name + '=!W!' + replaced + '!W!"\n')

# Bottom border
bot_border_var = '!W!' * border_len
new_lines.append('set "BOT_BORDER=' + bot_border_var + '"\n')

# Echo lines
new_lines.append('echo(%ESC%[92m!TOP_BORDER!\n')
for idx in range(len(art_lines)):
    var_name = 'ART' + str(idx + 1)
    new_lines.append('echo(%ESC%[92m!' + var_name + '!\n')
new_lines.append('echo(%ESC%[92m!BOT_BORDER!\n')
new_lines.append('echo(%ESC%[0m\n')

# Build final file
final = orig_lines[:banner_start_idx] + new_lines + orig_lines[banner_end_idx:]

# Write back
with open(os.path.join(base, '————启动我的显卡仪表盘.bat'), 'w', encoding='utf-8') as f:
    f.writelines(final)

# Also fix stop bat
with open(os.path.join(base, '————停止我的显卡仪表盘.bat'), encoding='utf-8') as f:
    stop_lines = f.readlines()

stop_start = None
stop_end = None
for i, line in enumerate(stop_lines):
    if 'for /f %%a' in line:
        stop_start = i
    if stop_start is not None and i > stop_start:
        if line.strip().startswith('powershell') or (line.strip().startswith('echo.') and 'powershell' not in line):
            stop_end = i
            break

stop_final = stop_lines[:stop_start] + new_lines + stop_lines[stop_end:]
with open(os.path.join(base, '————停止我的显卡仪表盘.bat'), 'w', encoding='utf-8') as f:
    f.writelines(stop_final)

print('Done!')

# Verify
print('\n=== Start Bat ===')
with open(os.path.join(base, '————启动我的显卡仪表盘.bat'), encoding='utf-8') as f:
    lines = f.readlines()
for i in range(11, min(30, len(lines))):
    s = lines[i].rstrip('\n')
    wc = s.count(w_char)
    print('  Line %2d: %3d chars, W=%d' % (i+1, len(s), wc))
