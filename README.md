# Axon

Axon helps you search for and download media using either a terminal interface (TUI) or a browser-based web interface.

## TUI (Terminal Interface)

The TUI is a keyboard-driven way to search and download from the terminal.

### Screenshots

**Home page**

![Axon TUI home page](screenshot/Home_page.png)

**Download page**

![Axon TUI download page](screenshot/download_page.png)

### Start and download

Install the Python dependencies and launch Axon:

```bash
pip install -r requirements.txt
python3 main.py
```

Choose a category from the home page, enter a search, then select a result to download. Follow any prompts shown for the selected source or download options. Files are organized under `Downloads/` by category.

## Web Interface

The web interface lets you search, preview results, and download from a browser. Click an image thumbnail to open a larger preview; use the preview arrows to move between results. Anime has quality, audio, and episode options. Music and video settings are planned for a future version.

### Screenshots

**Web home page**

![Axon web home page](screenshot/Home_page(web).png)

**Web download page**

![Axon web download page](screenshot/Download_Page(web).png)

### Start the backend, frontend, and ngrok

From the project folder, run:

```bash
python3 server.py -a
```

This starts the FastAPI backend and the Vite frontend, then opens an ngrok tunnel to the frontend. Open **http://localhost:5173** in your browser to use Axon locally. `server.py` prints the ngrok public URL for remote access. Press `Ctrl+C` in the terminal to stop the services.

Set `NGROK_TOKEN` in your shell environment or in a local, untracked `.env` file in the project folder. The launcher passes it to ngrok as `NGROK_AUTHTOKEN`. If ngrok is missing, the launcher downloads the official Linux x86-64 or ARM64 agent into `~/.local/bin`. Run `python3 server.py -a` once; it starts all services and prints the public URL. If you start the tunnel separately with `-n`, use it only after the backend and frontend are already running.

You can also start services separately:

```bash
python3 server.py -b   # backend
python3 server.py -f   # frontend
python3 server.py -n   # ngrok; frontend should already be running
```

Search for an item, choose a result, and click **Download**. Use the Settings panel when options are available. Manga downloads can be saved as PDFs; PDF and Manga items are saved under their respective folders in `Downloads/`.

## Features

- Audio search and downloads from YouTube and YouTube Music
- YouTube video downloads
- Image search and downloads
- Anime search and episode downloads
- PDF, Instagram, movie, and manga tools
- Organized download folders and a web preview for image thumbnails

## Future Plans

- Add settings for music and video downloads in the web interface
- Fix and improve PDF and manga downloads
- Playlist and batch downloads
- Better search engine support
- Themes, customization, and download history
- Windows support and a plugin system

## Requirements

Python dependencies are listed in `requirements.txt`. The web interface also needs Node.js/npm; `server.py` checks for these and prepares project dependencies. ngrok must be installed and authenticated to create the public tunnel.
