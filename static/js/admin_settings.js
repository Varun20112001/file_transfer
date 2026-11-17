(() => {
  const $ = id => document.getElementById(id);
  const panel = $("folderPicker");
  const driveSelect = $("pickerDrive");
  if (!panel || !driveSelect) return;
  let currentPath = "";

  function absolutePath() {
    const suffix = currentPath.replaceAll("/", "\\");
    return driveSelect.value + "\\" + suffix;
  }

  function csrfHeaders() {
    return {
      "Content-Type": "application/json",
      "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "",
    };
  }

  async function loadFolder(path = currentPath) {
    currentPath = path.replaceAll("\\", "/").replace(/^\/+|\/+$/g, "");
    $("pickerPath").textContent = driveSelect.value + "\\" + currentPath.replaceAll("/", "\\");
    $("pickerFolders").replaceChildren();
    $("pickerStatus").textContent = "Loading folders…";
    $("pickerUp").disabled = !currentPath;
    try {
      const query = new URLSearchParams({ drive: driveSelect.value, path: currentPath });
      const response = await fetch("/api/settings/save-folder/browse?" + query);
      if (response.status === 401) return window.location.assign("/login");
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Could not read this folder.");
      currentPath = data.path || "";
      $("pickerPath").textContent = driveSelect.value + "\\" + currentPath.replaceAll("/", "\\");
      for (const folder of data.folders || []) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "picker-folder";
        button.textContent = "📁  " + folder.name;
        button.addEventListener("click", () => loadFolder(folder.path));
        $("pickerFolders").append(button);
      }
      $("pickerStatus").textContent = data.folders?.length ? "Choose a folder to open, or use the current folder." : "No accessible subfolders here.";
    } catch (error) {
      $("pickerStatus").textContent = error.message || "Could not read this folder.";
    }
  }

  $("openFolderPicker").addEventListener("click", () => {
    panel.hidden = false;
    const match = $("saveDirInput").value.match(/^([A-Za-z]:)[\\/]*(.*)$/);
    if (match && [...driveSelect.options].some(option => option.value.toLowerCase() === match[1].toLowerCase())) {
      driveSelect.value = [...driveSelect.options].find(option => option.value.toLowerCase() === match[1].toLowerCase()).value;
      loadFolder(match[2]);
    } else {
      loadFolder("");
    }
    panel.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("closeFolderPicker").addEventListener("click", () => { panel.hidden = true; });
  $("chooseFolder").addEventListener("click", () => {
    $("saveDirInput").value = absolutePath();
    panel.hidden = true;
  });
  driveSelect.addEventListener("change", () => loadFolder(""));
  $("pickerUp").addEventListener("click", () => {
    if (!currentPath) return;
    loadFolder(currentPath.split("/").slice(0, -1).join("/"));
  });
  $("createFolderForm").addEventListener("submit", async event => {
    event.preventDefault();
    const name = $("newFolderName").value.trim();
    if (!name) return;
    $("pickerStatus").textContent = "Creating folder…";
    try {
      const response = await fetch("/api/settings/save-folder/create", {
        method: "POST",
        headers: csrfHeaders(),
        body: JSON.stringify({ drive: driveSelect.value, path: currentPath, name }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Could not create folder.");
      $("newFolderName").value = "";
      await loadFolder(result.path);
    } catch (error) {
      $("pickerStatus").textContent = error.message || "Could not create folder.";
    }
  });
  if (!driveSelect.options.length) {
    $("openFolderPicker").disabled = true;
    $("pickerStatus").textContent = "No accessible fixed drives were found.";
  }
})();
