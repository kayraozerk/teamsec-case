// The only script of the dashboard. All HTML comes from the server.
// NEDEN no HTMX or Chart.js: there is one piece of the page to refresh, and the charts are a few
// SVG rectangles in the templates. This file is shorter than the setup of a library.

const REFRESH_MS = 2000;
const jobCard = document.getElementById("job");
const uploadForm = document.getElementById("upload");

function jobIsActive() {
  return jobCard.querySelector("[data-active=true]") !== null;
}

function filesChosen() {
  return uploadForm !== null && [...uploadForm.querySelectorAll("[type=file]")].some((i) => i.files.length);
}

async function refreshJob() {
  try {
    const response = await fetch(jobCard.dataset.url);
    if (response.redirected) return location.reload(); // logged out meanwhile: show the login page
    if (response.ok) {
      const html = await response.text();
      // NEDEN only when it changed: screen readers read the card aloud on every change.
      if (html !== jobCard.dataset.last) jobCard.innerHTML = html;
      jobCard.dataset.last = html;
    }
  } catch {
    // The server did not answer; the next round asks again.
  }
  if (jobIsActive()) {
    setTimeout(refreshJob, REFRESH_MS);
  } else if (filesChosen()) {
    // NEDEN no reload here: it would throw away the chosen files or stop a running upload.
    const button = document.querySelector(".state button");
    button.disabled = false;
    button.textContent = "Senkronize et";
  } else {
    location.reload(); // the tables, versions and figures of the page are new now
  }
}

if (jobIsActive()) setTimeout(refreshJob, REFRESH_MS);

if (uploadForm) {
  uploadForm.addEventListener("submit", (event) => {
    const tooBig = [...uploadForm.querySelectorAll("[type=file]")]
      .flatMap((input) => [...input.files])
      .filter((file) => file.size > Number(uploadForm.dataset.maxBytes));
    if (tooBig.length) {
      // The server checks this too; here it saves the user from waiting for a hopeless upload.
      event.preventDefault();
      const note = uploadForm.querySelector(".note");
      note.textContent = `Dosya çok büyük: ${tooBig.map((file) => file.name).join(", ")}`;
      note.hidden = false;
      return;
    }
    const button = uploadForm.querySelector("button");
    button.disabled = true;
    button.textContent = "Yükleniyor…";
  });
}
