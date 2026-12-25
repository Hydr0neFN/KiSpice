"""gif.py FRAMES OUT.gif FPS [COLORS]: put PNG frames together to a GIF with ffmpeg (needs the package imageio-ffmpeg).

The banner of the README, from this folder:

    node render.mjs 840 20 /tmp/banner-frames
    python gif.py /tmp/banner-frames ../../docs/images/kispice.gif 20 128
"""
import os
import subprocess
import sys

import imageio_ffmpeg

frames, out, fps = sys.argv[1:4]
colors = sys.argv[4] if len(sys.argv) > 4 else "200"
graph = (f"[0:v]split[a][b];[a]palettegen=max_colors={colors}:stats_mode=full[p];"
         "[b][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle")
subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-framerate", fps, "-i", frames + "/%03d.png",
                "-filter_complex", graph, "-loop", "0", out], check=True)
print(out, round(os.path.getsize(out) / 1e6, 2), "MB")
