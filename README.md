# D2L-Downloader
Sync files, module structure, and grades (CSV, Markdown, JSON, and PNG dashboard) from active D2L courses.

### Setup
```bash
pip install playwright matplotlib
playwright install chromium
```
Set `D2L_HOME_URL = ""` at the top of `main.py` if needed.

### Usage
- Run `python main.py` (or pass `--mode both|grades|docs`, `--force`, `--headless`, `--no-prompt`)
- Log in to the browser window if prompted
- Press `ENTER` in the terminal
