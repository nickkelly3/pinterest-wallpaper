# Pinterest Wallpaper

Turns your Pinterest home feed into your Windows desktop wallpaper: a Pinterest-style
collage of the pins on your home page, refreshed automatically every day.

- **Your real home feed:** the personalized one you see when logged in, not a board or a search.
- **Skips ads:** promoted and sponsored pins are left out.
- **Fewer text posts:** it uses Windows' built-in OCR to spot screenshots of tweets, Tumblr
  posts, essays and long quotes, and leaves them out. You can choose how strict this is.
- **Keeps desktop icons readable:** it reads where your icons are and flows the pins around
  them, so every icon sits on plain dark background.
- **Tray-icon control panel:** click the icon for a fresh collage; right-click it for settings.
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
   [Playwright](https://playwright.dev/python/), [Pillow](https://python-pillow.org/),
   [pystray](https://github.com/moses-palmer/pystray) and the
   [Windows OCR bindings](https://github.com/pywinrt/pywinrt) into it.
2. Opens a normal Chrome window on Pinterest's login page. Log in any way you like (email,
   Google, Apple), and once you see your home feed, **close the window**.
3. Builds the first collage and sets it as your wallpaper.
4. Registers a Windows scheduled task that refreshes it every day at 8:00 AM, and shortly after
   you sign in if it hasn't run yet that day. Use `--time 21:30` to pick another time.
5. Starts the tray icon, and sets it to start whenever you sign in.

You can delete the cloned folder afterwards, because everything runs from `%USERPROFILE%\PinterestWallpaper`.

## The tray icon

The icon is a small grid of colored tiles in the notification area. On Windows 11 new icons
start hidden under the **^** arrow; drag it onto the taskbar to keep it visible.

- **Click it** to fetch your feed again and make a fresh collage.
- **Right-click it** for the menu:

| Menu item | What it does |
| --- | --- |
| Refresh now | Same as clicking the icon |
| Text posts › Show all | No filtering |
| Text posts › Hide long text posts | *(default)* Leaves out screenshots of tweets, Tumblr posts, essays and long quotes |
| Text posts › Hide anything with text | Also leaves out memes, captioned photos and short quotes |
| Keep desktop icons clear | Flows pins around your desktop icons *(on by default)* |
| Pause daily updates | Keeps the current wallpaper until you refresh or unpause |
| Open wallpapers folder | The last 7 collages |
| Log in to Pinterest | Logs in again if Pinterest ever signs you out |
| Restore original wallpaper | Brings back your old wallpaper (until the next update) |
| Quit tray icon | Hides the icon until you next sign in. Daily updates keep running. |

Changing a setting rebuilds the wallpaper in a few seconds from the pins already downloaded.
If your login expires, the daily update shows a pop-up that offers to open the login window.

## Shortcuts and commands

The install folder also has shortcuts you can double-click: `Update wallpaper now.cmd`,
`Show tray icon.cmd`, `Log in to Pinterest.cmd`, `Restore original wallpaper.cmd` and
`Uninstall.cmd`. The uninstaller removes the daily task and the tray icon and restores your
original wallpaper.

The same commands work from a terminal:

```powershell
py pinterest_wallpaper.py run [--text all|fewer|none] [--columns 8] [--pins 80] [--cover-icons] [--reuse] [--no-set]
py pinterest_wallpaper.py tray | login | restore | uninstall
```

## How it works

1. A headless Chrome (or Edge) uses a **separate browser profile** that holds only your
   Pinterest login. It loads pinterest.com, scrolls the home feed and collects the image URLs
   of about 60 pins, one image per pin (the first slide of a carousel). Ads are left out:
   ordinary pins link to their own Pinterest page, while ads link straight to the advertiser's
   site (or are labelled *Promoted*/*Sponsored*). If a run finds no ads at all, `log.txt`
   warns that Pinterest may have changed its page.
2. It downloads the images from Pinterest's image CDN (`i.pinimg.com`).
3. Windows' built-in OCR (`Windows.Media.Ocr`) counts the words in each image and how much of
   the image they cover. Text posts have 20+ words covering at least 5% of the image. Comics and
   art with small speech bubbles have lots of words but tiny coverage, so they stay.
4. It lays the pins out with masonry placement, like Pinterest's own grid: each pin goes into
   the shortest column. It asks Explorer where the desktop icons are and keeps pins out of those spots.
5. It saves the collage and sets it as the wallpaper through the Windows API (`SystemParametersInfo`).

The app sends nothing anywhere except normal requests to Pinterest. Text recognition runs
entirely on your PC. Your login stays in the local browser profile, and your normal Chrome
profile is never touched.

## Files

Everything lives in `%USERPROFILE%\PinterestWallpaper`:

| Path | Contents |
| --- | --- |
| `browser-profile\` | The separate browser profile with your Pinterest login. Keep it private. |
| `wallpapers\` | The last 7 collages |
| `pins\` | The latest pins, plus `manifest.json` with each pin's word count |
| `config.json` | Your settings from the tray menu |
| `original-wallpaper.*` | A copy of your wallpaper from before the first run |
| `log.txt` | What happened on each run |

## Notes and limitations

- **Website changes:** Pinterest changes its site from time to time. If pins stop being
  found, `log.txt` will say so, and the page selectors in `pinterest_wallpaper.py` probably
  need an update.
- **Multiple monitors:** the collage is sized to the primary monitor, and icons on other
  monitors aren't avoided.
- **Text filter language:** it uses an OCR language installed in Windows (English is there by
  default). Without one, nothing gets filtered.
- **Why not AppData:** the app installs to your user folder rather than `AppData`. Some
  packaged (MSIX) apps that launch Python get their `AppData` writes redirected into a private
  sandbox, which the scheduled task would never see.
- **Pinterest's terms:** this reads your own feed for personal use, about once a day. Automated
  access isn't officially supported by Pinterest, so use it at your own discretion.

## License

[MIT](LICENSE)
