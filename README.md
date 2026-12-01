# Pinterest Wallpaper

Turns your Pinterest home feed into your Windows desktop wallpaper: a Pinterest-style
collage of the pins on your home page, refreshed automatically every day.

- **Your real home feed:** the personalized one you see when logged in, not a board or a search.
- **Skips ads:** promoted and sponsored pins are left out.
- **Keeps desktop icons readable:** it reads where your icons are and flows the pins around
  them, so every icon sits on plain dark background.
- **Fits your screen exactly:** it is sized to your display's real resolution, with staggered
  columns and rounded corners.
- **Easy to undo:** your original wallpaper is saved and can be restored anytime.

## Requirements

- Windows 10 or 11
- Python 3.9 or newer (tested with 3.13)
- Google Chrome or Microsoft Edge (used in the background to read your feed)
- A Pinterest account

## Install

```powershell
git clone https://github.com/nickkelly3/pinterest-wallpaper.git
cd pinterest-wallpaper
py pinterest_wallpaper.py install
```

The installer does the following:

1. Creates a private Python environment in `%USERPROFILE%\PinterestWallpaper` and installs
   [Playwright](https://playwright.dev/python/) and [Pillow](https://python-pillow.org/) into it.
2. Opens a normal Chrome window on Pinterest's login page. Log in any way you like (email,
   Google, Apple), and once you see your home feed, **close the window**.
3. Builds the first collage and sets it as your wallpaper.
4. Registers a Windows scheduled task that refreshes it every day at 8:00 AM, and shortly after
   you sign in if it hasn't run yet that day. Use `--time 21:30` to pick another time.

You can delete the cloned folder afterwards, because everything runs from `%USERPROFILE%\PinterestWallpaper`.

## Everyday use

The install folder has shortcuts you can double-click:

| Shortcut | What it does |
| --- | --- |
| `Update wallpaper now.cmd` | Makes a fresh collage right away |
| `Log in to Pinterest.cmd` | Logs in again if Pinterest ever signs you out |
| `Restore original wallpaper.cmd` | Brings back the wallpaper you had before (until the next daily update) |
| `Uninstall.cmd` | Removes the daily task and restores your original wallpaper |

If your login expires, the daily update shows a pop-up that offers to open the login window.

The same commands work from a terminal:

```powershell
py pinterest_wallpaper.py run [--columns 8] [--pins 80] [--cover-icons] [--no-set]
py pinterest_wallpaper.py login | restore | uninstall
```

## How it works

1. A headless Chrome (or Edge) uses a **separate browser profile** that holds only your
   Pinterest login. It loads pinterest.com, scrolls the home feed and collects the image URLs
   of about 60 pins, skipping any card labelled *Promoted* or *Sponsored*.
2. It downloads the images from Pinterest's image CDN (`i.pinimg.com`) and lays them out with
   masonry placement, like Pinterest's own grid. Each pin goes into the shortest column.
3. It asks Explorer where the desktop icons are and keeps pins out of those spots.
4. It saves the collage and sets it as the wallpaper through the Windows API (`SystemParametersInfo`).

The app sends nothing anywhere except normal requests to Pinterest. Your login stays in the
local browser profile, and your normal Chrome profile is never touched.

## Files

Everything lives in `%USERPROFILE%\PinterestWallpaper`:

| Path | Contents |
| --- | --- |
| `browser-profile\` | The separate browser profile with your Pinterest login. Keep it private. |
| `wallpapers\` | The last 7 collages |
| `pins\` | The images used for the latest collage |
| `original-wallpaper.*` | A copy of your wallpaper from before the first run |
| `log.txt` | What happened on each run |

## Notes and limitations

- **Website changes:** Pinterest changes its site from time to time. If pins stop being
  found, `log.txt` will say so, and the page selectors in `pinterest_wallpaper.py` probably
  need an update.
- **Multiple monitors:** the collage is sized to the primary monitor, and icons on other
  monitors aren't avoided.
- **Why not AppData:** the app installs to your user folder rather than `AppData`. Some
  packaged (MSIX) apps that launch Python get their `AppData` writes redirected into a private
  sandbox, which the scheduled task would never see.
- **Pinterest's terms:** this reads your own feed for personal use, about once a day. Automated
  access isn't officially supported by Pinterest, so use it at your own discretion.

## License

[MIT](LICENSE)
