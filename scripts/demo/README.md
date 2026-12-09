# Demo video

`record.mjs` drives Swagger UI in a browser with Playwright and records about a minute of video:
a title card, logging in, an exact query (`/library/series-gaps`), a plain-English question
(`/ask`) with captions explaining what happens, and an end card. The cursor you see is drawn on
the page and follows Playwright's mouse events, so it shows up even in a headless browser.

## Run it

Start the stack with the sample library (see the main README's quick start), then:

```bash
npm install --no-save playwright
npx playwright install chromium
DEMO_PASSWORD='the owner password' node scripts/demo/record.mjs
```

The result is `demo/l-space-demo.webm`, which plays in browsers and on GitHub as it is. Convert it
only if it is going somewhere that wants MP4 (LinkedIn, PowerPoint, some job sites, iPhones):

```bash
ffmpeg -i demo/l-space-demo.webm -c:v libx264 -preset veryfast -crf 20 -pix_fmt yuv420p demo/l-space-demo.mp4
```

`HEADED=1` opens a visible browser window so you can watch the run. `SKIP_ASK=1` leaves out the
question when no model is running. `PACE=1.5` slows everything down by half; `PACE=0.7` speeds it
up. `DEMO_QUESTION`, `DEMO_USER`, `L_SPACE_URL` and `OUT_DIR` change the obvious things.

The first `/ask` on a CPU-only model can be slow; the script waits up to three minutes for the
answer, and that wait ends up in the video. Ask the same question once beforehand so the model's
part is cached and the recording stays short.

## Editing the story

Each step is a line or two near the bottom of the script: `card(title, subtitle)`,
`caption(text)`, `click(locator)`, `type(locator, text)` and `tryRoute(method, path)`.
Reorder, add or remove them and run again.
