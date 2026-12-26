# fandom2zim

Download a Fandom wiki and package it as a ZIM file you can drop into a self-hosted [Kiwix](https://kiwix.org) instance.

## Why?

**Your internet goes down, but your homelab doesn't.** If your WAN drops while you're mid-troubleshooting or just reading lore, everything self-hosted keeps working — including your wiki library. No internet required.

**Fandom wikis disappear.** Communities move on, wikis get shut down or merged, content gets vandalized or deleted. A ZIM snapshot is a point-in-time backup of the entire wiki, regardless of what happens upstream. If you care about a game or show's lore, this is insurance.

## How it works

The usual approach to archiving a wiki — spidering links with wget or HTTrack — gets stuck in an infinite loop on Fandom sites. Special pages, user talk pages, category trees, and cross-wiki links expand forever.

fandom2zim avoids this entirely by using the **MediaWiki API** to enumerate every content page upfront, then downloading each one individually. No recursive link following means no infinite loops.

It also strips all of Fandom's ad cruft, tracking scripts, and navigation chrome, leaving clean article HTML with a dark theme.

## Platform compatibility

> **Linux is the recommended platform.** The script downloads content and builds ZIM files on Linux (including WSL) without issues.
>
> **Windows has limitations.** Downloading pages and images works fine, but **building ZIM files on Windows can produce corrupted output**, particularly for large wikis (2 GB+). This appears to be a limitation of the `libzim` Python bindings on Windows.
>
> **Recommended Windows workflow:** Download on Windows, then rebuild the ZIM on Linux/WSL:
> ```bash
> # Download on Windows (PowerShell)
> python fandom2zim.py https://halo.fandom.com --workers 32
>
> # Rebuild the ZIM on WSL, pointing at the Windows build directory
> python3 fandom2zim.py https://halo.fandom.com --rebuild --output-dir /mnt/c/Users/yourname/Downloads
> ```

## Requirements

- Python 3.9+
- libzim C library (or `zim-tools` as a fallback)

```bash
pip install -r requirements.txt
```

Or install manually:

```bash
pip install requests beautifulsoup4 libzim
```

If `libzim` is difficult to install (it needs the C library), you can install `zim-tools` from your package manager instead and use the `--use-zimwriterfs` flag.

On Windows, if you have multiple Python installations, use:

```powershell
python -m pip install requests beautifulsoup4 libzim
```

## Usage

```bash
# Full archive with default 4 threads
python3 fandom2zim.py https://deadspace.fandom.com

# More parallel workers (recommended for large wikis)
python3 fandom2zim.py https://deadspace.fandom.com -w 32

# Test with a small batch first
python3 fandom2zim.py https://deadspace.fandom.com --limit 50

# Text only (no images, much faster)
python3 fandom2zim.py https://deadspace.fandom.com --skip-images

# Resume an interrupted download
python3 fandom2zim.py https://deadspace.fandom.com --resume

# Rebuild ZIM from an existing build directory (no re-download)
python3 fandom2zim.py https://deadspace.fandom.com --rebuild

# Use zimwriterfs instead of libzim
python3 fandom2zim.py https://deadspace.fandom.com --use-zimwriterfs
```

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `-o`, `--output-dir` | `.` | Output directory |
| `-w`, `--workers` | `4` | Parallel download threads |
| `-d`, `--delay` | `0.25` | Delay between API requests (seconds) |
| `-n`, `--namespaces` | `0` | Comma-separated namespace IDs (0 = articles) |
| `-l`, `--limit` | `0` | Limit page count (0 = all, useful for testing) |
| `--skip-images` | off | Skip downloading images |
| `--resume` | off | Resume a previously interrupted download |
| `--rebuild` | off | Rebuild ZIM from existing build directory without re-downloading |
| `--keep-build` | off | Keep the intermediate build directory |
| `--use-zimwriterfs` | off | Use zimwriterfs CLI instead of libzim |

## Troubleshooting

**ZIM shows no icon or language in Kiwix**
Older versions didn't set ZIM metadata. Re-run with `--rebuild` to repackage with proper metadata (icon, language, title) without re-downloading.

**Pages appear unstyled (white background)**
Clear your browser cache or open Kiwix in an incognito/private window. Kiwix aggressively caches page content, so after updating a ZIM file you may still see old versions.

**Corrupted ZIM on Windows**
Build the ZIM on Linux or WSL instead. See [Platform compatibility](#platform-compatibility) above.

**`No module named requests` on Windows**
You may have multiple Python installations. Use `python -m pip install requests beautifulsoup4 libzim` to ensure packages are installed for the correct interpreter.

**A few images fail to download (400/404 errors)**
This is normal — some images on Fandom's CDN have broken URLs or have been removed. The script will log warnings for these but continue building the ZIM with all available images.

## Serving with Kiwix

Drop the `.zim` file into your Kiwix library directory and it should show up automatically. If you're running `kiwix-serve` directly:

```bash
kiwix-serve --port 8080 deadspace.zim
```

Or with Docker:

```bash
docker run -v /path/to/zims:/data -p 8080:8080 ghcr.io/kiwix/kiwix-serve /data/deadspace.zim
```

## License

MIT
