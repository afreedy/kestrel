# Kestrel MCP developer alpha

The first release is the local stdio server for Apple Silicon. Clients bring their own model. The desktop app, provider sign-in, voice and DMG can ship separately.

## Checks before publishing

- [x] Launch the packaged command from outside the checkout with an MCP SDK client. Discover the tool, observe the phone, receive an image and close.
- [x] Check USB and unplugged Wi-Fi on one real phone with the same engine build. Run the preview and mid-batch cancellation checks in `scripts/check_mcp_device.py` on both.
- [x] Check queued and preflight cancellation, approval and denial with a fake executor, and decoder overload in the offline suite.
- [ ] Have a person exercise the real Mac dialog on a harmless strict navigation tap. Verify approve once, deny, timeout, screen change and cancellation. Confirm the old decision cannot be reused. Never run this test on a purchase, deletion or message.
- [ ] Test the target MCP clients directly. Check tool discovery, screenshots, permission prompts, cancellation, reconnect and process shutdown.
- [ ] Install the clean source archive on a second Apple Silicon Mac with no development checkout. Pair a new device, run doctor and repeat the quick start on another display size.
- [ ] Exercise lock, unplug, network loss and interruption during a batch. Require a new observation after uncertain input. Verify the device lock is released and input never repeats.
- [ ] Run CI on the release commit, review package contents and dependency notices, and publish a clean source snapshot with checksums, installation instructions and limitations. Keep the development repository history private.

## Interpreting measurements

Report process start to first observation separately from device open time. Require evidence for each step and keep actual gesture counts. Record failed runs. A stable replay of an existing image is not a new capture. Compare speeds only after equivalent runs on the same tasks with startup and model latency accounted for separately.
