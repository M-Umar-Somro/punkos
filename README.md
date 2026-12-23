# PunkOS

PunkOS is a Windows desktop AI agent built as a final-year project at COMSATS University Islamabad. Give it a task in plain language and it can plan the steps, interact with supported desktop apps or web pages, and show its progress in a PyQt6 dashboard.

## What it can do

- Operate Windows apps such as Calculator, Notepad, Visual Studio Code, and Excel through the Windows accessibility tree and desktop controls.
- Automate supported web workflows with Playwright.
- Index and search documents in folders you authorize.
- Use app-specific plugins, record task history, and request confirmation for high-risk actions.

Desktop automation depends on what each app exposes through accessibility. Keep the Windows session unlocked while PunkOS runs and review confirmation prompts before approving changes.

## Run on Windows

Use Windows 10 or 11, Python 3.11 or 3.12, and PowerShell. Run the commands below from the repository folder.

```powershell
py -3.12 -m venv .venv
Copy-Item config.example.json config.json
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

Copy the configuration template only on first setup. The `safety.authorized_directories` list starts empty. Add the full paths of folders you want PunkOS to access for file tasks.

Generated Python scripts run only through the Docker sandbox. Docker must be
installed, running, and available on `PATH`; if it is unavailable, script
execution fails closed rather than falling back to a host process. When
upgrading an existing `config.json`, change `sandbox.backend` from
`"subprocess"` to `"docker"` and ensure Docker is available, or set
`sandbox.enabled` to `false` to disable generated-script execution. The sandbox
mounts only the selected authorized working directory and treats AST checks as
screening, not isolation.

### Use Gemini

```powershell
$env:GEMINI_API_KEY = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'Paste your Gemini API key' -AsSecureString)
).Password

.\.venv\Scripts\python.exe check_provider.py --provider gemini --live --save
if ($LASTEXITCODE -eq 0) {
    .\.venv\Scripts\python.exe main.py
}
```

The key is set for the current PowerShell process and its child processes. If your account uses a different model, pass its ID to the provider check with `--model`.

### Use Ollama

Install and start [Ollama](https://ollama.com/download). Set `llm_provider` to `"ollama"` in your local `config.json`. Pull the configured model and launch PunkOS from the repository folder.

```powershell
ollama pull qwen2.5:3b
.\.venv\Scripts\python.exe main.py
```

Try `Open Calculator and calculate 27 times 4` in the dashboard to check a desktop workflow.

## Project layout

| Path | Purpose |
| --- | --- |
| `main.py`, `run_cli.py` | Dashboard and command-line entry points |
| `core/` | Planning, model providers, desktop and web control, file search, and safety checks |
| `ui/` | Dashboard, settings, live execution, and history views |
| `data/prompts/`, `data/skills/`, `data/plugins/` | Bundled prompts, workflow guidance, and plugin manifests |
| `config.example.json` | Shareable setup template |

PunkOS stores task history, memory, audit records, and the file index in local databases. Keep your API keys and `config.json` local. When using a cloud provider, PunkOS can send task context and screen observations to the configured provider.
