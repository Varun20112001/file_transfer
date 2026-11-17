(() => {
  const textInput = document.getElementById("clipboardText");
  const sendButton = document.getElementById("sendClipboard");
  const status = document.getElementById("clipboardStatus");
  const addressPicker = document.getElementById("clipboardAddress");
  const endpoint = document.getElementById("clipboardEndpoint");
  const copyButton = document.getElementById("copyClipboardEndpoint");
  const port = Number(new URL(window.location.href).port || 8000);

  function updateEndpoint() {
    endpoint.textContent = `http://${addressPicker.value}:${port}/api/clipboard`;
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
        headers: { "Content-Type": "application/json" },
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
    const value = endpoint.textContent;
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
      copyButton.textContent = "Copied";
      setTimeout(() => { copyButton.textContent = "Copy endpoint"; }, 1600);
    } catch (_) {
      copyButton.textContent = "Select the endpoint above";
    }
  });
})();
