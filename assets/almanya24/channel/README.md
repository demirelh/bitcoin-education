# ALMANYA24 channel artwork

Profile picture (`logo.png`, 800×800), banner (`banner.png`, 2560×1440, text inside
YouTube's 1546×423 all-device area) and player watermark (`watermark.png`, 150×150) of
the YouTube channel. Colours and font follow the video intro (`#004a84`, Roboto
Condensed Bold, red accent `#e30a17`).

Re-render after editing the HTML:

```bash
chromium --headless=new --disable-gpu --hide-scrollbars --allow-file-access-from-files \
  --force-device-scale-factor=1 --window-size=2560,1440 \
  --screenshot=banner.png "file://$PWD/banner.html"
```

(`logo.html` at 800,800 and `watermark.html` at 150,150 likewise.)
