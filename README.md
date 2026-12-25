# procko

**GoPro Live v0.2.0**

Live view and record button for GoPro Session cameras, in a browser on your Mac.

1. While online, install the two tools once: `brew install node ffmpeg`, and get the code: `git clone https://github.com/umilan/procko`
2. Turn on the camera's Wi-Fi, close Quik on the phone, and join the camera's Wi-Fi on the Mac.
3. In Terminal, go to this folder and run `node server.js`. The page opens at http://localhost:8082.

## On an iPhone

The Mac passes the video on, because Safari cannot receive the camera's stream itself.

1. Connect the Mac to your home router by Ethernet cable, and join the camera's Wi-Fi from the Mac.
2. Run `node server.js --phone` and leave the Mac near the camera.
3. With the iPhone on your home Wi-Fi, open one of the links that Terminal prints. The link holds a private key, so don't share it.

Without a cable, put both the Mac and the iPhone on the camera's Wi-Fi and use the `10.5.5.x` link. Some cameras may not let two devices reach each other.

## Notes

If macOS asks about the local network or incoming connections, allow it. Press Ctrl+C to quit.

Tested with a simulated camera only. goproh4 officially supports HERO4.

Built on goproh4 0.4.2 (MIT, unmodified library), when, mac-address, ws and the jsmpeg player.
`node_modules/request` is a small local stand-in for the deprecated request package.

`node_modules` is committed on purpose: the Mac is offline while it is on the camera's Wi-Fi, and `request` is the local stand-in, so do not run `npm install`.
