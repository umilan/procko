# procko

**GoPro Live v0.1.0**

Live view and record button for GoPro Session cameras, in a browser on your Mac.

1. While online, install the two tools once: `brew install node ffmpeg`, and get the code: `git clone https://github.com/umilan/procko`
2. Turn on the camera's Wi-Fi, close Quik on the phone, and join the camera's Wi-Fi on the Mac.
3. In Terminal, go to this folder and run `node server.js`. The page opens at http://localhost:8082.

If macOS asks about the local network or incoming connections, allow it. Press Ctrl+C to quit.

Tested with a simulated camera only. goproh4 officially supports HERO4.

Built on goproh4 0.4.2 (MIT, unmodified library), when, mac-address, ws and the jsmpeg player.
`node_modules/request` is a small local stand-in for the deprecated request package.

`node_modules` is committed on purpose: the Mac is offline while it is on the camera's Wi-Fi, and `request` is the local stand-in, so do not run `npm install`.
