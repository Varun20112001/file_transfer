(() => {
  const textInput = document.getElementById("clipboardText");
  const sendButton = document.getElementById("sendClipboard");
  const status = document.getElementById("clipboardStatus");
  const addressPicker = document.getElementById("clipboardAddress");
  const endpoint = document.getElementById("clipboardEndpoint");
  const imageEndpoint = document.getElementById("clipboardImageEndpoint");
  const copyButton = document.getElementById("copyClipboardEndpoint");
  const copyImageButton = document.getElementById("copyClipboardImageEndpoint");
  const copyKeyButton = document.getElementById("copyClipboardApiKey");
  const apiKey = document.body.dataset.clipboardKey;
  const port = Number(new URL(window.location.href).port || 8000);

  function updateEndpoint() {
    endpoint.textContent = `http://${addressPicker.value}:${port}/api/clipboard`;
    imageEndpoint.textContent = `http://${addressPicker.value}:${port}/api/clipboard/image`;
  }
  addressPicker.addEventListener("change", updateEndpoint);

  sendButton.addEventListener("click", async () => {
    const text = textInput.value;
    if (!text) {
      status.textContent = "Enter some text first.";
      status.classList.add("is-error");
      textInput.focus();
      return;
    }
    sendButton.disabled = true;
    status.classList.remove("is-error", "is-success");
    status.textContent = "Sending…";
    try {
      const response = await fetch("/api/clipboard", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-SBM-Clipboard-Key": apiKey },
        body: JSON.stringify({ text }),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.error || "Could not send text to the laptop.");
      status.textContent = "Copied to the laptop clipboard.";
      status.classList.add("is-success");
    } catch (error) {
      status.textContent = error.message || "Could not reach the laptop.";
      status.classList.add("is-error");
    } finally {
      sendButton.disabled = false;
    }
  });

  copyButton.addEventListener("click", async () => {
    await copyValue(endpoint.textContent, copyButton, "Copy endpoint");
  });

  copyImageButton.addEventListener("click", async () => {
    await copyValue(imageEndpoint.textContent, copyImageButton, "Copy image endpoint");
  });

  copyKeyButton.addEventListener("click", async () => {
    await copyValue(apiKey, copyKeyButton, "Copy key");
  });

  async function copyValue(value, button, label) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
      } else {
        const temporary = document.createElement("textarea");
        temporary.value = value;
        temporary.style.position = "fixed";
        temporary.style.opacity = "0";
        document.body.appendChild(temporary);
        temporary.select();
        document.execCommand("copy");
        temporary.remove();
      }
      button.textContent = "Copied";
      setTimeout(() => { button.textContent = label; }, 1600);
    } catch (_) {
      button.textContent = "Select the value above";
    }
  }
})();
