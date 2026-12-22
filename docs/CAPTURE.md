# Capture modes

Kestrel can see the iPhone screen in two ways. The first call picks the mode. To change it, pass the other `capture` value on a later call, usually `{"op":"observe","capture":"still"}`. Kestrel switches the open session in place and reports `capture_switched`. If the transport cannot switch live, Kestrel closes and reopens the session for that observe.

| | Mirror video (default) | Still |
| --- | --- | --- |
| How to select | Leave `capture` unset, or `"capture":"video"` | `"capture":"still"` |
| `startup.engine` | `mirror` | `still` |
| iOS service | CoreDevice display service media stream (`com.apple.coredevice.displayservice`, iOS 27 or later) | Developer screenshot service (DVT `Screenshot`) |
| Frames per step | Continuous, roughly 200 per step | A few per step |
| Speed | Fast. Best for navigation, typing, scrolling, feeds and games | Slower. Each observation waits for a fresh screenshot |
| Camera and microphone | **Unavailable to Camera, Voice Memos and similar apps while the session is open** | Available |
| Phone or FaceTime calls | iOS ends the session | Works |

## Which mode to use

Use **Mirror video** (the default) for almost everything: opening apps, searching, typing, scrolling, reading feeds, filling forms and timed games.

Use **Still** when the task needs the camera or microphone, or a call:

- Taking a photo or video in Camera, or opening a camera screen in another app (Instagram, Snapchat, TikTok, WhatsApp, scanners).
- Recording audio in Voice Memos, sending voice notes, or anything that listens (Shazam, dictation inside an app).
- Checking media playback. Switch to still, then use `sample`.
- Any task during a phone or FaceTime call.

If one task needs both, start in Mirror for navigation and typing, then switch the same session to still for the camera or microphone part. Still cannot type or drag, so switch back with `"capture":"video"` before more typing. A closed session reopens in Mirror by default.

```json
{"op":"observe","capture":"still"}
{"op":"batch","steps":[{"op":"launch","app":"Camera"},{"op":"wait_for","expect":"PHOTO","wait_ms":3000}]}
```

A live viewfinder changes between frames, so a coordinate tap guarded by an older frame can return `guard_changed` with no input sent. Take the shutter tap from the newest frame, or press a volume button, which works as the shutter and needs no screen position.

## Why Mirror blocks the camera

Mirror uses the same iOS 27 remote display session as Xcode's Device Hub **View Screen**. While that session is open, iOS treats the phone as observed remotely, shows the screen-sharing indicator, and withholds the camera and microphone from lower-priority apps. Apple documents this under [Handle camera and microphone access conflicts on physical devices](https://developer.apple.com/documentation/xcode/interacting-with-your-app-in-device-hub#Handle-camera-and-microphone-access-conflicts-on-physical-devices):

- Camera, Voice Memos and similar apps get no sensor access and "may record silence and empty video". In practice the viewfinder is black and saved photos come out as solid green or black frames.
- If such an app already holds the camera or microphone, the stream refuses to start. CoreDevice returns code 9022 and Kestrel reports `media_in_use`.
- Higher-priority apps such as Phone and FaceTime end the session.

The sensors return once Kestrel closes the session. This is platform behaviour, not a Kestrel defect, so the fix is choosing the right mode.

## Symptoms

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| Camera viewfinder is black, or photos save as solid green | Camera opened during a Mirror session | Close the session, delete the empty photos with the owner's approval, retry with `capture:"still"` |
| Voice memo or voice note is silent | Recording during a Mirror session | Same as above |
| Session fails to start with `media_in_use` | Camera, Voice Memos or another sensor app is in the foreground | Ask the owner to leave that app, or start in still mode if the task needs it |
| Session ends when a call arrives | Phone or FaceTime took priority | Wait for the call to end. Use still mode for tasks during calls |
| Shutter tap returns `guard_changed` | Viewfinder moved since the guarded frame | Retry from the newest frame. Do not replay a tap that executed |

## Handling similar issues

When a phone feature works normally until Kestrel connects and recovers after it disconnects, suspect the capture service before the app or Kestrel's input code.

1. **Reproduce in both modes.** Run the same harmless steps with the default and with `capture:"still"`. Note `startup.engine` on the first result. If only one mode shows the problem, the capture service is the cause.
2. **Trace the service.** Mirror goes through `Mirror` in `src/kestrel/wireless.py` to `VncStreamServer` and `DisplayService` in pymobiledevice3. Still goes through `src/kestrel/still.py` and DVT `Screenshot`. Check the pinned pymobiledevice3 source for comments about the service you hit.
3. **Check Apple's Device Hub and CoreDevice documentation.** Mirror shares Xcode's remote display session, so Device Hub restrictions usually apply to Kestrel too. Apple's documentation pages need JavaScript. Their JSON form is at `https://developer.apple.com/tutorials/data/documentation/<path>.json`.
4. **Verify on the phone.** Confirm the workaround with a harmless action and say which result came from a physical device. Do not keep test photos or recordings without the owner's approval, and keep screenshots out of commits.
5. **Record it here.** Add the symptom, cause and mode choice to the tables above so agents can choose correctly next time.
