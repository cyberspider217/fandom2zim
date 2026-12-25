# fandom2zim

Download a Fandom wiki and package it as a ZIM file you can drop into a self-hosted [Kiwix](https://kiwix.org) instance.

## Why?

**Your internet goes down, but your homelab doesn't.** If your WAN drops while you're mid-troubleshooting or just reading lore, everything self-hosted keeps working — including your wiki library. No internet required.

**Fandom wikis disappear.** Communities move on, wikis get shut down or merged, content gets vandalized or deleted. A ZIM snapshot is a point-in-time backup of the entire wiki, regardless of what happens upstream. If you care about a game or show's lore, this is insurance.

## How it works

The usual approach to archiving a wiki — spidering links with wget or HTTrack — gets stuck in an infinite loop on Fandom sites. Special pages, user talk pages, category trees, and cross-wiki links expand forever.

fandom2zim avoids this entirely by using the **MediaWiki API** to enumerate every content page upfront, then downloading each one individually. No recursive link following means no infinite loops.

It also strips all of Fandom's ad cruft, tracking scripts, and navigation chrome, leaving clean article HTML with a dark theme.

## Requirements

```bash
pip install requests beautifulsoup4 libzim
```

If `libzim` is difficult to install (it needs the C library), you can install `zim-tools` from your package manager instead and use the `--use-zimwriterfs` flag.

## Usage

```bash
# Full archive with default 4 threads
python3 fandom2zim.py https://deadspace.fandom.com

# More parallel workers
python3 fandom2zim.py https://deadspace.fandom.com -w 8

# Test with a small batch first
python3 fandom2zim.py https://deadspace.fandom.com --limit 50

# Text only (no images, much faster)
python3 fandom2zim.py https://deadspace.fandom.com --skip-images

# Resume an interrupted download
python3 fandom2zim.py https://deadspace.fandom.com --resume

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
| `--keep-build` | off | Keep the intermediate build directory |
| `--use-zimwriterfs` | off | Use zimwriterfs CLI instead of libzim |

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
