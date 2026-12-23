@echo off
rem FiveNine panel launcher: downloads p.ps1 and runs it. Args: [c2_port] [web_port]
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=Join-Path $env:TEMP 'fn_panel_launch.ps1'; irm 'https://raw.githubusercontent.com/ezzwtwink-lang/fivenine-panel/main/p.ps1' -OutFile $s; & $s %*"
