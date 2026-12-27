import { afterEach, describe, expect, it, vi } from "vitest";
import { registerServiceWorker } from "./serviceWorker";

describe("registerServiceWorker", () => {
  const originalReadyState = Object.getOwnPropertyDescriptor(document, "readyState");
  const originalSecureContext = Object.getOwnPropertyDescriptor(window, "isSecureContext");
  const originalServiceWorker = Object.getOwnPropertyDescriptor(navigator, "serviceWorker");

  function setReadyState(state: DocumentReadyState) {
    Object.defineProperty(document, "readyState", { configurable: true, value: state });
  }

  function setSecureContext(value: boolean) {
    Object.defineProperty(window, "isSecureContext", { configurable: true, value });
  }

  function setServiceWorker(register: ReturnType<typeof vi.fn>) {
    Object.defineProperty(navigator, "serviceWorker", {
      configurable: true,
      value: { register },
    });
  }

  afterEach(() => {
    if (originalReadyState) Object.defineProperty(document, "readyState", originalReadyState);
    if (originalSecureContext) Object.defineProperty(window, "isSecureContext", originalSecureContext);
    if (originalServiceWorker) {
      Object.defineProperty(navigator, "serviceWorker", originalServiceWorker);
    } else {
      delete (navigator as Partial<Navigator>).serviceWorker;
    }
    vi.restoreAllMocks();
  });

  it("registers immediately when document.readyState is already complete", () => {
    const register = vi.fn().mockResolvedValue({});
    setReadyState("complete");
    setSecureContext(true);
    setServiceWorker(register);

    registerServiceWorker("/golf/", "production");

    expect(register).toHaveBeenCalledTimes(1);
    expect(register).toHaveBeenCalledWith("/golf/sw.js", { scope: "/golf/" });
  });

  it("defers registration until the load event once when document is not yet complete", () => {
    const register = vi.fn().mockResolvedValue({});
    setReadyState("interactive");
    setSecureContext(true);
    setServiceWorker(register);

    registerServiceWorker("/golf/", "production");

    expect(register).not.toHaveBeenCalled();
    window.dispatchEvent(new Event("load"));
    window.dispatchEvent(new Event("load"));
    expect(register).toHaveBeenCalledTimes(1);
    expect(register).toHaveBeenCalledWith("/golf/sw.js", { scope: "/golf/" });
  });

  it("skips registration in test mode or insecure contexts", () => {
    const register = vi.fn().mockResolvedValue({});
    setReadyState("complete");
    setServiceWorker(register);

    setSecureContext(true);
    registerServiceWorker("/golf/", "test");
    expect(register).not.toHaveBeenCalled();

    setSecureContext(false);
    registerServiceWorker("/golf/", "production");
    expect(register).not.toHaveBeenCalled();
  });

  it("swallows registration rejections cleanly", async () => {
    const register = vi.fn().mockRejectedValue(new Error("SW blocked"));
    setReadyState("complete");
    setSecureContext(true);
    setServiceWorker(register);

    expect(() => registerServiceWorker("/golf/", "production")).not.toThrow();
    await Promise.resolve();
    expect(register).toHaveBeenCalledTimes(1);
  });
});
