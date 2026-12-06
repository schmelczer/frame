# Frame

A small e-ink photo frame for our home. It pulls photos from a self-hosted [Immich](https://immich.app/) library and shows them on the [PhotoPainter](https://www.waveshare.com/wiki/PhotoPainter) (a Waveshare 7.3" 6-colour panel driven by a Raspberry Pi Zero 2W) for everyone to enjoy.

<p align="center"><img src="photos/frame.jpg" alt="The frame showing a dithered landscape photo with a small overlay reading '2 years ago' and 'Palmeiras'" width="420"></p>
<p align="center"><sub><em>The bottom corners show the photo's capture age and EXIF location.</em></sub></p>

## Why

Most digital frames either make you hand-pick and preprocess photos onto an SD card, or they insist on talking to a cloud service like Google Photos. Realistically, that SD card gets refreshed once a year at best. As for cloud providers, I'd rather not hand them my most cherished memories or risk having those held hostage.

Coming home to a photo from earlier that day, or one from five years ago, hits differently when it's hanging on the wall instead of buried in your phone.

This was a fun afternoon project with Claude Code, followed by a bit of experimenting with different dithering and post-processing options, and then fine-tuning the photo-picking algorithm. Besides powering my frame, I'm sharing this repo as a reference and as self-hosting inspiration: combining these services made it possible to hack together something that would otherwise have been far harder to build.

## How it works

`src/display.py` runs every 15 minutes, triggered by cron. Each run:

1. Exits if the time is between midnight and 7 am.
2. Picks a photo from Immich using the selected people or album. See [Photo selection](#photo-selection).
3. Crops around any detected faces, boosts contrast and saturation (both of which e-ink lacks), dithers the image down to the 6-colour palette, and pushes it to the panel. Photos picked from the memories pool get a caption such as “On this day 2 years ago”. Nearby anniversaries say “Around this day 2 years ago”. Other photos show their local capture date, such as “May 4, 2024”. The caption and EXIF location appear at the bottom in white text with a black stroke.

### Photo selection

In both people and album mode, the frame tries photos outside its seven-day display history first. When both date groups have eligible photos, it picks one taken today or yesterday 30% of the time and one from the remaining photos 70% of the time. It uses the local capture date. If only one group has an eligible photo, it picks from that group.

Set `IMMICH_PEOPLE` in `src/.env` for regular refreshes, or pass `--people "Alice,Bob"` for one run. Within the chosen date group, the frame uses these odds when all three people groups have photos.

| Chance | Photo group | Example with Alice and Bob selected |
| --- | --- | --- |
| 20% | “On this day” memory | Alice, Bob, or both on this date in a past year |
| 60% | All selected people together | Both Alice and Bob appear |
| 20% | Some of the selected people | Exactly one of Alice and Bob appears |

Other people can appear in any group. The picker sets aside the memories first. If it finds no exact anniversary, it looks up to three days on either side of today’s month and day in past years.

If there are no memories and both other groups have photos, the split becomes 75% with everyone together and 25% with some of the selected people. If just one of those groups has photos, it gets the whole random-photo share. For example, selecting Alice alone gives 20% memories and 80% other photos of Alice when both are available.

Passing `--album` takes precedence over the people settings. The frame draws from that album and gives extra weight to memories, favourites, and photos captured in the last 30 days. In both modes, it favours the frame’s orientation and skips photos if the crop would cut off an assigned person’s head.

## Image pipeline

The two choices that matter most are `face_aware_crop` and Atkinson dithering.

### Cropping

The frame can only hang in one orientation at a time, but I didn't want to limit it to showing only portrait or only landscape photos. So `face_aware_crop` resizes and crops each photo to fill the frame, biasing the crop towards the faces returned by Immich. A landscape shot with some room around the subject usually crops cleanly to portrait this way.

For a people search, the picker checks Immich’s current face assignments and moves photos between groups when assignments have changed. Before accepting the photo, `heads_fit_in_crop` checks that the boxes map to the upright preview and that the crop keeps every assigned person's head in frame. Each box extends upward to cover the head and includes a small safety margin. Albums can also show photos without assigned faces.

The examples below, from [crop_compare.ipynb](./notebooks/crop_compare.ipynb), show how the head bounding boxes affect the final crop and which candidates would be accepted or rejected.

<p align="center">
  <img src="photos/crop_compare_portrait.png" alt="Crop comparison showing original photos with face boxes, naive centre crops, and face-aware crops for a portrait frame target, with one candidate rejected for cutting into a head" width="760">
</p>


### Dithering

The panel can only show six colours: black, white, red, yellow, blue, and green. There's no intensity control like on an LCD; every pixel is exactly one of those six. To get anything legible we have to dither, and the many available algorithms have wildly different running times. [dither_compare.ipynb](./notebooks/dither_compare.ipynb) compares a few of them.

<p align="center">
  <img src="photos/dither_compare_hiker_in_mountains.png" alt="Palette-preserving dither comparison showing several 6-colour algorithms on a mountain hiker photo" width="760">
</p>

Ultimately, I chose Atkinson dithering, which seems to preserve the most contrast without introducing too many artifacts. Pure Python was unusably slow on the Pi Zero, so the inner loop runs through Numba with perceptually weighted (0.299/0.587/0.114) nearest-colour matching, making it roughly 100x faster once the compilation cache is warm.

## Setup

To run the project, copy [src/.env.example](./src/.env.example) to `src/.env` and fill it in:

| Variable         | Purpose                                                        |
| ---------------- | -------------------------------------------------------------- |
| `IMMICH_URL`     | Base URL of your Immich server                                 |
| `IMMICH_API_KEY` | Immich API key with face read access (`face.read`) in addition to photo library access |
| `IMMICH_PEOPLE`  | Default people for `--people` (must match Immich person names) |
| `SYNC_TARGET`    | rsync target for `./sync.sh`, e.g. `pi@192.168.0.81:~/frame/`  |

`.env` is gitignored.

Follow the [setup guide](./setup.md) for the remaining steps.

## Usage

The script accepts the following options:

```sh
python3 src/display.py  # uses IMMICH_PEOPLE from the .env file
python3 src/display.py --album "Holiday 2025"
python3 src/display.py --people "Alice,Bob"
python3 src/display.py -o 90  # portrait orientation
python3 src/display.py --saturation 1.5 --contrast 1.1 --gamma 0.85  # change preprocessing settings
```

`display.py` only runs on the Pi itself (it needs SPI). For off-device experiments, see the Jupyter notebooks.

## Learnings

The Pi Zero 2W is overkill for this. It chews through the battery if you try to run without cables, and most of the time it just sits idle waiting for the next cron tick. This could have been mitigated by wiring an RTC timer to an interrupt pin and deep-sleeping in between refreshes, but the Waveshare board didn't come with that soldered on, and I couldn't be bothered to hack it in. If I were doing this again as a battery-powered build, I'd probably reach for an ESP32 with deep sleep: the 15-minute idle window leaves plenty of time for image processing and dithering, so performance wouldn't be a bottleneck.

A few small reliability quirks are worth knowing about. The Pi Zero 2W's Wi-Fi drops out when power saving kicks in, so a separate cron job runs `wifi-check.sh` every 5 minutes to reconnect. Swap is masked and journald is set to volatile, because SD card writes are the only thing likely to slowly kill this build. The render holds a `flock` so that a slow refresh never overlaps the next 15-minute tick.

I'd also like to try an [Inky Impression](https://shop.pimoroni.com/products/inky-impression?variant=55186435244411) with a custom-made frame, both for the larger display and perhaps for integrated lights, as the e-ink looks a bit muddled in evening lighting. I think a separate light source would be by far the greatest improvement.
