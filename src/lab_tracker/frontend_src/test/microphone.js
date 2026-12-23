import { onTestFinished, vi } from "vitest";

class FakeMediaRecorder {
  static isTypeSupported() {
    return true;
  }

  constructor(_stream, options = {}) {
    this.listeners = {};
    this.mimeType = options.mimeType || "audio/webm";
    this.state = "inactive";
  }

  addEventListener(name, callback) {
    this.listeners[name] = callback;
  }

  start() {
    this.state = "recording";
  }

  stop() {
    this.state = "inactive";
    for (const bytes of [[0, 1, 255], [42, 128], []]) {
      const data = new Blob([new Uint8Array(bytes)], { type: this.mimeType });
      this.listeners.dataavailable?.({ data });
    }
    this.listeners.stop?.();
  }
}

// Deliver multiple audio chunks, including the final empty one sent by
// some browsers. Each test gets a fresh stream and restores browser support.
function installMicrophone({ granted = true } = {}) {
  const track = { stop: vi.fn() };
  const getUserMedia = granted
    ? vi.fn().mockResolvedValue({ getTracks: () => [track] })
    : vi.fn().mockRejectedValue(new Error("NotAllowedError"));
  const previous = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia },
  });
  onTestFinished(() => {
    if (previous) Object.defineProperty(navigator, "mediaDevices", previous);
    else delete navigator.mediaDevices;
  });
  vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
  return { getUserMedia, track };
}

export { installMicrophone };
