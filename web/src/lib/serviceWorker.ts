export function registerServiceWorker(
  baseUrl = import.meta.env.BASE_URL,
  mode = import.meta.env.MODE,
) {
  if (
    mode === "test" ||
    !("serviceWorker" in navigator) ||
    !window.isSecureContext
  ) {
    return;
  }
  const register = () => {
    void navigator.serviceWorker
      .register(`${baseUrl}sw.js`, { scope: baseUrl })
      .catch(() => {});
  };
  if (document.readyState === "complete") {
    register();
  } else {
    window.addEventListener("load", register, { once: true });
  }
}
